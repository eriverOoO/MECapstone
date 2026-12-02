"""Small OpenCV HOG/linear-SVM detectors, independent of card orientation."""
from pathlib import Path
import gzip
import cv2
import numpy as np


def make_hog(kind):
    if not hasattr(cv2,"HOGDescriptor") or not hasattr(cv2,"ml"):
        raise RuntimeError("Camera-domain recognition requires OpenCV 4.x; install requirements.txt")
    if kind == "chip":
        return cv2.HOGDescriptor((32,32),(8,8),(4,4),(4,4),9)
    return cv2.HOGDescriptor((64,64),(16,16),(8,8),(8,8),9)


def gray_image(frame):
    gray = cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
    return cv2.createCLAHE(clipLimit=2.,tileGridSize=(8,8)).apply(gray)


def iou(a,b):
    x,y,w,h=a;xx,yy,ww,hh=b
    intersection=max(0,min(x+w,xx+ww)-max(x,xx))*max(0,min(y+h,yy+hh)-max(y,yy))
    return intersection/max(1.,w*h+ww*hh-intersection)


def verification_features(patch):
    patch=cv2.resize(patch,(32,32))
    gray=cv2.cvtColor(patch,cv2.COLOR_BGR2GRAY)
    small=cv2.resize(gray,(16,16)).astype(np.float32)
    normalized=(small-small.mean())/max(8.,float(small.std()))
    hsv=cv2.cvtColor(patch,cv2.COLOR_BGR2HSV).astype(np.float32)
    color=[]
    for sy,sx in ((slice(None),slice(None)),(slice(8,24),slice(8,24))):
        region=hsv[sy,sx].reshape(-1,3)
        color.extend((region.mean(axis=0)/[180,255,255]).tolist())
        color.extend((region.std(axis=0)/[180,255,255]).tolist())
    hog=make_hog("chip").compute(gray).reshape(-1)
    return np.r_[normalized.reshape(-1),hog,color].astype(np.float32)


def crop(frame,box):
    x,y,w,h=(round(v) for v in box)
    x=max(0,x);y=max(0,y)
    return frame[y:min(frame.shape[0],y+h),x:min(frame.shape[1],x+w)]


def verify_votes(model,features):
    if not len(features):
        return np.empty(0)
    votes=model.getVotes(np.asarray(features,np.float32),0)
    column=int(np.flatnonzero(votes[0]==1)[0])
    return votes[1:,column]/np.maximum(1,votes[1:].sum(axis=1))


def nms(boxes, threshold=.25):
    kept=[]
    for box,score in sorted(boxes,key=lambda item:item[1],reverse=True)[:512]:
        if all(iou(box,other)<threshold for other,_ in kept):
            kept.append((box,float(score)))
            if len(kept)>=64:
                break
    return kept


class HogDetector:
    def __init__(self, path, thresholds=None, *, require_verifiers=False):
        self.hogs={}
        self.verifiers={}
        self.thresholds={"chip":.5,"card":.5,**(thresholds or {})}
        with np.load(Path(path),allow_pickle=False) as model:
            for kind in ("chip","card"):
                hog=make_hog(kind)
                weights=model[kind].astype(np.float32)
                if weights.size != hog.getDescriptorSize()+1 or not np.all(np.isfinite(weights)):
                    raise ValueError(f"Invalid {kind} HOG model")
                hog.setSVMDetector(weights)
                self.hogs[kind]=hog
                verifier=Path(path).with_suffix(f".{kind}.xml")
                if not verifier.exists():
                    verifier=Path(str(verifier)+".gz")
                if verifier.exists():
                    if verifier.suffix==".gz":
                        with gzip.open(verifier,"rt",encoding="utf-8") as handle:
                            source=handle.read()
                    else:
                        source=verifier.read_text(encoding="utf-8")
                    storage=cv2.FileStorage(source,cv2.FILE_STORAGE_READ|cv2.FILE_STORAGE_MEMORY)
                    try:
                        tree=cv2.ml.RTrees_create()
                        tree.read(storage.getFirstTopLevelNode())
                        self.verifiers[kind]=tree
                    finally:
                        storage.release()
                elif require_verifiers:
                    raise ValueError(f"Missing {kind} verifier next to {path}; copy all model files")

    def detect(self, frame, kind, threshold=None):
        scale=min(1.,(960 if kind=="chip" else 480)/max(frame.shape[:2]))
        small=cv2.resize(frame,(round(frame.shape[1]*scale),round(frame.shape[0]*scale)))
        gray=gray_image(small)
        if min(gray.shape) < self.hogs[kind].winSize[0]:
            return []
        minimum=self.thresholds[kind] if threshold is None else threshold
        boxes,scores=self.hogs[kind].detectMultiScale(gray,
            hitThreshold=-.1 if kind in self.verifiers else minimum,
            winStride=(4,4) if kind=="chip" else (8,8),padding=(0,0),scale=1.12,
            groupThreshold=0,useMeanshiftGrouping=False)
        proposals=nms([(tuple(float(v)/scale for v in box),float(score))
                    for box,score in zip(np.asarray(boxes).reshape(-1,4),np.asarray(scores).reshape(-1))])
        if kind in self.verifiers and proposals:
            features=[verification_features(crop(frame,box)) for box,score in proposals]
            votes=verify_votes(self.verifiers[kind],features)
            return sorted([(box,float(vote)) for (box,score),vote in zip(proposals,votes)
                           if vote>=minimum],key=lambda item:item[1],reverse=True)
        return proposals
