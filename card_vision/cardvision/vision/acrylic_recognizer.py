"""Opt-in camera-domain recognition; outputs evidence independently of actions."""
import cv2
import numpy as np
from ..models import Status
from .hog_detector import HogDetector,iou
from .card_detector import CardDetector
from .geometry import classify,project
from .chip_position import position_allowed


class AcrylicRecognizer:
    def __init__(self,cfg):
        self.cfg=cfg
        options=cfg["recognition"]
        self.detector=HogDetector(options["model_path"],
                                  {"chip":options["chip_threshold"],"card":options["card_threshold"]},require_verifiers=True)
        self.card=CardDetector(cfg["card"])

    def process(self,frame,obs):
        roi=self.cfg["card"]["fixed_roi"]
        x0,y0=0,0;search=frame
        if roi is not None:
            x,y,w,h=roi;padding=self.cfg["card"].get("roi_padding_fraction",.10)
            px,py=round(w*padding),round(h*padding)
            x0,y0=max(0,x-px),max(0,y-py)
            x1,y1=min(frame.shape[1],x+w+px),min(frame.shape[0],y+h+py)
            if x1-x0<8 or y1-y0<8:
                obs.reason="inspection_roi_outside_image"
                return
            obs.inspection_roi=(x0,y0,x1-x0,y1-y0)
            search=frame[y0:y1,x0:x1]
        def locate(kind,**kwargs):
            return [((x+x0,y+y0,w,h),score) for (x,y,w,h),score in self.detector.detect(search,kind,**kwargs)]
        cards=locate("card")
        chips=locate("chip",threshold=self.cfg["recognition"]["chip_uncertain_threshold"])
        obs.debug={"gray":cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY),
                   "recognition_card_candidates":[{"box":b,"score":s} for b,s in cards],
                   "recognition_chip_candidates":[{"box":b,"score":s} for b,s in chips]}
        preview=frame.copy()
        for box,score in cards[:3]:
            x,y,w,h=(round(v) for v in box)
            cv2.rectangle(preview,(x,y),(x+w,y+h),(255,170,0),1)
        for box,score in chips[:6]:
            x,y,w,h=(round(v) for v in box)
            color=(70,230,70) if score>=self.cfg["recognition"]["chip_threshold"] else (0,180,255)
            cv2.rectangle(preview,(x,y),(x+w,y+h),color,2)
            cv2.putText(preview,f"{score:.2f}",(x,max(12,y-3)),cv2.FONT_HERSHEY_SIMPLEX,.4,color,1)
        obs.debug["learned_candidates"]=preview
        obs.chip_candidates=[{"box":b,"score":s,"verified":s>=self.cfg["recognition"]["chip_threshold"]} for b,s in chips]
        if cards:
            obs.card_detected=True
            obs.card_image_box=cards[0][0]
            obs.card_score=cards[0][1]
            obs.card_method="hog_camera_domain"
        # A learned card box is approximate. Never fabricate a perspective quad.
        result=self.card.detect(frame)
        if result.quad is not None:
            box=cv2.boundingRect(result.quad.astype(np.float32))
            if not cards or iou(box,cards[0][0])>.3:
                obs.card_detected=True;obs.card_quad=result.quad
                obs.card_image_box=tuple(float(v) for v in box)
                obs.card_score=result.score;obs.card_method=result.debug.get("card_method","edge")
                obs.debug["card"]=result.normalized
        # A HOG box can cover only part of a diagonal card. It must never
        # suppress an independently verified contact or turn it into absence.
        strong=[(b,s) for b,s in chips if s>=self.cfg["recognition"]["chip_threshold"]]
        ambiguous=len(strong)>1 and strong[0][1]-strong[1][1]<self.cfg["recognition"]["ambiguity_margin"]
        if strong and not ambiguous:
            box,score=strong[0];x,y,w,h=box
            obs.chip_detected=True;obs.chip_presence="PRESENT";obs.score=score
            obs.chip_center=(x+w/2,y+h/2)
            obs.chip_polygon=np.array([[x,y],[x+w,y],[x+w,y+h],[x,y+h]],np.float32)
            obs.reason="chip_visible_direction_unverified"
        elif obs.card_detected or chips:
            obs.chip_presence="UNCERTAIN" if chips else "NOT_DETECTED"
            obs.reason="ambiguous_chip_candidates" if ambiguous else "weak_chip_candidate" if chips else "no_chip_observed"
        else:
            obs.reason="card_not_verified"
        if obs.card_quad is None:
            return
        axis=(obs.card_quad[1]-obs.card_quad[0]+obs.card_quad[2]-obs.card_quad[3])/2
        obs.card_axis_angle_deg=float(np.degrees(np.arctan2(axis[1],axis[0]))%180)
        if not obs.chip_detected:
            return
        normalized=project(np.asarray([obs.chip_center]),np.linalg.inv(result.inverse))[0]
        nh,nw=result.normalized.shape[:2]
        obs.chip_relative=(float(normalized[0]/nw),float(normalized[1]/nh))
        if not position_allowed((normalized[0]-1,normalized[1]-1,2,2),result.normalized.shape,self.cfg["chip"]):
            obs.reason="chip_visible_card_geometry_disagrees"
            return
        delta=np.asarray(obs.chip_center)-obs.card_quad.mean(axis=0)
        obs.chip_direction_deg=float(np.degrees(np.arctan2(delta[1],delta[0]))%360)
        if not self.cfg["orientation"].get("stage_calibrated", True):
            obs.reason = "chip_visible_stage_unverified"
            return
        status,reason=classify(obs.card_quad,obs.chip_center,self.cfg["orientation"])
        # Record orientation as review evidence. This model has not been
        # validated for motor control, motion or unseen camera conditions.
        obs.debug["review_orientation"]={"status":status.value,"reason":reason}
        obs.orientation_status=status.value
        obs.reason=reason if status!=Status.UNKNOWN else "chip_visible_"+reason
