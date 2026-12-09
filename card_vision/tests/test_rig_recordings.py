"""Real rig camera recordings, kept OUT of the repository (they show real card details).

Each recording is a folder of numbered JPEG frames plus labels.json ({"side": "front" | "back"}),
under CARDVISION_RIG_RECORDINGS or, by default, %LOCALAPPDATA%/MECapstone/rig_recordings.
Without recordings on this machine the tests are skipped.
"""
import json
import os
from pathlib import Path
import unittest

import cv2

from cardvision.config import load_config
from cardvision.vision.pipeline import VisionPipeline

ROOT = Path(__file__).resolve().parents[1]
FOLDER = Path(os.environ.get("CARDVISION_RIG_RECORDINGS")
              or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MECapstone" / "rig_recordings")
RECORDINGS = sorted(path.parent for path in FOLDER.glob("*/labels.json"))


def stable_poses(folder: Path) -> list[str]:
    pipeline = VisionPipeline(load_config(ROOT / "config_turntable.yaml"))
    poses = []
    frames = sorted(folder.glob("*.jpg"))[::2]  # ~7.5 fps, like a busy Pi
    for index, path in enumerate(frames):
        frame = cv2.imread(str(path))
        _, observation = pipeline.process(frame, index, index / 7.5)
        poses.append(str(observation.stable_card_pose).split(".")[-1])
    return poses


@unittest.skipUnless(RECORDINGS, f"no rig recordings in {FOLDER}")
class RigRecordingTests(unittest.TestCase):
    def test_recorded_cards_get_the_right_side(self):
        for folder in RECORDINGS:
            with self.subTest(recording=folder.name):
                side = json.loads((folder / "labels.json").read_text(encoding="utf-8-sig"))["side"]
                poses = stable_poses(folder)
                wrong = [pose for pose in poses if pose != "UNKNOWN" and not pose.lower().startswith(side)]
                right = [pose for pose in poses if pose.lower().startswith(side)]
                # A wrong side is never acceptable (it flips a card that is already right);
                # "not sure yet" only costs time.
                self.assertEqual(wrong, [], f"{len(wrong)} stable frames read as the other side")
                self.assertGreaterEqual(len(right), len(poses) // 10, "too few frames recognised at all")


if __name__ == "__main__":
    unittest.main()
