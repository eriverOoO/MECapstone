"""Flipped card seen through the clear plate: found from the size and angle remembered before the flip."""
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from cardvision.config import load_config
from cardvision.vision.card_detector import CardDetector


def flipped_view(card_x=420, card_y=140) -> np.ndarray:
    """A faint card whose right side runs into a dark plate rail: its outline never closes."""
    rng = np.random.default_rng(3)
    frame = np.full((540, 960, 3), 120, np.uint8)
    frame = cv2.add(frame, rng.integers(0, 6, frame.shape, dtype=np.uint8))
    cv2.rectangle(frame, (card_x, card_y), (card_x + 268, card_y + 168), (150, 175, 160), -1)
    cv2.rectangle(frame, (card_x + 262, 40), (card_x + 300, 500), (40, 40, 40), -1)  # rail over the card's right end
    return cv2.GaussianBlur(frame, (7, 7), 0)


class RememberedCardTests(unittest.TestCase):
    def setUp(self):
        cfg = load_config(Path(__file__).resolve().parents[1] / "config_turntable.yaml")["card"]
        self.detector = CardDetector({**cfg, "fixed_roi": None})
        # the card before the flip, somewhere else and slightly turned
        self.hint = np.array([[300, 260], [568, 266], [564, 434], [296, 428]], np.float32)

    def outline_not_found(self):
        """The plate case: none of the outline detectors finds the card."""
        names = ("_line_candidates", "_reflective_candidates", "_background_candidates", "_recover_color_outline")
        no_contour = lambda edges, bounds, frame, debug, **_: debug.update(contours=frame) or []  # noqa: E731
        return [patch.object(self.detector, "_edge_candidates", side_effect=no_contour)] + \
            [patch.object(self.detector, name, return_value=[]) for name in names]

    def detect(self, frame, hint):
        patches = self.outline_not_found()
        for p in patches:
            p.start()
        try:
            return self.detector.detect(frame, hint=hint)
        finally:
            for p in patches:
                p.stop()

    def test_found_where_it_fits_with_the_remembered_size(self):
        frame = flipped_view()
        self.assertIsNone(self.detect(frame, None).quad)
        result = self.detect(frame, self.hint)
        self.assertEqual(result.debug["card_method"], "remembered_card")
        self.assertLess(np.linalg.norm(result.quad.mean(axis=0) - [420 + 134, 140 + 84]), 12)

    def test_nothing_card_sized_is_not_a_card(self):
        frame = np.full((540, 960, 3), 120, np.uint8)
        self.assertIsNone(self.detect(frame, self.hint).quad)


if __name__ == "__main__":
    unittest.main()
