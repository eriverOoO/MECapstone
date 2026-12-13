"""Card found from its straight sides when a corner touches the round turntable's rim."""
from pathlib import Path
import unittest

import cv2
import numpy as np

from cardvision.config import load_config
from cardvision.vision.card_detector import CardDetector

ROOT = Path(__file__).resolve().parents[1]


def stage(card_angle: float | None) -> np.ndarray:
    """Dark disk with a light rim on a white box, 960x540; optional pale card touching the rim."""
    image = np.full((540, 960, 3), 225, np.uint8)
    cv2.circle(image, (480, 260), 172, (150, 150, 150), -1)   # rim
    cv2.circle(image, (480, 260), 152, (70, 75, 40), -1)      # dark disk: the card corners reach the rim
    if card_angle is None:                                     # empty: faint grid under the acrylic
        for x in range(330, 640, 30):
            cv2.line(image, (x, 110), (x, 410), (85, 90, 50), 1)
    else:
        box = cv2.boxPoints(((485, 252), (262, 165), card_angle)).astype(np.int32)
        cv2.fillPoly(image, [box], (200, 215, 150))
    return image


class CardOnRimTests(unittest.TestCase):
    def setUp(self):
        self.detector = CardDetector(load_config(ROOT / "config_turntable.yaml")["card"])

    def lines(self, image):
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        edges = cv2.morphologyEx(cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 20, 60), cv2.MORPH_CLOSE,
                                 np.ones((5, 5), np.uint8))
        # the line fallback alone: the outline merges with the rim, so contours give no card here
        self.assertEqual(self.detector._edge_candidates(edges, (0, 0, 960, 540), image, {}, approximation=.06), [])
        return self.detector._line_candidates(edges, gray, (0, 0, 960, 540))

    def test_card_touching_the_rim_is_found(self):
        found = self.lines(stage(34.0))
        self.assertEqual(len(found), 1)
        (cx, cy), (w, h), _ = cv2.minAreaRect(found[0][2])
        self.assertLess(np.hypot(cx - 485, cy - 252), 8)
        self.assertAlmostEqual(max(w, h) / min(w, h), 262 / 165, delta=.1)

    def test_empty_stage_has_no_card(self):
        self.assertEqual(self.lines(stage(None)), [])
        self.assertIsNone(self.detector.detect(stage(None)).quad)

if __name__ == "__main__":
    unittest.main()
