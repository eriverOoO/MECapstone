"""Camera-stopped manual turns (panel "카메라로 정지", motorctl vturn). Standard library only."""
import json
import threading
import time
import unittest

from cardvision.auto import ManualVisionTurns, ServerMotors, parse_auto_settings
from cardvision.motors import (CommandServer, FakeArduino, MotorBus, MotorClient, load_motor_config,
                               parse_text_command)
from tests.test_auto_control import CONFIG

SETTINGS = parse_auto_settings(CONFIG)


class RecordingMotors:
    def __init__(self):
        self.stops, self.reports = [], []

    def stop(self, turn_id):
        self.stops.append(turn_id)

    def report(self, result):
        self.reports.append(result)


def turn_event(turn_id=7, deg=180.0, stop="vision", source="manual", nominal_ms=14000):
    return {"event": "turn", "id": turn_id, "motor": "table", "dir": 1, "deg": deg, "nominal_ms": nominal_ms,
            "limit_ms": round(nominal_ms * 1.4), "stop": stop, "source": source}


class ManualVisionTurnsTests(unittest.TestCase):
    def run_turn(self, deg, speed=13.0, fps=10.0, latency=0.15, ramp=0.25, command_delay=0.05,
                 start=30.0, chip=None):
        """The camera sees each frame `latency` late and the card axis only modulo 180.

        chip: the chip's direction at the start (image angle, 0 = right, 180 = left) for a
        front card; the frame pose is then FRONT_LEFT/RIGHT near horizontal. None = back card.
        """
        motors = RecordingMotors()
        manual = ManualVisionTurns(SETTINGS, motors)
        moving_from, stopped_at = 0.02 + 0.35, None  # ACK, then the arm time

        def true_rotation(when):
            if stopped_at is None or when < stopped_at:
                return max(0.0, when - moving_from) * speed
            coast = min(when - stopped_at, ramp)
            return (stopped_at - moving_from) * speed + speed * coast * (1 - coast / (2 * ramp))

        def pose(rotation):
            if chip is None:
                return "BACK_HORIZONTAL"
            direction = (chip + rotation) % 360
            if min(direction, 360 - direction) < 25:
                return "FRONT_RIGHT"
            return "FRONT_LEFT" if abs(direction - 180) < 25 else "UNKNOWN"

        manual.observe(True, start, 0.0, pose(0.0))
        manual.handle_event(turn_event(deg=deg, nominal_ms=deg / 360 * 28000), 0.0)
        manual.handle_event({"event": "ack", "id": 7}, 0.02)
        t, done_sent = 0.0, False
        while t < 60 and not motors.reports:
            t += 1 / fps
            seen = true_rotation(t - latency)
            manual.observe(True, (start + seen) % 180.0, t, pose(seen))
            if motors.stops and stopped_at is None:
                stopped_at = t + command_delay
            if stopped_at is not None and not done_sent and t >= stopped_at + ramp + 0.35:
                manual.handle_event({"event": "done", "id": 7, "outcome": "STOPPED"}, t)
                done_sent = True
        return motors, true_rotation(1e9)

    def test_back_card_stops_when_horizontal_and_reports_measurement(self):
        motors, actual = self.run_turn(360.0, start=30.0)
        self.assertEqual(motors.stops, [7])
        self.assertAlmostEqual(actual, 150.0, delta=6.0)  # 30 deg -> horizontal (180)
        report = motors.reports[0]
        self.assertEqual(report["stop_reason"], "target_reached")
        self.assertAlmostEqual(report["rotated_deg"], actual, delta=3.0)  # camera agrees with reality

    def test_front_card_passes_the_wrong_side_and_stops_with_chip_on_target(self):
        # chip starts at 210 deg: horizontal first with the chip right (wrong), then left (target)
        motors, actual = self.run_turn(360.0, start=30.0, chip=210.0)
        self.assertEqual(motors.reports[0]["stop_reason"], "target_reached")
        self.assertAlmostEqual(actual, 330.0, delta=6.0)
        motors, actual = self.run_turn(360.0, start=30.0, chip=30.0)  # chip right after 150: left
        self.assertAlmostEqual(actual, 150.0, delta=6.0)

    def test_card_already_horizontal_leaves_first(self):
        motors, actual = self.run_turn(360.0, start=2.0)
        self.assertEqual(motors.reports[0]["stop_reason"], "target_reached")
        self.assertAlmostEqual(actual, 178.0, delta=6.0)

    def test_the_degrees_are_only_the_most_it_turns(self):
        motors, actual = self.run_turn(90.0, start=30.0)  # horizontal is 150 away
        self.assertEqual(motors.reports[0]["stop_reason"], "vision_target")
        self.assertAlmostEqual(actual, 90.0, delta=6.0)

    def test_ignores_timed_and_auto_turns(self):
        motors = RecordingMotors()
        manual = ManualVisionTurns(SETTINGS, motors)
        manual.handle_event(turn_event(stop="time"), 0.0)
        manual.handle_event(turn_event(turn_id=8, source="auto"), 0.0)
        self.assertEqual(manual.turns, {})

    def test_failed_turn_is_reported_and_dropped(self):
        motors = RecordingMotors()
        manual = ManualVisionTurns(SETTINGS, motors)
        manual.handle_event(turn_event(), 0.0)
        manual.handle_event({"event": "failed", "id": 7, "reason": "no_ack"}, 1.0)
        self.assertEqual(manual.turns, {})
        self.assertEqual(motors.reports[0]["stop_reason"], "failed_no_ack")

    def test_vision_paused_stops_and_reports_every_turn(self):
        motors = RecordingMotors()
        manual = ManualVisionTurns(SETTINGS, motors)
        manual.handle_event(turn_event(), 0.0)
        manual.handle_event({"event": "ack", "id": 7}, 0.02)
        manual.abort_all("vision_paused", 0.5)
        self.assertEqual(motors.stops, [7])
        self.assertEqual(manual.turns, {})
        self.assertEqual(motors.reports[0]["stop_reason"], "vision_paused")

    def test_card_never_seen_falls_back_to_calibrated_time(self):
        motors = RecordingMotors()
        manual = ManualVisionTurns(SETTINGS, motors)
        manual.handle_event(turn_event(nominal_ms=2000), 0.0)
        manual.handle_event({"event": "ack", "id": 7}, 0.0)
        manual.observe(False, None, 2.0)
        self.assertEqual(motors.stops, [])
        manual.observe(False, None, 2.4)  # arm 0.35 + 2.0 s
        self.assertEqual(motors.stops, [7])


