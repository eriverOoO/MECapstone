"""Small dense HOG contact detector for perspective-normalized cards."""
from pathlib import Path

import cv2
import numpy as np

from .hog_detector import iou, make_hog


class LearnedChip:
    def __init__(self, path: Path | str):
        self.hog = make_hog("chip")
        with np.load(path, allow_pickle=False) as data:
            weights = data["weights"].astype(np.float32)
            self.threshold = float(data["threshold"].item())
        if (weights.shape != (self.hog.getDescriptorSize() + 1,) or not np.all(np.isfinite(weights))
                or not np.isfinite(self.threshold)):
            raise ValueError("Invalid turntable contact model")
        self.weights = weights
        self.hog.setSVMDetector(weights)

    def patch_score(self, gray: np.ndarray, box: tuple[int, int, int, int]) -> float:
        x, y, width, height = box
        patch = cv2.resize(gray[y:y+height, x:x+width], (32, 32), interpolation=cv2.INTER_AREA)
        descriptor = self.hog.compute(patch).ravel()
        return float(descriptor @ self.weights[:-1] + self.weights[-1])

    def detect(self, gray: np.ndarray, minimum: float | None = None, accept_box=None, *, search_regions=()) -> list:
        height, width = gray.shape
        results = []
        threshold = self.threshold if minimum is None else minimum
        scales = ((.109, .145), (.137, .177), (.165, .218), (.18, .265))
        for wf, hf in scales:
            sw = round(32 / wf)
            sh = round(32 / hf)
            scaled = cv2.resize(gray, (sw, sh), interpolation=cv2.INTER_AREA)
            windows = []
            for left, top, right, bottom in search_regions:
                # Include a scaled pixel for rounding back to image coordinates.
                x_start = max(0, int(np.ceil((left * sw - 17) / 4)) * 4)
                y_start = max(0, int(np.ceil((top * sh - 17) / 4)) * 4)
                x_end = min(sw - 32, int(right * sw - 15))
                y_end = min(sh - 32, int(bottom * sh - 15))
                windows.extend((x, y) for y in range(y_start, y_end + 1, 4) for x in range(x_start, x_end + 1, 4))
            if search_regions and not windows:
                continue
            locations, scores = self.hog.detect(scaled, hitThreshold=threshold, winStride=(4, 4),
                                                searchLocations=windows)
            for (x, y), score in zip(locations, scores):
                box = (round(x * width / sw), round(y * height / sh), round(32 * width / sw), round(32 * height / sh))
                if accept_box is not None and not accept_box(box):
                    continue
                if .07 < (box[0] + box[2] / 2) / width < .93 and .10 < (box[1] + box[3] / 2) / height < .90:
                    results.append((box, float(score)))
        kept = []
        for box, score in sorted(results, key=lambda item: item[1], reverse=True):
            if all(iou(box, other) < .28 for other, _ in kept):
                kept.append((box, score))
                if len(kept) == 12:
                    break
        return kept
