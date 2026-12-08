"""A card lying on the stage cannot vanish between frames: short detection gaps keep the last result."""
import copy
import unittest

from cardvision.auto import AutoController
from cardvision.config import load_config
from cardvision.models import CardPose
from cardvision.vision.temporal import Stabilizer

U = CardPose.UNKNOWN
DOWN, UP = CardPose.FRONT_DOWN, CardPose.FRONT_UP


class StabilizerHoldTests(unittest.TestCase):
    def test_short_gap_keeps_the_stable_pose(self):
        s = Stabilizer(3, U, hold_frames=2)
        self.assertEqual([s.update(p) for p in (DOWN, DOWN, DOWN)][-1], DOWN)
        self.assertEqual([s.update(U), s.update(U)], [DOWN, DOWN])
        self.assertTrue(s.holding)
        self.assertEqual(s.update(DOWN), DOWN)  # back at once, no 3-frame wait
        self.assertFalse(s.holding)

    def test_long_gap_clears(self):
        s = Stabilizer(3, U, hold_frames=2)
        for p in (DOWN, DOWN, DOWN, U, U):
            s.update(p)
        self.assertEqual(s.update(U), U)  # third missed frame: really gone
        self.assertEqual(s.update(DOWN), U)  # and needs fresh evidence again

    def test_a_different_pose_still_needs_full_evidence(self):
        s = Stabilizer(3, U, hold_frames=2)
        for p in (DOWN, DOWN, DOWN):
            s.update(p)
        self.assertEqual([s.update(UP), s.update(UP), s.update(UP)], [U, U, UP])

    def test_without_hold_one_miss_resets_like_before(self):
        s = Stabilizer(3, U)
        for p in (DOWN, DOWN, DOWN):
            s.update(p)
        self.assertEqual(s.update(U), U)

    def test_reset_drops_the_held_pose(self):
        s = Stabilizer(2, U, hold_frames=5)
        s.update(DOWN), s.update(DOWN)
        s.reset()
        self.assertEqual(s.update(U), U)

    def test_a_changed_card_is_not_bridged(self):
        s = Stabilizer(3, U, hold_frames=5)
        for p in (DOWN, DOWN, DOWN):
            s.update(p)
        self.assertEqual(s.update(U, hold=False), U)  # e.g. card_off_axis: the card moved
        self.assertFalse(s.holding)

    def test_turntable_profile_bridges_gaps(self):
        cfg = load_config("config_turntable.yaml")
        self.assertGreater(cfg["stability"]["hold_frames"], 0)


class Motors:
    def __init__(self):
        self.calls = []

    def turn(self, *args, **kwargs):
        self.calls.append(("turn", args))
        return {"id": len(self.calls)}

    def move(self, *args, **kwargs):
        self.calls.append(("move", args))
        return {"id": len(self.calls)}

    def stop(self, *args):
        pass


class ControllerHoldTests(unittest.TestCase):
    def setUp(self):
        cfg = copy.deepcopy(load_config("config_turntable.yaml")["auto"])
        cfg.update(pre_steps=[], card_hold_frames=3)
        self.controller = AutoController(cfg, Motors(), lambda: None, lambda event: None)

    def test_missed_frames_keep_the_angle_and_presence(self):
        c = self.controller
        for i in range(4):
            c.observe("FRONT_DOWN", True, 0.5, now=i * 0.05)
        c.observe("FRONT_DOWN", False, None, now=0.25)
        c.observe("FRONT_DOWN", False, None, now=0.30)
        self.assertEqual((c.last_angle, c.present_frames), (0.5, 4))
        c.observe("FRONT_DOWN", False, None, now=0.35)
        c.observe("FRONT_DOWN", False, None, now=0.40)  # fourth miss: longer than a dropped detection
        self.assertEqual((c.last_angle, c.present_frames), (None, 0))


if __name__ == "__main__":
    unittest.main()
