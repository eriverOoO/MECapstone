"""Find the actual card inside an optional, generously padded stage window."""
from dataclasses import dataclass
import cv2
import numpy as np
from .geometry import order_quad
from .background import StageBackground


@dataclass
class CardResult:
    quad: np.ndarray | None
    score: float
    normalized: np.ndarray | None
    inverse: np.ndarray | None
    debug: dict


class CardDetector:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.background=StageBackground(cfg.get("background",{}), compensate_exposure=cfg.get("reflective_stage", False))

    def set_background(self, frame: np.ndarray | None) -> None:
        self.background.set_reference(frame)

    def _edge_candidates(self, edges: np.ndarray, bounds: tuple[int,int,int,int],
                         frame: np.ndarray, debug: dict, *, approximation: float = .025) -> list:
        """Original contour detector, kept independent from the fallback mask."""
        height,width=edges.shape
        x0,y0,x1,y1=bounds
        contours,_=cv2.findContours(edges[y0:y1,x0:x1],cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)
        annotated=frame.copy()
        cv2.drawContours(annotated,contours,-1,(150,90,30),1,offset=(x0,y0))
        if self.cfg["fixed_roi"] is not None:
            cv2.rectangle(annotated,(x0,y0),(x1-1,y1-1),(80,180,80),2)
        debug["contours"]=annotated
        candidates=[]
        for contour in contours:
            area=cv2.contourArea(contour)
            if not self.cfg["min_area_fraction"]<area/(width*height)<self.cfg["max_area_fraction"]:
                continue
            approx=cv2.approxPolyDP(contour,approximation*cv2.arcLength(contour,True),True)
            if len(approx)!=4 or not cv2.isContourConvex(approx):
                continue
            candidate=order_quad(approx)
            if (candidate[:,0].min()<3 or candidate[:,1].min()<3 or candidate[:,0].max()>x1-x0-4 or candidate[:,1].max()>y1-y0-4):
                continue
            sides=np.linalg.norm(candidate-np.roll(candidate,-1,axis=0),axis=1)
            ratio=(sides[0]+sides[2])/max(1.,sides[1]+sides[3])
            error=abs(ratio-self.cfg["aspect_ratio"])/self.cfg["aspect_ratio"]
            if error>self.cfg["aspect_tolerance"]:
                continue
            rectangularity=area/max(1.,np.prod(cv2.minAreaRect(contour)[1]))
            score=float(.6*(1-error)+.4*min(1.,rectangularity))
            candidates.append((area,score,candidate+np.array([x0,y0],np.float32)))
        return candidates

    def _mask_candidates(self, mask: np.ndarray, bounds: tuple[int,int,int,int], *, preserve_perspective=False) -> list:
        height,width=mask.shape
        x0,y0,x1,y1=bounds
        contours,_=cv2.findContours(mask[y0:y1,x0:x1],cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        candidates=[]
        for contour in contours:
            area=cv2.contourArea(contour)
            rect=cv2.minAreaRect(contour)
            rw,rh=rect[1]
            if min(rw,rh)<1:
                continue
            rect_area=rw*rh
            if not self.cfg["min_area_fraction"]<rect_area/(width*height)<self.cfg["max_area_fraction"]:
                continue
            rectangularity=area/rect_area
            if rectangularity<self.background.cfg["min_rectangularity"]:
                continue
            ratio=max(rw,rh)/min(rw,rh)
            error=abs(ratio-self.cfg["aspect_ratio"])/self.cfg["aspect_ratio"]
            if error>self.cfg["aspect_tolerance"]:
                continue
            candidate=order_quad(cv2.boxPoints(rect))
            if preserve_perspective:
                hull = cv2.convexHull(contour)
                corners = cv2.approxPolyDP(hull, .025 * cv2.arcLength(hull, True), True)
                if len(corners) == 4 and cv2.contourArea(corners) >= .82 * rect_area:
                    candidate = order_quad(corners)
            if (candidate[:,0].min()<3 or candidate[:,1].min()<3 or candidate[:,0].max()>x1-x0-4 or candidate[:,1].max()>y1-y0-4):
                continue
            score=float(.6*(1-error)+.4*min(1.,rectangularity))
            candidates.append((rect_area,score,candidate+np.array([x0,y0],np.float32)))
        return candidates

    def _background_candidates(self, frame: np.ndarray, bounds: tuple[int,int,int,int], debug: dict) -> list:
        mask, method = self.background.foreground(frame, bounds)
        debug["background_reason"] = method
        if mask is None:
            return []
        debug["foreground_mask"] = mask
        candidates = self._mask_candidates(mask, bounds, preserve_perspective=(
            method == "background_reference" and self.cfg.get("reflective_stage", False)))
        if candidates:
            debug["card_method"] = method
        return candidates

    def _recover_reference_outline(self, frame: np.ndarray, bounds: tuple, debug: dict) -> list:
        candidates = []
        for mask in self.background.recovery_masks(frame, bounds):
            found = self._mask_candidates(mask, bounds, preserve_perspective=True)
            if found:
                debug["foreground_mask"] = mask
                candidates.extend(found)
        if candidates:
            debug["card_method"] = "background_reference_recovery"
        return candidates

    def _recover_color_outline(self, frame: np.ndarray, bounds: tuple, debug: dict) -> list:
        """Find card borders with contrast in color but little contrast in grayscale."""
        lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
        _, a, b = cv2.split(cv2.GaussianBlur(lab, (3, 3), 0))
        chroma_edges = cv2.bitwise_or(cv2.Canny(a, 8, 24), cv2.Canny(b, 8, 24))
        chroma_edges = cv2.morphologyEx(chroma_edges, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
        candidates = self._edge_candidates(chroma_edges, bounds, frame, debug, approximation=.032)
        if candidates:
            debug["card_method"] = "reflective_color_edges"
        return candidates

    def _reflective_candidates(self, frame: np.ndarray, gray: np.ndarray, bounds: tuple, debug: dict) -> list:
        """Separate dark cards and colored cards from a mostly neutral turntable."""
        x0, y0, x1, y1 = bounds
        stage_gray = gray[y0:y1, x0:x1]
        stage_lab = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2LAB)
        chroma = stage_lab[:, :, 1:].astype(np.float32)
        neutral = np.median(chroma[::8, ::8].reshape(-1, 2), axis=0)
        dark = stage_gray < np.median(stage_gray[::8, ::8]) - 115
        colored = np.sum((chroma - neutral) ** 2, axis=2) > 25
        for selected in (dark, colored):
            local_mask = cv2.morphologyEx(selected.astype(np.uint8) * 255, cv2.MORPH_CLOSE,
                                          np.ones((5, 5), np.uint8))
            local_mask = cv2.morphologyEx(local_mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            mask = np.zeros_like(gray)
            mask[y0:y1, x0:x1] = local_mask
            candidates = self._mask_candidates(mask, bounds)
            if candidates:
                debug["foreground_mask"] = mask
                debug["card_method"] = "reflective_foreground"
                return candidates
        return []

    def detect(self, frame: np.ndarray) -> CardResult:
        if self.background.reference_lab is not None and self.background.reference_lab.shape[:2]!=frame.shape[:2]:
            raise ValueError("Empty-stage reference and input processing dimensions differ; use the same camera view")
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        reflective = self.cfg.get("reflective_stage", False)
        blur = (3, 3) if reflective else (5, 5)
        thresholds = (20, 60) if reflective else (45, 140)
        kernel = np.ones((5, 5), np.uint8)
        edges = cv2.Canny(cv2.GaussianBlur(gray, blur, 0), *thresholds)
        edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
        debug = {"gray": gray, "edges": edges,"card_method":"none"}
        height, width = gray.shape
        quad, score = None, 0.0
        x0,y0,x1,y1 = 0,0,width,height
        if self.cfg["fixed_roi"] is not None:
            x,y,w,h = self.cfg["fixed_roi"]
            padding = self.cfg.get("roi_padding_fraction", .10)
            padx,pady = round(w*padding),round(h*padding)
            x0,y0 = max(0,x-padx),max(0,y-pady)
            x1,y1 = min(width,x+w+padx),min(height,y+h+pady)
            if x1-x0 < 8 or y1-y0 < 8:
                return CardResult(None, 0, None, None, debug)
            debug["inspection_roi"] = (x0,y0,x1-x0,y1-y0)
        # The window bounds are never used as the card corners. Detection inside
        # the window verifies presence and preserves chip-to-card coordinates.
        bounds=(x0,y0,x1,y1)
        use_reference = reflective and self.background.reference_lab is not None and self.background.cfg["enabled"]
        if use_reference:
            # A match against an empty view suppresses stationary tape edges that can
            # otherwise form a plausible rectangle on just one part of the card.
            candidates = self._background_candidates(frame, bounds, debug)
            if not candidates and self.cfg.get("contour_recovery", False):
                candidates = self._recover_reference_outline(frame, bounds, debug)
        elif reflective:
            # Keep the plain pass for dark card backs and recover pale borders
            # with local contrast. Both must still produce real closed quads.
            candidates = self._edge_candidates(edges, bounds, frame, debug, approximation=.04)
            enhanced = cv2.createCLAHE(clipLimit=2., tileGridSize=(8, 8)).apply(gray)
            enhanced_edges = cv2.Canny(cv2.GaussianBlur(enhanced, (3, 3), 0), 12, 36)
            enhanced_edges = cv2.morphologyEx(enhanced_edges, cv2.MORPH_CLOSE, kernel)
            debug["enhanced_edges"] = enhanced_edges
            enhanced_debug = {}
            candidates.extend(self._edge_candidates(enhanced_edges, bounds, frame,
                                                    enhanced_debug, approximation=.04))
            debug["enhanced_contours"] = enhanced_debug["contours"]
        else:
            candidates = self._edge_candidates(edges, bounds, frame, debug)
        if not use_reference:
            if candidates:
                debug["card_method"] = "reflective_edges" if reflective else "edge"
            elif reflective and self.background.cfg["enabled"] and self.background.reference_lab is None:
                candidates = self._reflective_candidates(frame, gray, bounds, debug)
            if not candidates:
                candidates = self._background_candidates(frame, bounds, debug)
            if not candidates and reflective and self.cfg.get("contour_recovery", False):
                candidates = self._recover_color_outline(frame, bounds, debug)
        if candidates:
            # Reject two distinct card-sized objects, but tolerate duplicate edge contours.
            candidates.sort(key=lambda c: c[0], reverse=True)
            area, score, quad = candidates[0]
            for other_area, _, other in candidates[1:]:
                if other_area > .6*area and np.linalg.norm(other.mean(axis=0)-quad.mean(axis=0)) > .15*np.sqrt(area):
                    debug["card_method"]="ambiguous"
                    return CardResult(None, 0, None, None, debug)
        if quad is None or score < self.cfg["min_score"]:
            return CardResult(None, score, None, None, debug)
        w = self.cfg["normalized_width"]
        h = round(w/self.cfg["aspect_ratio"])
        destination = np.array([[0,0], [w-1,0], [w-1,h-1], [0,h-1]], np.float32)
        transform = cv2.getPerspectiveTransform(quad.astype(np.float32), destination)
        normalized = cv2.warpPerspective(frame, transform, (w,h))
        debug["card"] = normalized
        return CardResult(quad, score, normalized, np.linalg.inv(transform), debug)
