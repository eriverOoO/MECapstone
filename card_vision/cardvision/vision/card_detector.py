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
            limit=self.cfg.get("max_corner_deviation_deg")
            if limit is not None:
                # Seen from above, a card has square corners. A card half under a guide is cut
                # along the guide into a slanted shape: it is not a whole card.
                sides=np.roll(candidate,-1,axis=0)-candidate
                back=np.roll(candidate,1,axis=0)-candidate
                cosine=np.abs(np.sum(sides*back,axis=1))/np.maximum(1e-6,np.linalg.norm(sides,axis=1)*np.linalg.norm(back,axis=1))
                if np.degrees(np.arcsin(np.clip(cosine.max(),0,1)))>limit:
                    continue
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

    def _line_candidates(self, edges: np.ndarray, gray: np.ndarray, bounds: tuple,
                         frame: np.ndarray | None = None) -> list:
        """Card from straight edges when its outline does not close.

        On the round turntable a card corner often touches the rim, so the card's outline
        merges with the rim circle and never becomes a 4-corner contour. Its straight sides
        are still there: pair parallel lines, pair them with a perpendicular pair of card
        proportions, and keep the rectangle whose sides are on edges and whose inside differs
        from its outside (grid lines or tape have the same brightness on both sides).
        """
        x0, y0, x1, y1 = bounds
        height, width = edges.shape
        frame_area = width * height
        found = cv2.HoughLinesP(edges[y0:y1, x0:x1], 1, np.pi / 180, 40,
                                minLineLength=max(20, .06 * min(width, height)), maxLineGap=8)
        if found is None:
            return []
        chroma = None if frame is None else cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)[:, :, 1:].astype(int)
        segments = sorted((s[0].astype(np.float64) + [x0, y0, x0, y0] for s in found),
                          key=lambda s: -np.hypot(s[2] - s[0], s[3] - s[1]))[:40]
        lines = []  # (angle mod 180, unit normal, offset along the normal)
        for xa, ya, xb, yb in segments:
            angle = np.degrees(np.arctan2(yb - ya, xb - xa)) % 180
            normal = np.array([-(yb - ya), xb - xa]) / max(1e-6, np.hypot(xb - xa, yb - ya))
            lines.append((angle, normal, float(normal @ [xa, ya])))

        def angle_gap(a, b):
            return abs((a - b + 90) % 180 - 90)

        pairs = []  # parallel lines a card side apart: (angle, normal, offset 1, offset 2)
        for i, (ai, ni, oi) in enumerate(lines):
            for aj, nj, oj in lines[i + 1:]:
                if angle_gap(ai, aj) < 3:
                    oj = oj if ni @ nj > 0 else -oj
                    if abs(oi - oj) > 20:
                        pairs.append((ai, ni, oi, oj))
        dilated = cv2.dilate(edges, np.ones((5, 5), np.uint8))
        best = None
        for p, (ap, np_, op1, op2) in enumerate(pairs):
            for aq, nq, oq1, oq2 in pairs[p + 1:]:
                if abs(angle_gap(ap, aq) - 90) > 3:
                    continue
                long_side, short_side = sorted((abs(op1 - op2), abs(oq1 - oq2)), reverse=True)
                error = abs(long_side / short_side - self.cfg["aspect_ratio"]) / self.cfg["aspect_ratio"]
                if error > self.cfg["aspect_tolerance"] or not (
                        self.cfg["min_area_fraction"] < long_side * short_side / frame_area < self.cfg["max_area_fraction"]):
                    continue
                corners = np.array([np.linalg.solve(np.array([np_, nq]), [a, b])
                                    for a, b in ((op1, oq1), (op1, oq2), (op2, oq2), (op2, oq1))], np.float32)
                if corners[:, 0].min() < x0 + 3 or corners[:, 1].min() < y0 + 3 or \
                        corners[:, 0].max() > x1 - 4 or corners[:, 1].max() > y1 - 4:
                    continue
                support, contrast = self._side_evidence(corners, dilated, gray, chroma)
                if support < .8 or contrast < .6:
                    continue
                score = float(.6 * (1 - error) + .4 * support)
                if best is None or score > best[1]:
                    best = (long_side * short_side, score, order_quad(corners))
        return [best] if best is not None else []

    @staticmethod
    def _side_evidence(corners: np.ndarray, dilated: np.ndarray, gray: np.ndarray,
                       chroma: np.ndarray | None = None, worst_side: bool = True) -> tuple[float, float]:
        """Fraction of the perimeter on edges, and with the same-signed brightness step across it
        (on its worst side, or on average over the sides when one may be hidden)."""
        height, width = gray.shape
        t = np.linspace(.05, .95, 24)[:, None]
        ends = np.roll(corners, -1, axis=0)
        points = (corners[:, None, :] + t[None] * (ends - corners)[:, None, :]).reshape(-1, 2)
        inward = corners.mean(axis=0) - points
        inward /= np.maximum(1e-6, np.linalg.norm(inward, axis=1, keepdims=True))
        samples = np.rint(np.stack([points, points + 6 * inward, points - 6 * inward])).astype(int)
        inside_frame = np.all((samples[..., 0] >= 0) & (samples[..., 0] < width) &
                              (samples[..., 1] >= 0) & (samples[..., 1] < height), axis=0)
        if not inside_frame.any():
            return 0.0, 0.0
        on, inner, outer = samples[0], samples[1], samples[2]
        on_edge = dilated[on[inside_frame, 1], on[inside_frame, 0]] > 0
        # A card is one object: its inside is brighter than its surroundings on every side (or
        # darker on every side). A rectangle made of a card side, a wall edge and grid lines is not.
        step = gray[inner[:, 1].clip(0, height - 1), inner[:, 0].clip(0, width - 1)].astype(int) -             gray[outer[:, 1].clip(0, height - 1), outer[:, 0].clip(0, width - 1)].astype(int)
        side = np.arange(len(step)) // len(t)
        sign = 1 if (step[inside_frame] > 12).sum() >= (step[inside_frame] < -12).sum() else -1
        good = sign * step > 12
        if chroma is not None:  # a colored card next to something equally bright (white sheet, rim) differs in color
            good |= np.linalg.norm(chroma[inner[:, 1].clip(0, height - 1), inner[:, 0].clip(0, width - 1)] -
                                   chroma[outer[:, 1].clip(0, height - 1), outer[:, 0].clip(0, width - 1)], axis=1) > 18
        per_side = [good[(side == k) & inside_frame].mean() for k in range(4)
                    if ((side == k) & inside_frame).any()]
        return float(on_edge.mean()), float(min(per_side) if worst_side else np.mean(per_side))

    def _hint_candidates(self, edge_maps: list, gray: np.ndarray, frame: np.ndarray, hint, bounds: tuple,
                         min_support: float, angles=None, open_end: bool = False, keep: int = 1) -> list:
        """The remembered card (its size and angle), wherever it fits the edges best.

        Flipped, the card is seen through the clear plate: its outline is faint and runs into
        the plate frame, so it never closes. Size and angle are known from before the flip and
        only where it lies is searched, with some slack in angle and size because the card can
        shift a little while it is flipped. angles: long-axis angles to try instead (degrees).
        """
        hint = order_quad(np.asarray(hint, np.float32))
        long_side = (hint[1] - hint[0] + hint[2] - hint[3]) / 2
        short_side = (hint[3] - hint[0] + hint[2] - hint[1]) / 2
        length, breadth = float(np.linalg.norm(long_side)), float(np.linalg.norm(short_side))
        if breadth < 10:
            return []
        x0, y0, x1, y1 = bounds
        height, width = edge_maps[0].shape
        mask = np.zeros((height, width), np.uint8)
        for edges in edge_maps:
            mask |= edges
        mask[:y0], mask[y1:], mask[:, :x0], mask[:, x1:] = 0, 0, 0, 0
        hint_angle = float(np.degrees(np.arctan2(long_side[1], long_side[0])))
        # Searched at half size: fast enough for every flipped frame, and a few pixels are plenty
        # to tell which end of the card holds the chip.
        small = (width // 2, height // 2)
        small_mask = cv2.resize(cv2.dilate(mask, np.ones((2, 2), np.uint8)), small, interpolation=cv2.INTER_NEAREST)
        small_gray = cv2.resize(gray, small, interpolation=cv2.INTER_AREA)
        sw, sh = small
        found = []  # (edge support, corners)
        if angles is None:
            angles = [hint_angle + turn for turn in (-6, -4, -2, 0, 2, 4, 6)]
        for angle in angles:
            # Rotate so this card angle is horizontal: each side is then a row or a column. A side
            # counts only edge pixels running along it (glare, film wrinkles and print run every way).
            rotation = cv2.getRotationMatrix2D((sw / 2, sh / 2), angle, 1.0)
            upright = cv2.warpAffine(small_mask, rotation, small, flags=cv2.INTER_NEAREST) > 0
            gray_upright = cv2.warpAffine(small_gray, rotation, small, flags=cv2.INTER_LINEAR)
            gx = np.abs(cv2.Sobel(gray_upright, cv2.CV_32F, 1, 0, ksize=3))
            gy = np.abs(cv2.Sobel(gray_upright, cv2.CV_32F, 0, 1, ksize=3))
            along_rows = cv2.dilate((upright & (gy > 2 * gx)).astype(np.uint8), np.ones((4, 1), np.uint8))
            along_cols = cv2.dilate((upright & (gx > 2 * gy)).astype(np.uint8), np.ones((1, 4), np.uint8))
            rows = np.pad(np.cumsum(along_rows, axis=1, dtype=np.int32), ((0, 0), (1, 0)))
            cols = np.pad(np.cumsum(along_cols, axis=0, dtype=np.int32), ((1, 0), (0, 0)))
            back = cv2.invertAffineTransform(rotation)
            for scale in (.9, 1.0, 1.1):
                w, h = round(length * scale / 2), round(breadth * scale / 2)
                if w >= sw or h >= sh:
                    continue
                horizontal = (rows[:, w:] - rows[:, :-w]).astype(np.float32) / w  # [y, x]: row y from x to x+w
                vertical = (cols[h:, :] - cols[:-h, :]).astype(np.float32) / h    # [y, x]: column x from y to y+h
                top, bottom = horizontal[:sh - h + 1, :sw - w + 1], horizontal[h - 1:, :sw - w + 1]
                left, right = vertical[:, :sw - w + 1], vertical[:, w - 1:]
                if open_end:  # one end may be hidden: the long sides and the other end place the card
                    end = np.maximum(left, right)
                    score = (top + bottom + end) / 3
                    score[np.minimum(np.minimum(top, bottom), end) < .35] = 0
                else:
                    score = (top + right + bottom + left) / 4
                    score[np.minimum(np.minimum(top, bottom), np.minimum(left, right)) < .35] = 0
                best = np.argpartition(score, -400, axis=None)[-400:]
                peaks = []  # a few separate places per angle and size, best first
                for flat in best[np.argsort(score.flat[best])[::-1]]:
                    y, x = np.unravel_index(flat, score.shape)
                    if score[y, x] < min_support or len(peaks) == 4:
                        break
                    if any(abs(x - px) < 10 and abs(y - py) < 10 for px, py in peaks):
                        continue
                    peaks.append((x, y))
                    upright_corners = np.array([[x, y], [x + w - 1, y], [x + w - 1, y + h - 1], [x, y + h - 1]], np.float32)
                    corners = cv2.transform(upright_corners[None], back)[0] * 2
                    if corners[:, 0].min() < x0 + 3 or corners[:, 1].min() < y0 + 3 or \
                            corners[:, 0].max() > x1 - 4 or corners[:, 1].max() > y1 - 4:
                        continue
                    found.append((float(score[y, x]), corners))
        if not found:
            return []
        # Rectangles of card size also form along the plate frame and the rim. The card itself
        # differs from its surroundings (brightness or color) across its sides.
        chroma = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)[:, :, 1:].astype(int)
        ranked = sorted(found, reverse=True, key=lambda item: item[0] + self._side_evidence(
            item[1], mask, gray, chroma, worst_side=False)[1])
        return [(length * breadth, support, order_quad(corners)) for support, corners in ranked[:keep]]

    def _known_size_candidates(self, edge_maps: list, gray: np.ndarray, frame: np.ndarray, size_quad,
                               bounds: tuple) -> list:
        """A card of the known size along two straight long sides, for a card whose ends are lost.

        The camera does not move, so every card has the size last measured. When an end runs into
        the ring or under its edge, the outline does not close, but the two long sides are still
        straight lines one card width apart: they give the angle, and the card of known size is
        then fitted along them like the remembered card.
        """
        size_quad = order_quad(np.asarray(size_quad, np.float32))
        breadth = float(np.linalg.norm((size_quad[3] - size_quad[0] + size_quad[2] - size_quad[1]) / 2))
        x0, y0, x1, y1 = bounds
        found = cv2.HoughLinesP(edge_maps[0][y0:y1, x0:x1], 1, np.pi / 180, 40,
                                minLineLength=max(20, round(.5 * breadth)), maxLineGap=8)
        if found is None:
            return []
        lines = []  # (angle mod 180, unit normal, offset along the normal)
        for xa, ya, xb, yb in (s[0].astype(np.float64) + [x0, y0, x0, y0] for s in found[:60]):
            normal = np.array([-(yb - ya), xb - xa]) / max(1e-6, np.hypot(xb - xa, yb - ya))
            lines.append((np.degrees(np.arctan2(yb - ya, xb - xa)) % 180, normal, float(normal @ [xa, ya])))
        angles = []
        for i, (ai, ni, oi) in enumerate(lines):
            for aj, nj, oj in lines[i + 1:]:
                gap = abs((ai - aj + 90) % 180 - 90)
                distance = abs(oi - (oj if ni @ nj > 0 else -oj))
                if gap < 3 and abs(distance - breadth) < .12 * breadth and \
                        all(abs((ai - a + 90) % 180 - 90) > 2 for a in angles):
                    angles.append(ai)
        if not angles:
            return []
        tries = [a + turn for a in angles[:3] for turn in (-2, 0, 2)]
        return self._hint_candidates(edge_maps, gray, frame, size_quad, bounds,
                                     self.cfg.get("remembered_min_score", .70), angles=tries, open_end=True,
                                     keep=6)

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

    def detect(self, frame: np.ndarray, hint=None, size_hint=None) -> CardResult:
        """hint: a card quad remembered from before a flip; used only when no card is found.
        size_hint: a recently measured card quad (its size only) for a card whose ends are lost;
        a card found this way ("known_size_card") still needs the caller's confirmation."""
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
            approximation = self.cfg.get("edge_approximation", .04)
            candidates = self._edge_candidates(edges, bounds, frame, debug, approximation=approximation)
            enhanced = cv2.createCLAHE(clipLimit=2., tileGridSize=(8, 8)).apply(gray)
            enhanced_edges = cv2.Canny(cv2.GaussianBlur(enhanced, (3, 3), 0), 12, 36)
            enhanced_edges = cv2.morphologyEx(enhanced_edges, cv2.MORPH_CLOSE, kernel)
            debug["enhanced_edges"] = enhanced_edges
            enhanced_debug = {}
            candidates.extend(self._edge_candidates(enhanced_edges, bounds, frame,
                                                    enhanced_debug, approximation=approximation))
            debug["enhanced_contours"] = enhanced_debug["contours"]
            if not candidates and hint is None:
                candidates = self._line_candidates(edges, gray, bounds, frame)
                if candidates:
                    debug["card_method"] = "reflective_lines"
        else:
            candidates = self._edge_candidates(edges, bounds, frame, debug)
        if not use_reference and hint is not None:
            # Flipped: the turntable fallbacks below cannot see through the plate; the
            # remembered card is searched instead (after the closed-outline passes above).
            if candidates:
                debug["card_method"] = "reflective_edges" if reflective else "edge"
        elif not use_reference:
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
        if (quad is None or score < self.cfg["min_score"]) and hint is not None:
            found = self._hint_candidates([edges, debug.get("enhanced_edges", edges)], gray, frame, hint, bounds,
                                          self.cfg.get("remembered_min_score", .70))
            if found:
                _, score, quad = found[0]
                debug["card_method"] = "remembered_card"
        elif (quad is None or score < self.cfg["min_score"]) and size_hint is not None \
                and debug.get("card_method") != "ambiguous":
            found = self._known_size_candidates([edges, debug.get("enhanced_edges", edges)], gray, frame,
                                                size_hint, bounds)
            if found:
                _, score, quad = found[0]
                debug["card_method"] = "known_size_card"  # the caller must confirm it (a chip)
                debug["known_size_quads"] = [q for _, _, q in found]  # other places, best first
        if quad is None or score < self.cfg["min_score"]:
            return CardResult(None, score, None, None, debug)
        return self.result_for(frame, quad, score, debug)

    def result_for(self, frame: np.ndarray, quad: np.ndarray, score: float, debug: dict) -> CardResult:
        """The card at `quad`, warped to the normalized card image."""
        w = self.cfg["normalized_width"]
        h = round(w/self.cfg["aspect_ratio"])
        destination = np.array([[0,0], [w-1,0], [w-1,h-1], [0,h-1]], np.float32)
        transform = cv2.getPerspectiveTransform(quad.astype(np.float32), destination)
        normalized = cv2.warpPerspective(frame, transform, (w,h))
        debug["card"] = normalized
        return CardResult(quad, score, normalized, np.linalg.inv(transform), debug)
