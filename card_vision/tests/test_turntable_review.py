"""Regression checks for reflective turntable review without stage calibration."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

import cv2
import numpy as np

from cardvision.config import load_config
from cardvision.models import CardPose, Status
from cardvision.vision.pipeline import VisionPipeline
from cardvision.vision.geometry import order_quad

ROOT = Path(__file__).resolve().parents[1]
from small_card_profile import small_card_profile

PROFILE = small_card_profile()  # rig profile, but accepting the smaller synthetic cards
DEMO_SPEC = importlib.util.spec_from_file_location("turntable_demo", ROOT / "tools" / "generate_demo.py")
demo = importlib.util.module_from_spec(DEMO_SPEC)
DEMO_SPEC.loader.exec_module(demo)


def small_card(status):
    frame = np.full((960, 720, 3), 32, dtype=np.uint8)
    frame[345:615, 120:600] = cv2.resize(demo.synthetic_frame(status), (480, 270),
                                       interpolation=cv2.INTER_AREA)
    return frame


class TurntableReviewTests(unittest.TestCase):
    def test_card_axis_uses_both_opposite_edges_under_perspective(self):
        quad = order_quad([[40, 0], [120, 0], [160, 100], [0, 100]])
        self.assertEqual(float(quad[1, 1] - quad[0, 1]), 0.)

    def test_small_card_front_tracks_input_side_without_stage_decision(self):
        config = load_config(PROFILE)
        image = small_card("CORRECT")
        self.assertFalse(VisionPipeline(load_config()).process_image(image)[1].card_detected)
        views = ((image, "RIGHT"), (cv2.rotate(image, cv2.ROTATE_180), "LEFT"),
                 (cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE), "DOWN"),
                 (cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE), "UP"))
        for frame, side in views:
            with self.subTest(side=side):
                _, observation = VisionPipeline(config).process_image(frame)
                self.assertEqual(observation.chip_presence, "PRESENT")
                self.assertEqual(observation.chip_image_side, side)
                self.assertEqual(observation.record()["chip_image_side"], side)
                self.assertEqual(observation.record()["card_pose"], f"FRONT_{side}")
                self.assertIsNone(observation.record()["stable_card_pose"])
                self.assertEqual(observation.status, Status.UNKNOWN)
                self.assertEqual(observation.reason, "chip_visible_stage_unverified")

    def test_visible_back_and_empty_frame_are_distinct(self):
        pipeline = VisionPipeline(load_config(PROFILE))
        image = small_card("CHIP_NOT_VISIBLE")
        _, back = pipeline.process_image(image)
        _, vertical = pipeline.process_image(cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE))
        _, empty = pipeline.process_image(small_card("NO_CARD"))
        self.assertTrue(back.card_detected)
        self.assertEqual(back.chip_presence, "NOT_DETECTED")
        self.assertIsNone(back.chip_image_side)
        self.assertEqual(back.card_pose, CardPose.BACK_HORIZONTAL)
        self.assertEqual(vertical.card_pose, CardPose.BACK_VERTICAL)
        self.assertFalse(empty.card_detected)
        self.assertEqual(empty.chip_presence, "UNKNOWN")
        self.assertEqual(empty.card_pose, CardPose.UNKNOWN)

    def test_diagonal_card_is_detected_but_pose_is_unknown(self):
        image = small_card("CORRECT")
        height, width = image.shape[:2]
        transform = cv2.getRotationMatrix2D((width / 2, height / 2), 45, 1)
        image = cv2.warpAffine(image, transform, (width, height), borderValue=(32, 32, 32))
        _, observation = VisionPipeline(load_config(PROFILE)).process_image(image)
        self.assertTrue(observation.card_detected)
        self.assertEqual(observation.card_pose, CardPose.UNKNOWN)

    def test_blank_back_and_empty_reflective_stage(self):
        pipeline = VisionPipeline(load_config(PROFILE))
        stage = np.full((540, 960, 3), 168, dtype=np.uint8)
        cv2.circle(stage, (480, 270), 120, (142, 142, 142), 2)
        self.assertEqual(pipeline.process_image(stage)[1].card_pose, CardPose.UNKNOWN)
        stage[212:328, 388:572] = 192
        self.assertEqual(pipeline.process_image(stage)[1].card_pose, CardPose.BACK_HORIZONTAL)

    def test_empty_reference_removes_stationary_tape_edges(self):
        pipeline = VisionPipeline(load_config(PROFILE))
        stage = np.full((540, 960, 3), 168, dtype=np.uint8)
        cv2.circle(stage, (480, 270), 156, (140, 140, 140), 3)
        placed = stage.copy()
        placed[200:340, 368:592] = (50, 43, 33)
        for image in (stage, placed):
            film = image[:, 476:498]
            image[:, 476:498] = cv2.addWeighted(film, .60, np.full_like(film, 240), .40, 0)
        pipeline.set_background(stage)
        self.assertFalse(pipeline.process_image(stage)[1].card_detected)
        _, observation = pipeline.process_image(placed)
        self.assertTrue(observation.card_detected)
        self.assertEqual(observation.card_method, "background_reference")
        angle = observation.card_axis_angle_deg
        self.assertLess(min(angle, 180. - angle), 1.)

    def test_empty_reference_tolerates_a_camera_exposure_change(self):
        pipeline = VisionPipeline(load_config(PROFILE))
        empty = np.full((540, 960, 3), 145, dtype=np.uint8)
        cv2.circle(empty, (480, 270), 158, (110, 110, 110), 3)
        cv2.line(empty, (443, 123), (486, 417), (185, 185, 185), 5)
        pipeline.set_background(empty)
        bright = cv2.add(empty, (27, 27, 27, 0))
        self.assertFalse(pipeline.process_image(bright)[1].card_detected)
        bright[205:335, 376:584] = 91
        _, observation = pipeline.process_image(bright)
        self.assertTrue(observation.card_detected)
        self.assertEqual(observation.card_method, "background_reference")

    def test_reference_recovers_a_faint_card_without_detecting_the_empty_stage(self):
        config = load_config(PROFILE)
        stage = np.full((540, 960, 3), 145, dtype=np.uint8)
        card = stage.copy()
        card[205:335, 376:584] = 158
        pipeline = VisionPipeline(config)
        pipeline.set_background(stage)
        self.assertFalse(pipeline.process_image(stage)[1].card_detected)
        found = pipeline.process_image(card)[1]
        self.assertEqual(found.card_method, "background_reference_recovery")
        self.assertLess(min(found.card_axis_angle_deg, 180 - found.card_axis_angle_deg), 1.)

    def test_ambiguous_model_contacts_do_not_confirm_the_back(self):
        pipeline = VisionPipeline(load_config(PROFILE))
        model = Mock(threshold=1.15)
        model.detect.return_value = [((50, 98, 42, 34), 1.31), ((290, 98, 42, 34), 1.29)]
        model.patch_score.return_value = -1.
        pipeline.chip.learned = model
        pipeline.cfg["quality"]["min_blur_variance"] = 0.
        stage = np.full((540, 960, 3), 168, dtype=np.uint8)
        stage[212:328, 388:572] = 192
        found = pipeline.process_image(stage)[1]
        self.assertTrue(found.card_detected)
        self.assertEqual(found.chip_presence, "UNCERTAIN")
        self.assertEqual(found.card_pose, CardPose.UNKNOWN)

    def test_overexposed_card_can_have_a_legible_chip(self):
        pipeline = VisionPipeline(load_config(PROFILE))
        stage = np.full((540, 960, 3), 150, dtype=np.uint8)
        stage[202:338, 372:588] = 255
        _, blank = pipeline.process_image(stage)
        self.assertEqual(blank.card_pose, CardPose.UNKNOWN)
        self.assertEqual(blank.pose_reason, "low_image_quality")

        cv2.rectangle(stage, (532, 263), (560, 284), (96, 177, 211), cv2.FILLED)
        for x in (540, 551):
            cv2.line(stage, (x, 265), (x, 282), (58, 85, 101), 1)
        for y in (270, 277):
            cv2.line(stage, (534, y), (558, y), (58, 85, 101), 1)
        _, front = pipeline.process_image(stage)
        self.assertGreater(front.debug["quality"]["clipped_fraction"], .90)
        self.assertEqual(front.card_pose, CardPose.FRONT_RIGHT)
        self.assertEqual(front.pose_reason, "chip_confirmed")

    def test_edge_zone_candidate_is_neither_confirmed_front_nor_back(self):
        stage = np.full((540, 960, 3), 135, dtype=np.uint8)
        stage[202:338, 372:588] = 202
        cv2.rectangle(stage, (408, 233), (436, 254), (96, 177, 211), cv2.FILLED)
        for x in (416, 427):
            cv2.line(stage, (x, 235), (x, 252), (58, 85, 101), 1)
        for y in (240, 247):
            cv2.line(stage, (410, y), (434, y), (58, 85, 101), 1)
        config = load_config(PROFILE)
        config["card"]["normalized_width"] = 384  # the drawn contact is sized for this card resolution
        _, guarded = VisionPipeline(config).process_image(stage)
        config["chip"].pop("confirmation_region")
        _, before = VisionPipeline(config).process_image(stage)
        self.assertEqual(before.card_pose, CardPose.FRONT_LEFT)
        self.assertIsNotNone(guarded.chip_box)
        self.assertEqual(guarded.chip_presence, "UNCERTAIN")
        self.assertEqual(guarded.card_pose, CardPose.UNKNOWN)
        self.assertEqual(guarded.pose_reason, "chip_position_unconfirmed")

    def test_missing_card_clears_stable_pose_and_resets_evidence(self):
        config = load_config(PROFILE)
        config["stability"]["hold_frames"] = 0  # without gap bridging, one miss clears
        pipeline = VisionPipeline(config)
        image = small_card("CORRECT")
        frames = config["stability"]["frames"]
        for index in range(frames):
            self.assertEqual(pipeline.process(image, index, index)[1].stable_card_pose, CardPose.UNKNOWN)
        self.assertEqual(pipeline.process(image, frames, frames)[1].stable_card_pose, CardPose.FRONT_RIGHT)
        no_card = small_card("NO_CARD")
        self.assertEqual(pipeline.process(no_card, frames + 1, frames + 1)[1].stable_card_pose, CardPose.UNKNOWN)
        for index in range(frames + 2, frames * 2 + 1):
            self.assertEqual(pipeline.process(image, index, index)[1].stable_card_pose, CardPose.UNKNOWN)

    def test_short_detection_gap_keeps_the_pose_but_a_long_one_clears_it(self):
        config = load_config(PROFILE)
        hold = config["stability"]["hold_frames"]
        self.assertGreater(hold, 0)
        pipeline = VisionPipeline(config)
        image, no_card = small_card("CORRECT"), small_card("NO_CARD")
        frames = config["stability"]["frames"]
        index = 0
        for index in range(frames + 1):
            observation = pipeline.process(image, index, index)[1]
        self.assertEqual(observation.stable_card_pose, CardPose.FRONT_RIGHT)
        for index in range(index + 1, index + 1 + hold):  # dropped detections: the card did not vanish
            observation = pipeline.process(no_card, index, index)[1]
            self.assertEqual((observation.stable_card_pose, observation.pose_held), (CardPose.FRONT_RIGHT, True))
        observation = pipeline.process(no_card, index + 1, index + 1)[1]  # longer than a dropped detection
        self.assertEqual((observation.stable_card_pose, observation.pose_held), (CardPose.UNKNOWN, False))
        observation = pipeline.process(image, index + 2, index + 2)[1]
        self.assertEqual(observation.stable_card_pose, CardPose.UNKNOWN)  # needs fresh evidence again

    def test_headless_review_video_emits_no_control_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source = path / "front.avi"
            image = small_card("CORRECT")
            writer = cv2.VideoWriter(str(source), cv2.VideoWriter_fourcc(*"MJPG"), 15, (720, 960))
            try:
                self.assertTrue(writer.isOpened())
                for _ in range(6):
                    writer.write(image)
            finally:
                writer.release()
            result = subprocess.run(
                [sys.executable, str(ROOT / "main.py"), "--config", str(PROFILE),
                 "--source", str(source), "--headless", "--output", str(path / "runs")],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("state=VISION_REVIEW", result.stdout)
            changes = [json.loads(line)["stable_card_pose"] for line in result.stdout.splitlines() if line.startswith("{")]
            self.assertEqual(changes, ["UNKNOWN", "FRONT_RIGHT"])
            log, = (path / "runs" / "logs").glob("*.jsonl")
            events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertFalse(any(event["kind"] == "command" for event in events))
            self.assertTrue(any(event.get("chip_image_side") == "RIGHT" for event in events))
            self.assertEqual([event for event in events if event["kind"] == "observation"][-1]["stable_card_pose"], "FRONT_RIGHT")
