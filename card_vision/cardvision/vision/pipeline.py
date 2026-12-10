import time
import cv2
import numpy as np
from ..models import CardPose, Observation, Status
from .card_detector import CardDetector, CardResult
from .chip_detector import ChipDetector
from .geometry import classify, classify_pose, project
from .temporal import Stabilizer
from .chip_position import expected_regions, position_confirmed
from ..sources import read_image

# Pose reasons that mean the card itself moved, so the pose hold must not bridge them.
# "motion_or_first_frame" is decided before the axis check, so it also covers a card being turned.
POSE_CHANGED_REASONS = frozenset({"card_off_axis", "chip_near_center", "degenerate_card", "motion_or_first_frame"})


class VisionPipeline:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.card = CardDetector(cfg["card"])
        self.chip = ChipDetector(cfg["chip"])
        self.previous = None
        # Auto mode while the card is flipped: the card quad from before the flip. The card is
        # then searched with that size and angle when its own outline cannot be found.
        self.card_hint = None
        self.card_size = None  # the last card measured from its whole outline (its size is reused)
        self.frames_since_card = 10 ** 9  # processed frames since a card was last found
        self.recognizer = None
        recognition=cfg.get("recognition",{})
        if recognition.get("enabled",False):
            from .acrylic_recognizer import AcrylicRecognizer
            self.recognizer=AcrylicRecognizer(cfg)
        self.pose_stabilizer = (Stabilizer(cfg["stability"]["frames"], CardPose.UNKNOWN,
                                           cfg["stability"].get("hold_frames", 0))
                                if cfg["orientation"].get("report_pose") and self.recognizer is None else None)
        path=cfg["card"].get("background",{}).get("reference_image")
        if path and cfg["card"].get("background",{}).get("enabled",True):
            reference=read_image(path)
            if reference is None:
                raise OSError(f"Cannot read empty-stage reference: {path}")
            self.set_background(reference)

    def set_background(self, raw_reference: np.ndarray | None) -> None:
        """Calibrate from an empty frame; reset motion evidence, keep detection independent."""
        prepared=None if raw_reference is None else self.prepare(raw_reference)
        self.card.set_background(prepared)
        if self.recognizer is not None:
            self.recognizer.card.set_background(prepared)
        self.reset()

    def reset(self) -> None:
        self.previous = None
        if self.pose_stabilizer is not None:
            self.pose_stabilizer.reset()

    def prepare(self, frame: np.ndarray) -> np.ndarray:
        target = self.cfg["input"]["width"]
        h,w = frame.shape[:2]
        maximum=self.cfg["input"].get("max_dimension")
        if maximum:
            target=max(1,min(target,w,round(maximum*w/max(h,w))))
        # Preserve aspect ratio; never stretch the card into another orientation.
        interpolation = cv2.INTER_AREA if self.cfg["card"].get("reflective_stage", False) and target < w else cv2.INTER_LINEAR
        frame = cv2.resize(frame, (target, max(1,round(h*target/w))), interpolation=interpolation)
        rotation = self.cfg["input"]["rotation"]
        if rotation:
            frame = cv2.rotate(frame, {90:cv2.ROTATE_90_CLOCKWISE,180:cv2.ROTATE_180,270:cv2.ROTATE_90_COUNTERCLOCKWISE}[rotation])
        frame = cv2.flip(frame,1) if self.cfg["input"]["mirror"] else frame
        homography = self.cfg["input"].get("stage_homography")
        if homography is not None:
            # Camera looks at the stage at an angle: show it as seen from straight above, so a
            # card's long side keeps its true length whichever way the card lies.
            frame = cv2.warpPerspective(frame, np.asarray(homography, np.float64), (frame.shape[1], frame.shape[0]),
                                        flags=cv2.INTER_LINEAR, borderValue=(0, 0, 0))
        return frame

    def process_image(self, frame: np.ndarray) -> tuple[np.ndarray, Observation]:
        """Analyze one independent image; motion/stability are not measurable here."""
        return self.process(frame, 0, 0.0, still_image=True)

    def process(self, frame: np.ndarray, index: int, timestamp: float, *, still_image: bool = False,
                prepared_from: tuple[int, int] | None = None) -> tuple[np.ndarray, Observation]:
        """prepared_from=(height, width) of the camera frame: `frame` already went through prepare()."""
        started = time.perf_counter()
        if prepared_from is None:
            source_shape=frame.shape[:2]
            frame = self.prepare(frame)
        else:
            source_shape=tuple(prepared_from)
        obs = Observation(index, timestamp)
        if self.recognizer is not None:
            self.recognizer.process(frame,obs)
            return self._finish(source_shape,frame,obs,started,still_image)
        # A card whose end went under the ring is looked for by its size, but only shortly after a
        # card was seen: a card cannot vanish between frames, and an empty stage stays fast.
        recent = still_image or self.frames_since_card <= self.cfg["card"].get("known_size_frames", 30)
        result = self.card.detect(frame, hint=self.card_hint,
                                  size_hint=self.card_size if self.card_hint is None and recent else None)
        method = result.debug.get("card_method")
        if method == "known_size_card":
            # Accept the first place where a contact confirms it is a card: a card-sized rectangle
            # of ring and plate edges has none, and along a card with a hidden end several places fit.
            confirmed = None
            for quad in result.debug.get("known_size_quads", [result.quad]):
                placed = self.card.result_for(frame, quad, result.score, result.debug)
                if self._chip_confirms(placed.normalized):
                    confirmed = placed
                    break
            if confirmed is None:
                result.debug["card_method"] = "none"
                result = CardResult(None, 0.0, None, None, result.debug)
            else:
                result = confirmed
        elif result.quad is not None and method not in ("remembered_card", "known_size_card"):
            self.card_size = result.quad  # the camera is fixed: every card has this size
        self.frames_since_card = 0 if result.quad is not None else self.frames_since_card + 1
        obs.debug = result.debug
        obs.card_method=result.debug.get("card_method","none") if result.quad is not None else "none"
        obs.inspection_roi = result.debug.get("inspection_roi")
        gray = result.debug["gray"]
        if still_image:
            motion = 0.0
        elif self.previous is None or self.previous.shape != gray.shape:
            motion = float("inf")
        else:
            difference = cv2.absdiff(gray,self.previous)
            if self.pose_stabilizer is not None and result.quad is not None:
                x, y, w, h = cv2.boundingRect(result.quad)
                difference = difference[y:y+h, x:x+w]
            elif obs.inspection_roi is not None:
                x,y,w,h = obs.inspection_roi
                difference = difference[y:y+h,x:x+w]
            motion = float(np.mean(difference))
        if not still_image:
            self.previous = gray.copy()
        if result.quad is not None:
            obs.card_detected, obs.card_quad, obs.card_score = True, result.quad, result.score
            card_gray = cv2.cvtColor(result.normalized,cv2.COLOR_BGR2GRAY)
            q = self.cfg["quality"]
            blur = float(cv2.Laplacian(card_gray,cv2.CV_64F).var())
            brightness = float(card_gray.mean())
            clipped = float(np.mean((card_gray < 8) | (card_gray > 248)))
            pose_exposure = None
            contact_detail_visible = False
            position_unconfirmed = False
            candidates, debug = self.chip.detect(result.normalized,
                                                 weak_outline=obs.card_method == "background_reference_recovery")
            obs.debug.update(debug)
            ch,cw=result.normalized.shape[:2]
            for x1,y1,x2,y2 in expected_regions(self.cfg["chip"]):
                corners=np.array([[x1*cw,y1*ch],[x2*cw,y1*ch],[x2*cw,y2*ch],[x1*cw,y2*ch]])
                obs.expected_chip_regions.append(project(corners,result.inverse).tolist())
                if self.pose_stabilizer is not None and not candidates:
                    patch = card_gray[int(y1*ch):int(np.ceil(y2*ch)), int(x1*cw):int(np.ceil(x2*cw))]
                    clipped = max(clipped, float(np.mean((patch < 8) | (patch > 248))))
            for item in debug.get("rejected_chip_candidates",[]):
                x,y,w,h=item["box"]
                corners=np.array([[x,y],[x+w,y],[x+w,y+h],[x,y+h]])
                obs.rejected_chips.append({**item,"polygon":project(corners,result.inverse).tolist()})
            if candidates:
                best = candidates[0]
                obs.score = best.score
                x,y,w,h = best.box
                corners = np.array([[x,y],[x+w,y],[x+w,y+h],[x,y+h]], np.float32)
                obs.chip_polygon = project(corners, result.inverse)
                center = project(np.array([[x+w/2,y+h/2]]),result.inverse)[0]
                obs.chip_box = best.box
                obs.chip_center = tuple(float(v) for v in center)
                ch,cw = result.normalized.shape[:2]
                obs.chip_relative = ((x+w/2)/cw,(y+h/2)/ch)
                # Detection is separate from whether this frame may drive an action.
                obs.chip_detected = (best.score >= self.cfg["chip"]["min_score"] and
                                     (len(candidates)==1 or best.score-candidates[1].score >= self.cfg["chip"]["ambiguity_margin"]))
                if obs.chip_detected and not position_confirmed(best.box, result.normalized.shape, self.cfg["chip"]):
                    # Keep the candidate as visible doubt. Dropping it altogether would
                    # make a card with an unusual contact position look like a back.
                    position_unconfirmed = True
                    obs.chip_detected = False
            if self.cfg["card"].get("reflective_stage", False) and obs.chip_detected:
                # A plain white card can have little surface texture. Measure
                # sharpness at the verified contacts as well as across the card.
                x, y, w, h = obs.chip_box
                patch = card_gray[y:y+h, x:x+w]
                blur = max(blur, float(cv2.Laplacian(patch, cv2.CV_64F).var()))
                if self.pose_stabilizer is not None:
                    pose_exposure = (float(patch.mean()), float(np.mean((patch < 8) | (patch > 248))))
                    if (self.cfg["chip"].get("contact_verification", False)
                            and best.method == "learned_hog"):
                        usable = ((patch >= 8) & (patch <= 248)).astype(np.uint8)
                        interior = cv2.erode(usable, np.ones((3, 3), np.uint8)).astype(bool)
                        if np.mean(interior) >= .50:
                            unclipped_edges = cv2.Laplacian(patch, cv2.CV_64F)[interior]
                            contact_detail_visible = (np.var(unclipped_edges) >= q["min_blur_variance"]
                                                      and np.std(patch[interior]) >= 6.)
            elif self.pose_stabilizer is not None and not candidates and blur < q["min_blur_variance"]:
                # A uniform back can be sharp at its outline even with no interior detail.
                outline = np.zeros_like(gray)
                cv2.polylines(outline, [np.rint(result.quad).astype(np.int32)], True, 255, 5)
                boundary = cv2.Laplacian(gray, cv2.CV_32F)[outline != 0]
                if boundary.size:
                    blur = max(blur, float(boundary.var()))
            obs.debug["quality"] = {"blur_variance":blur,"brightness":brightness,"clipped_fraction":clipped,"motion":None if still_image else motion}
            stage_calibrated = self.cfg["orientation"].get("stage_calibrated", True)
            axis_reason = None
            if stage_calibrated:
                # An unaligned card must not request a physical flip.
                axis_probe = tuple((result.quad[1]+result.quad[2])/2)
                _, axis_reason = classify(result.quad, axis_probe, self.cfg["orientation"])
            quality_ok=(blur>=q["min_blur_variance"] and q["min_brightness"]<brightness<q["max_brightness"] and clipped<=q["max_clipped_fraction"])
            # A verified contact can be legible on a clipped white or black face.
            # Absence still requires a usable view of the expected contact regions.
            pose_quality_ok = quality_ok
            if pose_exposure is not None:
                contact_brightness, contact_clipped = pose_exposure
                pose_quality_ok = (blur >= q["min_blur_variance"]
                                   and q["min_brightness"] < contact_brightness < q["max_brightness"]
                                   and contact_clipped <= q["max_clipped_fraction"]) or contact_detail_visible
                obs.debug["quality"].update(contact_brightness=contact_brightness,
                                            contact_clipped_fraction=contact_clipped)
            if pose_quality_ok:
                obs.chip_presence="PRESENT" if obs.chip_detected else "UNCERTAIN" if candidates else "NOT_DETECTED"
            if self.card_hint is not None and pose_quality_ok and not obs.chip_detected:
                box = self._flipped_chip_end(result.normalized)
                if box is not None:
                    x, y, w, h = box
                    corners = np.array([[x, y], [x+w, y], [x+w, y+h], [x, y+h]], np.float32)
                    obs.chip_polygon = project(corners, result.inverse)
                    obs.chip_center = tuple(float(v) for v in project(np.array([[x+w/2, y+h/2]]), result.inverse)[0])
                    obs.chip_box, obs.chip_detected, obs.chip_presence = box, True, "PRESENT"
                    position_unconfirmed = False
                    obs.debug["chip_method"] = "flipped_end"
            axis=(result.quad[1]-result.quad[0]+result.quad[2]-result.quad[3])/2
            obs.card_axis_angle_deg=float(np.degrees(np.arctan2(axis[1],axis[0]))%180)
            if obs.chip_detected:
                delta=np.asarray(obs.chip_center)-result.quad.mean(axis=0)
                obs.chip_direction_deg=float(np.degrees(np.arctan2(delta[1],delta[0]))%360)
            if not quality_ok:
                obs.reason = "low_image_quality"
            elif motion > q["max_motion"]:
                obs.reason = "motion_or_first_frame"
            elif axis_reason in ("unexpected_card_axis", "invalid_stage_projection", "degenerate_card"):
                obs.reason = axis_reason
            elif not candidates:
                obs.status, obs.reason, obs.score = Status.CHIP_NOT_VISIBLE, "no_chip_candidate", result.score
            else:
                if position_unconfirmed:
                    obs.reason = "chip_position_unconfirmed"
                elif best.score < self.cfg["chip"]["min_score"]:
                    obs.reason = "weak_chip_candidate"
                elif len(candidates)>1 and best.score-candidates[1].score < self.cfg["chip"]["ambiguity_margin"]:
                    obs.reason = "ambiguous_chip_candidates"
                elif not stage_calibrated:
                    obs.reason = "chip_visible_stage_unverified"
                else:
                    obs.status, obs.reason = classify(result.quad, obs.chip_center, self.cfg["orientation"])
            if self.pose_stabilizer is not None:
                if not pose_quality_ok:
                    obs.pose_reason = "low_image_quality"
                elif motion > q["max_motion"]:
                    obs.pose_reason = "motion_or_first_frame"
                elif position_unconfirmed:
                    obs.pose_reason = "chip_position_unconfirmed"
                elif candidates and not obs.chip_detected:
                    obs.pose_reason = ("weak_chip_candidate" if candidates[0].score < self.cfg["chip"]["min_score"]
                                       else "ambiguous_chip_candidates")
        return self._finish(source_shape,frame,obs,started,still_image)

    def _chip_confirms(self, card: np.ndarray) -> bool:
        """A clear contact where contacts are: the card found by its size alone is a card."""
        chip = self.cfg["chip"]
        candidates, _ = self.chip.detect(card)
        return bool(candidates) and candidates[0].score >= chip["min_score"] and (
            len(candidates) == 1 or candidates[0].score - candidates[1].score >= chip["ambiguity_margin"]) and \
            position_confirmed(candidates[0].box, card.shape, chip)

    def _flipped_chip_end(self, card: np.ndarray):
        """Flipped (auto mode): the card is flipped only when its chip faces down, so the chip is
        there, seen blurred through the plate. Which end of the card holds it is enough: the end
        that looks more like a contact than the other, by a clear margin. None = no clear answer."""
        if self.chip.learned is None:
            return None
        gray = cv2.cvtColor(card, cv2.COLOR_BGR2GRAY)
        ends = []
        for region in ([.03, .15, .42, .85], [.58, .15, .97, .85]):
            found = self.chip.learned.detect(gray, minimum=-5., search_regions=[region])
            ends.append(max(found, key=lambda item: item[1], default=(None, -np.inf)))
        (first, first_score), (second, second_score) = ends
        if abs(first_score - second_score) < self.cfg["chip"].get("flipped_end_margin", .2):
            return None
        return first if first_score > second_score else second

    def _finish(self,source_shape,frame,obs,started,still_image=False):
        sh,sw=source_shape
        fh,fw=frame.shape[:2]
        rotation=self.cfg["input"]["rotation"]
        rh,rw=(fw,fh) if rotation in (90,270) else (fh,fw)
        resize=np.diag([rw/sw,rh/sh,1.])
        rotate={0:np.eye(3),90:np.array([[0,-1,rh-1],[1,0,0],[0,0,1]]),
                180:np.array([[-1,0,rw-1],[0,-1,rh-1],[0,0,1]]),
                270:np.array([[0,1,0],[-1,0,rw-1],[0,0,1]])}[rotation]
        matrix=rotate@resize
        if self.cfg["input"]["mirror"]:
            matrix=np.array([[-1,0,fw-1],[0,1,0],[0,0,1]])@matrix
        if self.cfg["input"].get("stage_homography") is not None:
            matrix=np.asarray(self.cfg["input"]["stage_homography"],np.float64)@matrix
        inverse = np.linalg.inv(matrix)
        if obs.chip_center is not None:
            obs.chip_source_center=project([obs.chip_center],inverse)[0].tolist()
        if obs.chip_polygon is not None:
            obs.chip_source_polygon=project(obs.chip_polygon,inverse).tolist()
        if (obs.chip_presence == "PRESENT" and obs.chip_direction_deg is not None
                and obs.card_quad is not None and obs.chip_source_center is not None):
            card_center = project([obs.card_quad.mean(axis=0)], inverse)[0]
            dx, dy = np.asarray(obs.chip_source_center) - card_center
            if abs(dx) >= abs(dy):
                obs.chip_image_side = "RIGHT" if dx > 0 else "LEFT"
            else:
                obs.chip_image_side = "DOWN" if dy > 0 else "UP"
        if self.pose_stabilizer is not None:
            obs.card_pose = CardPose.UNKNOWN
            if obs.card_quad is None:
                obs.pose_reason = "ambiguous_card" if obs.debug.get("card_method") == "ambiguous" else "no_card"
            elif obs.pose_reason is None:
                # A stage calibration defines the same axes used by the rectified preview and motor tracking.
                calibrated = self.cfg["input"].get("stage_homography") is not None
                quad = obs.card_quad if calibrated else project(obs.card_quad, inverse)
                chip = obs.chip_center if calibrated else obs.chip_source_center
                obs.card_pose, obs.pose_reason = classify_pose(quad, chip, obs.chip_presence, self.cfg["orientation"])
            if not still_image:
                # Bridge only dropouts (missed card, glare, blur, motion); an unknown caused by the
                # card's own geometry means it was bumped or is turning, so the old pose is stale.
                obs.stable_card_pose = self.pose_stabilizer.update(
                    obs.card_pose, hold=obs.pose_reason not in POSE_CHANGED_REASONS)
                obs.pose_held = self.pose_stabilizer.holding
        obs.processing_ms=(time.perf_counter()-started)*1000
        return frame, obs
