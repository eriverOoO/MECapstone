"""Fixes from the code review: simulation/real server mix-up and the rig_link video channel."""
import threading
import unittest

import motorctl
from rig_link import Channel


class ServerKindTests(unittest.TestCase):
    def test_simulation_refuses_a_real_server(self):
        with self.assertRaises(OSError):
            motorctl.check_server_kind("serial /dev/ttyACM0", True, "127.0.0.1:8765")

    def test_real_run_refuses_a_simulated_server(self):
        with self.assertRaises(OSError):
            motorctl.check_server_kind("simulation", False, "127.0.0.1:8765")

    def test_matching_kinds_pass(self):
        motorctl.check_server_kind("simulation", True, "x")
        motorctl.check_server_kind("serial COM5", False, "x")


class ChannelTests(unittest.TestCase):
    def test_overlay_is_skipped_while_video_holds_the_channel(self):
        written, release = [], threading.Event()

        def slow_out(data):
            if data[:1] == b"V":
                release.wait(2)  # the network is not taking data
            written.append(data[:1])

        channel = Channel()
        channel.attach(slow_out, "tcp")
        video = threading.Thread(target=channel.send, args=(b"V", b"x" * 10))
        video.start()
        while not channel.lock.locked():
            pass
        self.assertFalse(channel.send(b"O", b"{}", wait=False))  # returns at once instead of blocking
        release.set()
        video.join(2)
        self.assertTrue(channel.send(b"O", b"{}", wait=False))
        self.assertEqual(written, [b"V", b"O"])

    def test_write_error_marks_the_channel_broken(self):
        def dead(_):
            raise TimeoutError("timed out")

        channel = Channel()
        channel.attach(dead, "tcp")
        self.assertFalse(channel.send(b"V", b"x"))
        self.assertTrue(channel.broken.is_set())


if __name__ == "__main__":
    unittest.main()