class ServerCameraStopTests(unittest.TestCase):
    """Real TCP with a real-time fake Arduino whose table turns at 90 deg/s."""

    def setUp(self):
        cfg = load_motor_config()
        cfg["motors"]["table"]["ms_per_rev"] = {"forward": 4000, "reverse": 4000}
        self.arduino = FakeArduino(3, deg_per_s=90.0)
        self.server = CommandServer(MotorBus(self.arduino, cfg), "127.0.0.1", 0)
        self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.address = f"127.0.0.1:{self.server.port}"
        self.panel = MotorClient(self.address)
        self.seen = []
        home = self.panel.request({"cmd": "move", "motor": "align", "pos": "home"})["turn"]
        self.wait_for("done", id=home["id"])  # the table turns only once the arm is known to be up
        self.seen = []

    def serve(self):
        while self.running:
            self.server.poll(0.005)

    def tearDown(self):
        self.panel.close()
        self.running = False
        self.thread.join(2)
        self.server.close()

    def wait_for(self, kind, seconds=3.0, **match):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.seen.extend(self.panel.events(0.02))
            for event in self.seen:
                if event.get("event") == kind and all(event.get(k) == v for k, v in match.items()):
                    return event
        self.fail(f"no {kind} {match}; saw {[e.get('event') for e in self.seen]}")

    def camera(self):
        motors = ServerMotors(self.address, retry_seconds=0.1, vision_motors=["table"])
        deadline = time.monotonic() + 3
        while not any(e.get("event") == "connected" for e in motors.events(time.monotonic())):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return motors

    def test_refused_without_camera_and_for_ms_turns(self):
        reply = self.panel.request(parse_text_command("vturn table 180 +"))
        self.assertFalse(reply["ok"])
        self.assertIn("no camera tracking", reply["error"])
        camera = self.camera()
        self.addCleanup(camera.close)
        self.assertEqual(self.panel.request({"cmd": "status"})["vision"], ["table"])
        self.assertFalse(self.panel.request({"cmd": "turn", "motor": "table", "ms": 500, "dir": 1,
                                             "stop": "vision"})["ok"])
        self.assertFalse(self.panel.request(parse_text_command("vturn flip 180 +"))["ok"])

    def test_camera_stops_a_panel_turn_at_the_target(self):
        camera = self.camera()
        self.addCleanup(camera.close)
        manual = ManualVisionTurns(SETTINGS, camera)
        reply = self.panel.request(parse_text_command("vturn table 180 +"))
        self.assertTrue(reply["ok"], reply)
        turn = reply["turn"]
        self.assertEqual((turn["stop"], turn["nominal_ms"], turn["limit_ms"]), ("vision", 2000, 2800))
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and not manual.turns.get(turn["id"], {}).get("done_at") \
                and (manual.turns or not self.seen):
            now = time.monotonic()
            for event in camera.events(now):
                manual.handle_event(event, now)
            manual.observe(True, (20.0 + self.arduino.angle_now(0)) % 180.0, now)  # camera view
            camera.watching(now)  # like rig_link / live_preview after each processed frame
            self.seen.extend(self.panel.events(0))
            time.sleep(1 / 30)
        while manual.turns and time.monotonic() < deadline:  # settle, then the report
            now = time.monotonic()
            for event in camera.events(now):
                manual.handle_event(event, now)
            manual.observe(True, (20.0 + self.arduino.angle_now(0)) % 180.0, now)
            time.sleep(1 / 30)
        done = self.wait_for("done", id=turn["id"])
        self.assertEqual(done["outcome"], "STOPPED")  # the camera, not the time limit, ended it
        measured = self.wait_for("measured", id=turn["id"])
        self.assertEqual(measured["stop_reason"], "target_reached")
        self.assertAlmostEqual(self.arduino.angles[0], 160.0, delta=12.0)  # card at 20 deg -> horizontal
        self.assertAlmostEqual(measured["rotated_deg"], self.arduino.angles[0], delta=3.0)

    def test_camera_leaving_stops_its_turn_at_once(self):
        camera = self.camera()
        turn = self.panel.request(parse_text_command("vturn table 360 +"))["turn"]
        time.sleep(0.5)
        camera.close()
        self.assertEqual(self.wait_for("vision", motors=[])["reason"], "disconnected")
        done = self.wait_for("done", id=turn["id"])
        self.assertEqual(done["outcome"], "STOPPED")
        self.assertLess(done["run_ms"], 1500)

    def test_measured_is_relayed(self):
        self.panel.request({"cmd": "measured", "id": 3, "motor": "table", "target_deg": 180,
                            "rotated_deg": 178.2, "stop_reason": "vision_target", "ignored": 1})
        event = self.wait_for("measured", id=3)
        self.assertEqual(event["rotated_deg"], 178.2)
        self.assertNotIn("ignored", event)


class TextTests(unittest.TestCase):
    def test_vturn(self):
        self.assertEqual(parse_text_command("vturn table 180 -"),
                         {"cmd": "turn", "motor": "table", "deg": 180.0, "dir": -1, "stop": "vision"})
        self.assertNotIn("stop", parse_text_command("turn table 180 -"))


if __name__ == "__main__":
    unittest.main()
