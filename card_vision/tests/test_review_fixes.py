"""Fixes from the code review: simulation/real server mix-up and the rig_link video channel."""
import argparse
import io
import os
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import motorctl
import rig_link
from cardvision.auto import ServerMotors
from cardvision.config import load_config
from cardvision.motors import CommandServer, FakeArduino, MotorBus, MotorClient, connect_verified, load_motor_config
from cardvision.vision.pipeline import POSE_CHANGED_REASONS
from rig_link import Channel

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pi_connect"))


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


class RealLinkArduino(FakeArduino):
    """A fake board that reports itself like a real serial link (to stand in for real hardware)."""

    def describe(self) -> str:
        return "serial /dev/ttyACM0"


class ServerKindRaceTests(unittest.TestCase):
    """A simulation must never end up talking to a server that drives the real board, also when
    that server comes up at the same moment as the simulation's own."""

    def setUp(self):
        self.server = CommandServer(MotorBus(RealLinkArduino(3), load_motor_config()), "127.0.0.1", 0)
        self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.address = f"127.0.0.1:{self.server.port}"

    def serve(self):
        while self.running:
            self.server.poll(0.005)

    def tearDown(self):
        self.running = False
        self.thread.join(2)
        self.server.close()

    def test_real_server_that_wins_the_startup_race_is_refused(self):
        # The port is free when ensure_server looks, so it starts its own simulated server; the
        # real one takes the port first and answers the startup poll.
        real_client = motorctl.MotorClient
        calls = {"n": 0}

        def client(address, timeout=3.0, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionRefusedError("nothing listening yet")
            return real_client(self.address, timeout, **kwargs)

        started = Mock()
        started.poll.return_value = None
        args = argparse.Namespace(fake=True, serial="auto", config=motorctl.DEFAULT_CONFIG)
        with patch.object(motorctl, "MotorClient", client), \
                patch.object(motorctl.subprocess, "Popen", return_value=started):
            with self.assertRaisesRegex(OSError, "real hardware"):
                motorctl.ensure_server(args, self.address)

    def test_connections_check_the_server_they_actually_reached(self):
        with self.assertRaisesRegex(OSError, "real hardware"):
            connect_verified(self.address, True)
        with self.assertRaisesRegex(OSError, "real hardware"):
            MotorClient(self.address, expect_fake=True)
        sock, early, partial = connect_verified(self.address, False)  # the right kind is fine
        sock.close()
        MotorClient(self.address, expect_fake=False).close()

    def test_fake_cli_checks_existing_server_without_ensure_server(self):
        for command in (["--shell"], ["turn", "table", "90", "+"]):
            with (self.subTest(command=command), patch("sys.stdin", io.StringIO()),
                  patch("sys.stderr", new_callable=io.StringIO) as errors):
                self.assertEqual(motorctl.main(["--fake", "--server", self.address, *command]), 1)
                self.assertIn("real hardware", errors.getvalue())

    def test_auto_reconnect_refuses_the_other_kind(self):
        motors = ServerMotors(self.address, retry_seconds=0.05, vision_motors=["table"], expect_fake=True)
        events, deadline = [], time.monotonic() + 3
        while time.monotonic() < deadline and not events:
            events = motors.events(time.monotonic())
            time.sleep(0.01)
        self.assertEqual(events[0]["event"], "lost")
        self.assertIn("real hardware", events[0]["reason"])
        self.assertIsNone(motors.client)  # nothing can be sent through it

    def test_rig_link_bridge_refuses_a_real_server_in_simulation(self):
        reports = []
        bridge = rig_link.MotorBridge("auto", fake=True)
        bridge.address = self.address
        with patch.object(rig_link, "report", lambda prefix, message: reports.append((prefix, message))):
            self.assertFalse(bridge.start())
        self.assertIsNone(bridge.sock)
        self.assertTrue(any(prefix == "@S" and "real hardware" in str(message) for prefix, message in reports))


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


class VideoHandshakeTests(unittest.TestCase):
    def test_accepted_socket_gets_an_ack_before_any_frame(self):
        offers = []

        def capture(prefix, message):
            if isinstance(message, dict) and message.get("video_offer"):
                offers.append(message["video_offer"])

        channel, says_stdout = Channel(), threading.Event()
        with patch.object(rig_link, "report", capture), patch.dict(os.environ, {"SSH_CLIENT": ""}):
            thread = threading.Thread(target=rig_link.open_video_channel, args=(channel, says_stdout, 5.0))
            thread.start()
            while not offers:
                pass
            sock = socket.create_connection(("127.0.0.1", offers[0]["port"]), timeout=2)
            sock.sendall(offers[0]["token"].encode() + b"\n")
            self.assertEqual(sock.recv(1), rig_link.VIDEO_ACK)
            thread.join(2)
        self.assertEqual(channel.mode, "tcp")
        channel.send(b"O", b"{}")
        self.assertEqual(sock.recv(5), b"O" + struct.pack(">I", 2))
        sock.close()

    def test_wrong_token_gets_no_ack(self):
        offers = []
        channel, says_stdout = Channel(), threading.Event()
        with patch.object(rig_link, "report",
                          lambda prefix, m: offers.append(m["video_offer"]) if isinstance(m, dict) and
                          m.get("video_offer") else None), patch.dict(os.environ, {"SSH_CLIENT": ""}):
            thread = threading.Thread(target=rig_link.open_video_channel, args=(channel, says_stdout, 5.0))
            thread.start()
            while not offers:
                pass
            sock = socket.create_connection(("127.0.0.1", offers[0]["port"]), timeout=2)
            sock.sendall(b"nope\n")
            self.assertEqual(sock.recv(1), b"")  # closed without the ack: the console falls back
            sock.close()
            says_stdout.set()
            thread.join(2)


class ConsoleParserTests(unittest.TestCase):
    def make_session(self):
        import queue
        from rig_console import Session
        session = Session.__new__(Session)
        session.closed, session.decoder, session.events = False, None, queue.Queue()
        session.video_bytes, session.overlay = 0, None
        return session

    def test_corrupt_length_ends_the_stream_instead_of_reading_gigabytes(self):
        session = self.make_session()
        session._read_video(io.BytesIO(b"V" + struct.pack(">I", 2**31) + b"xx"))
        items = [session.events.get_nowait() for _ in range(session.events.qsize())]
        self.assertTrue(any(kind == "log" and "corrupt" in text for kind, text in items if kind == "log"))
        self.assertIn(("status", {"video_path": "끊김"}), items)

    def test_bad_overlay_json_keeps_reading(self):
        session = self.make_session()
        good = b'{"seq": 2}'
        stream = io.BytesIO(b"O" + struct.pack(">I", 3) + b"{x}" + b"O" + struct.pack(">I", len(good)) + good)
        session._read_video(stream)
        self.assertEqual(session.overlay[0], {"seq": 2})


class InputValidationTests(unittest.TestCase):
    def test_ipv6_scope_cannot_carry_shell_text(self):
        from connection import Target
        fields = {"host": "fe80::1%&calc&", "user": "pi", "port": "22", "source": ""}
        with self.assertRaises(ValueError):
            Target.from_fields(fields)
        Target.from_fields({**fields, "host": "fe80::1%eth0"})

    def test_singular_stage_homography_is_refused(self):
        import tempfile
        import yaml
        source = Path(__file__).resolve().parents[1] / "config_turntable.yaml"
        data = yaml.safe_load(source.read_text(encoding="utf-8"))
        data["input"]["stage_homography"] = [[1, 2, 3], [2, 4, 6], [0, 0, 1]]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.yaml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "singular"):
                load_config(path)

    def test_motion_is_not_bridged_by_the_pose_hold(self):
        self.assertIn("motion_or_first_frame", POSE_CHANGED_REASONS)


if __name__ == "__main__":
    unittest.main()
