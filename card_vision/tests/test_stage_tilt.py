"""A camera tilted toward the stage shortens one image direction; calibrate_stage undoes it."""
import copy
import unittest

import cv2
import numpy as np

from cardvision.config import load_config
from cardvision.vision.pipeline import VisionPipeline
from tools import generate_demo as demo
from tools.calibrate_stage import find_card, homography_for

CONFIG = load_config("config_turntable.yaml")
CONFIG["card"]["min_area_fraction"] = 0.020  # the synthetic scenes draw smaller cards than the rig
SQUASH = 0.8  # image y = stage y x cos(~37 deg)


def tilted_scene(status, vertical, tilt_deg=0.0, squash=SQUASH, long_px=290):
    card = cv2.resize(demo.synthetic_frame(status), (long_px, int(long_px / 1.586)), interpolation=cv2.INTER_AREA)
    h, w = card.shape[:2]
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    angle = np.radians(tilt_deg + (90 if vertical else 0))
    rot = np.array([[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]])
    corners = (src - [w / 2, h / 2]) @ rot.T
    corners[:, 1] *= squash
    corners += [480, 270]
    frame = np.full((540, 960, 3), 32, np.uint8)
    cv2.warpPerspective(card, cv2.getPerspectiveTransform(src, np.float32(corners)), (960, 540), frame,
                        borderMode=cv2.BORDER_TRANSPARENT)
    return frame


def orientation(cfg, frame):
    pose = VisionPipeline(cfg).process_image(frame)[1].card_pose.value
    return "V" if pose in ("BACK_VERTICAL", "FRONT_UP", "FRONT_DOWN") else \
        "H" if pose in ("BACK_HORIZONTAL", "FRONT_LEFT", "FRONT_RIGHT") else pose


class StageTiltTests(unittest.TestCase):
    def test_vertical_cards_need_the_correction_on_a_tilted_camera(self):
        raw = copy.deepcopy(CONFIG)
        calibrated = copy.deepcopy(CONFIG)
        calibration_frame = VisionPipeline(calibrated).prepare(tilted_scene("CHIP_NOT_VISIBLE", False, 5))
        calibrated["input"]["stage_homography"] = homography_for(find_card(calibrated, calibration_frame)).tolist()
        before, after = [], []
        for tilt in (-20, -10, 0, 10, 20):
            for vertical in (False, True):
                frame = tilted_scene("CHIP_NOT_VISIBLE", vertical, tilt)
                expected = "V" if vertical else "H"
                before.append(orientation(raw, frame) == expected)
                after.append(orientation(calibrated, frame) == expected)
        self.assertLess(sum(before), 10)   # without it some vertical cards are missed
        self.assertEqual(sum(after), 10)

    def test_homography_maps_the_card_to_a_true_rectangle(self):
        cfg = copy.deepcopy(CONFIG)
        frame = VisionPipeline(cfg).prepare(tilted_scene("CHIP_NOT_VISIBLE", True, 7))
        quad = find_card(cfg, frame)
        mapped = cv2.perspectiveTransform(quad.reshape(-1, 1, 2), homography_for(quad)).reshape(-1, 2)
        sides = [np.linalg.norm(mapped[(i + 1) % 4] - mapped[i]) for i in range(4)]
        self.assertAlmostEqual((sides[0] + sides[2]) / (sides[1] + sides[3]), 85.6 / 54.0, places=3)

    def test_pose_axis_uses_the_rectified_preview(self):
        cfg = copy.deepcopy(CONFIG)
        squash = .72
        cfg["input"]["stage_homography"] = [[1., 0., 0.], [0., 1 / squash, 270 * (1 - 1 / squash)], [0., 0., 1.]]
        raw = tilted_scene("CHIP_NOT_VISIBLE", True, 22, squash)
        _, observation = VisionPipeline(cfg).process_image(raw)
        self.assertEqual(observation.card_pose.value, "BACK_VERTICAL")

    def test_config_rejects_a_bad_matrix(self):
        import tempfile
        from pathlib import Path
        text = Path("config_turntable.yaml").read_text(encoding="utf-8").replace(
            "stage_homography: null", "stage_homography: [[1, 0], [0, 1]]")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.yaml"
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(path)


if __name__ == "__main__":
    unittest.main()
