"""A slow viewer link must not slow the vision / motor loop on the Pi."""
import threading
import time
import unittest

import cv2
import numpy as np

from cardvision.models import Observation
from cardvision.vision.geometry import order_quad
from live_preview import PreviewWriter, draw_axis_guides


class SlowPipe:
    def __init__(self, seconds_per_write):
        self.delay, self.frames, self.broken = seconds_per_write, [], False

    def write(self, data):
        if self.broken:
            raise BrokenPipeError("viewer closed")
        time.sleep(self.delay)
        self.frames.append(data)


class Encoder:
    def __init__(self, pipe):
        self.stdin = pipe


class PreviewWriterTests(unittest.TestCase):
    def test_live_put_never_waits_for_the_network_and_keeps_the_newest(self):
        pipe = SlowPipe(0.05)
        writer = PreviewWriter(Encoder(pipe), drop_late=True)
        started = time.perf_counter()
        for index in range(40):
            writer.put(lambda index=index: bytes([index]))
        self.assertLess(time.perf_counter() - started, 0.05)  # 40 blocking writes would take 2 s
        writer.close()
        self.assertGreater(writer.dropped, 0)
        self.assertEqual(pipe.frames[-1], bytes([39]))

    def test_file_sources_keep_every_frame(self):
        pipe = SlowPipe(0.0)
        writer = PreviewWriter(Encoder(pipe), drop_late=False)
        for index in range(5):
            writer.put(lambda index=index: bytes([index]))
        writer.close()
        self.assertEqual(pipe.frames, [bytes([i]) for i in range(5)])

    def test_a_closed_viewer_ends_the_preview(self):
        pipe = SlowPipe(0.0)
        pipe.broken = True
        writer = PreviewWriter(Encoder(pipe), drop_late=True)
        writer.put(lambda: b"x")
        deadline = time.monotonic() + 1
        while writer.error is None and time.monotonic() < deadline:
            time.sleep(0.01)
        with self.assertRaises(BrokenPipeError):
            writer.put(lambda: b"y")
        self.assertFalse(any(t.name == "preview-encoder" and t.is_alive() for t in threading.enumerate()))


class AxisGuideTests(unittest.TestCase):
    def test_crosshair_stays_centered_without_a_card(self):
        image = np.zeros((360, 640, 3), dtype=np.uint8)
        self.assertEqual(draw_axis_guides(image, Observation(0, 0), None), "Waiting for card outline")
        self.assertGreater(image[180, 250].min(), 150)
        self.assertGreater(image[220, 320].min(), 150)
        self.assertFalse(image[220, 250].any())

    def test_angles_wrap_to_shortest_turn_and_card_axis_follows_the_outline(self):
        image = np.zeros((360, 640, 3), dtype=np.uint8)
        corners = order_quad(cv2.boxPoints(((380.0, 220.0), (140.0, 86.0), -10.0)))
        found = Observation(0, 0, card_quad=corners, card_axis_angle_deg=170.0)
        detail = draw_axis_guides(image, found, 4.0)
        self.assertIn("To H +10.0 deg", detail)
        self.assertIn("To gripper +14.0 deg", detail)
        self.assertEqual(tuple(image[220, 380]), (255, 228, 60))


if __name__ == "__main__":
    unittest.main()
