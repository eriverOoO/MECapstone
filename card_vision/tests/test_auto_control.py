"""Vision auto mode decisions; pure Python with a fake motor service."""
import json
import unittest

from cardvision.auto import AutoController, parse_auto_settings, wrap_axis_delta

CONFIG = {
    "table_motor": "table", "flip_motor": "flip", "arm_motor": "align", "target_pose": "FRONT_DOWN",
    "table_moves": {"FRONT_RIGHT": {"deg": 90, "dir": 1}, "FRONT_LEFT": {"deg": 90, "dir": -1},
                    "FRONT_UP": {"deg": 180, "dir": 1}},
    "flip": {"deg": 180, "dir": 1, "return_dir": -1}, "flip_mirror": "up_down", "pre_steps": [],
}
MS_PER_DEG = 28000 / 360


class FakeMotors:
    def __init__(self):
        self.turns, self.stops = [], []

    def turn(self, motor, direction, degrees, limit_factor, stop="time"):
        nominal = round(degrees * MS_PER_DEG)
        self.turns.append((motor, direction, degrees))
        return {"id": len(self.turns), "nominal_ms": nominal, "limit_ms": round(nominal * limit_factor)}

    def move(self, motor, position):
        self.turns.append((motor, "pos", position))
        return {"id": len(self.turns), "nominal_ms": 3000}

    def stop(self, turn_id):
        self.stops.append(turn_id)


class Harness:
    def __init__(self, **overrides):
        self.motors = FakeMotors()
        self.events, self.resets = [], 0
        self.c = AutoController({**CONFIG, **overrides}, self.motors, self.reset, self.events.append)
        self.c.set_enabled(True, 0.0)
        self.t = 0.0

    def reset(self):
        self.resets += 1

    def frame(self, pose="UNKNOWN", angle=0.0, card=True, dt=0.1):
        self.t += dt
        self.c.observe(pose, card, angle if card else None, self.t)

    def finish(self, outcome="TIMEOUT"):
        """DONE for the current move and any chained ones (hold -> flip), then let it settle."""
        while self.c.state == "MOVING":
            move_id = self.c.move["id"]
            self.c.handle_event({"event": "ack", "id": move_id}, self.t)
            self.c.handle_event({"event": "done", "id": move_id, "outcome": outcome, "run_ms": 1}, self.t)
            self.frame(dt=1.0)  # past settle_seconds -> next chained step or WAIT_POSE
        self.assertState("WAIT_POSE")

    def assertState(self, state):
        assert self.c.state == state, (self.c.state, self.c.reason)


class SettingsTests(unittest.TestCase):
    def test_validation(self):
        parse_auto_settings(CONFIG)
        for bad in ({"target_pose": "BACK_VERTICAL"}, {"flip_mirror": "diagonal"},
                    {"table_moves": {"FRONT_RIGHT": {"deg": 90, "dir": 1}}},
                    {"flip": {"deg": 180, "dir": 0}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_auto_settings({**CONFIG, **bad})

    def test_axis_delta_wraps_modulo_180(self):
        self.assertAlmostEqual(wrap_axis_delta(5 - 175), 10)
        self.assertAlmostEqual(wrap_axis_delta(175 - 5), -10)


class FlowTests(unittest.TestCase):
    def test_axis_alignment_does_not_depend_on_chip_or_pregrip(self):
        h = Harness(gripper_axis_deg=90, table_positive_image_sign=1, card_present_frames=3,
                    pre_steps=[{"motor": "align", "pos": "hold"}])
        for angle in (179, 0):
            h.frame("BACK_HORIZONTAL", angle)
        self.assertFalse(h.motors.turns)
        h.frame("UNKNOWN", 0)
        motor, direction, degrees = h.motors.turns[-1]
        self.assertEqual((motor, direction), ("table", -1))
        self.assertAlmostEqual(degrees, 89.667, places=2)
        h.c.handle_event({"event": "ack", "id": 1}, h.t)
        for angle in (165, 145, 125, 107, 94):
            h.frame(angle=angle)
        self.assertEqual(h.motors.stops, [1])
        h.finish("STOPPED")
        for angle in (85, 85, 85):
            h.frame(angle=angle)
        self.assertEqual(h.motors.turns[-1], ("table", 1, 5.0))
        h.finish()  # no stop was sent for this one: it ends at its time limit
        for angle in (89, 90, 91):
            h.frame(angle=angle)
        h.assertState("ALIGNED")
        h.frame(angle=82)
        h.assertState("WAIT_POSE")
        self.assertEqual(len(h.motors.turns), 2)

    def test_axis_alignment_stops_when_card_is_lost(self):
        h = Harness(gripper_axis_deg=90, table_positive_image_sign=1, card_present_frames=2)
        h.frame(angle=55)
        h.frame(angle=55)
        h.c.handle_event({"event": "ack", "id": 1}, h.t)
        h.frame(card=False, dt=.7)
        self.assertEqual(h.motors.stops, [1])
        self.assertEqual(h.c.move["stop_reason"], "tracking_lost")
        h.finish("STOPPED")
        h.frame(card=False)
        self.assertEqual(len(h.motors.turns), 1)

    def test_axis_alignment_stops_on_wrong_motor_sign(self):
        h = Harness(gripper_axis_deg=90, table_positive_image_sign=1, card_present_frames=2)
        h.frame(angle=55)
        h.frame(angle=55)
        h.c.handle_event({"event": "ack", "id": 1}, h.t)
        h.frame(angle=47)
        self.assertEqual(h.motors.stops, [1])
        h.c.handle_event({"event": "done", "id": 1, "outcome": "STOPPED", "run_ms": 100}, h.t)
        self.assertEqual((h.c.state, h.c.reason), ("ERROR", "check_table_direction_calibration"))

    def test_held_angle_never_counts_as_a_stable_alignment(self):
        h = Harness(gripper_axis_deg=90, table_positive_image_sign=1, card_present_frames=3)
        h.frame(angle=90)                 # one real sample at the target...
        for _ in range(6):
            h.frame(card=False)           # ...then the card is not seen (held, not re-measured)
        h.assertState("WAIT_POSE")
        self.assertEqual(h.c.reason, "waiting_for_card_outline")
        for angle in (90, 90, 90):
            h.frame(angle=angle)          # fresh detections do align
        h.assertState("ALIGNED")

    def test_camera_turns_are_marked_vision_and_can_be_aborted(self):
        h = Harness(gripper_axis_deg=90, table_positive_image_sign=1, card_present_frames=2)
        calls = []
        real_turn = h.motors.turn
        h.motors.turn = lambda *args, **kwargs: calls.append(kwargs.get("stop")) or real_turn(*args, **kwargs)
        h.frame(angle=55)
        h.frame(angle=55)
        self.assertEqual(calls, ["vision"])
        h.c.abort_camera_move("vision_paused", h.t)
        self.assertEqual(h.motors.stops, [1])
        self.assertEqual((h.c.state, h.c.reason), ("ERROR", "vision_paused"))

    def test_no_done_deadline_without_frames(self):
        h = Harness(gripper_axis_deg=90, table_positive_image_sign=1, card_present_frames=2)
        h.frame(angle=55)
        h.frame(angle=55)
        h.c.check_deadline(h.t + 1.0)
        h.assertState("MOVING")
        h.c.check_deadline(h.t + 1000.0)
        self.assertEqual((h.c.state, h.c.reason), ("ERROR", "no_done"))

    def test_disabled_does_nothing(self):
        h = Harness()
        h.c.set_enabled(False, 0.0)
        h.frame("FRONT_RIGHT")
        self.assertEqual(h.motors.turns, [])

    def test_front_target_is_aligned_without_moves(self):
        h = Harness()
        h.frame("FRONT_DOWN")
        h.assertState("ALIGNED")
        self.assertEqual(h.motors.turns, [])

    def test_front_turn_stops_by_vision_then_verifies(self):
        h = Harness()
        h.frame("FRONT_RIGHT", 0.0)
        self.assertEqual(h.motors.turns, [("table", 1, 90.0)])
        h.c.handle_event({"event": "ack", "id": 1}, h.t)
        angle = 0.0
        while not h.motors.stops:
            angle += 5.0
            h.frame("UNKNOWN", angle % 180)
            self.assertLess(angle, 100)
        self.assertAlmostEqual(angle, 86, delta=5)
        h.c.handle_event({"event": "done", "id": 1, "outcome": "STOPPED", "run_ms": 1}, h.t)
        h.frame("FRONT_DOWN", 90.0)  # read before settle ends: ignored
        h.assertState("SETTLING")
        h.frame(dt=1.0)
        h.frame("FRONT_DOWN", 90.0)
        h.assertState("ALIGNED")
        self.assertGreaterEqual(h.resets, 2)

    def test_table_turn_removes_the_landing_skew(self):
        for pose, angle, expected in (("FRONT_RIGHT", 6.0, ("table", 1, 84.0)),
                                      ("FRONT_LEFT", 6.0, ("table", -1, 96.0)),
                                      ("FRONT_UP", 84.0, ("table", 1, 186.0))):
            with self.subTest(pose=pose):
                h = Harness()
                h.frame(pose, angle)
                self.assertEqual(h.motors.turns[0][:2], expected[:2])
                self.assertAlmostEqual(h.motors.turns[0][2], expected[2])

    def test_back_card_chip_already_down_needs_no_table_turn(self):
        h = Harness()
        h.frame("BACK_HORIZONTAL")
        self.assertEqual(h.motors.turns, [("align", "pos", "hold")])  # hold the card first
        h.finish()
        self.assertEqual(h.motors.turns[-1], ("flip", 1, 180.0))
        self.assertEqual(h.resets, 2)  # only before the decision, not between hold and flip
        h.frame("FRONT_UP")  # seen while flipped; up_down mirror -> chip will be DOWN
        self.assertEqual(h.c.remembered, "FRONT_DOWN")
        self.assertEqual(h.motors.turns[-1], ("flip", -1, 180.0))
        h.finish()
        self.assertEqual(h.motors.turns[-1], ("align", "pos", "home"))  # released after flipping back
        h.frame("BACK_VERTICAL")
        h.assertState("ALIGNED")
        self.assertEqual(len(h.motors.turns), 4)

    def test_back_card_turns_table_for_remembered_chip(self):
        h = Harness()
        h.frame("BACK_VERTICAL")
        h.finish()
        h.frame("FRONT_RIGHT")  # left/right is not mirrored by an up_down flip
        self.assertEqual(h.c.remembered, "FRONT_RIGHT")
        h.finish()
        h.frame("BACK_HORIZONTAL")
        self.assertEqual(h.motors.turns[-1], ("table", 1, 90.0))
        self.assertEqual(h.c.phase, "back_rotate")
        h.finish()
        h.frame("BACK_VERTICAL")
        h.assertState("ALIGNED")

    def test_left_right_mirror(self):
        h = Harness(flip_mirror="left_right")
        h.frame("BACK_VERTICAL")
        h.finish()
        h.frame("FRONT_RIGHT")
        self.assertEqual(h.c.remembered, "FRONT_LEFT")

    def test_interrupted_move_stops_the_sequence(self):
        # A flip cut short (host lost, kill switch, someone's STOP) leaves the plate half way:
        # the flow must not carry on as if it had finished.
        for outcome in ("HOST_LOST", "ESTOP", "STOPPED"):
            with self.subTest(outcome=outcome):
                h = Harness()
                h.frame("BACK_VERTICAL")
                self.assertEqual(h.c.state, "MOVING")
                move_id = h.c.move["id"]
                h.c.handle_event({"event": "ack", "id": move_id}, h.t)
                h.c.handle_event({"event": "done", "id": move_id, "outcome": outcome, "run_ms": 1}, h.t)
                self.assertEqual((h.c.state, h.c.reason), ("ERROR", f"move_interrupted_{outcome.lower()}"))
                turns = len(h.motors.turns)
                h.frame("FRONT_UP", dt=2.0)
                self.assertEqual(len(h.motors.turns), turns)  # nothing else is sent

    def test_flip_that_shows_no_chip_is_an_error(self):
        h = Harness()
        h.frame("BACK_VERTICAL")
        h.finish()
        h.frame("BACK_VERTICAL")
        self.assertEqual((h.c.state, h.c.reason), ("ERROR", "flip_showed_no_chip"))

    def test_pre_steps_run_once_when_a_card_is_present(self):
        h = Harness(pre_steps=[{"motor": "align", "pos": "hold"}, {"motor": "align", "pos": "home"},
                               {"motor": "table", "deg": 360, "dir": 1}])
        for _ in range(4):
            h.frame("UNKNOWN")
        self.assertEqual(h.motors.turns, [])
        h.frame("UNKNOWN")
        self.assertEqual(h.motors.turns, [("align", "pos", "hold")])
        h.finish()
        self.assertEqual(h.motors.turns, [("align", "pos", "hold"), ("align", "pos", "home"), ("table", 1, 360.0)])
        h.frame("FRONT_DOWN")
        h.assertState("ALIGNED")

    def test_failed_event_and_pose_timeout(self):
        h = Harness()
        h.frame("FRONT_UP")
        h.c.handle_event({"event": "failed", "id": 1, "reason": "no_ack"}, h.t)
        self.assertEqual((h.c.state, h.c.reason), ("ERROR", "motor_no_ack"))
        for _ in range(10):
            h.frame(card=False)
        h.assertState("WAIT_POSE")  # card removed -> ready for the next one
        h.frame("FRONT_UP")
        h.finish()
        h.frame("UNKNOWN", dt=11.0)
        self.assertEqual(h.c.reason, "no_stable_pose")

    def test_auto_off_during_move_stops_it(self):
        h = Harness()
        h.frame("FRONT_LEFT")
        h.c.set_enabled(False, h.t)
        self.assertEqual(h.motors.stops, [1])
        self.assertIsNone(h.c.move)

    def test_lost_tracking_falls_back_to_nominal_time(self):
        h = Harness()
        h.frame("FRONT_RIGHT", 0.0)
        h.c.handle_event({"event": "ack", "id": 1}, h.t)
        h.frame(card=False, dt=3.0)
        self.assertEqual(h.c.move["tracker"].mode, "open_loop")
        h.frame(card=False, dt=4.5)  # arm 0.35 + nominal 7.0 s passed
        self.assertEqual(h.motors.stops, [1])

    def test_tracking_resumes_after_gap_using_measured_speed(self):
        h = Harness()
        h.frame("FRONT_RIGHT", 0.0)
        h.c.handle_event({"event": "ack", "id": 1}, h.t)
        start = h.t + 0.35
        for k in range(1, 11):  # 20 deg/s
            h.t = start + 0.1 * k
            h.c.observe("UNKNOWN", True, 2.0 * k, h.t)
        h.t += 3.0
        h.c.observe("UNKNOWN", True, 80.0, h.t)  # 60 deg after a gap: more than one plausible step
        self.assertAlmostEqual(h.c.move["tracker"].rotated, 80.0)


class ClosedLoopSimulation(unittest.TestCase):
    """Table speed varies (battery, load); the vision stop should still end near 90 deg."""

    def simulate(self, speed, fps=10.0, latency=0.15, ramp=0.25):
        h = Harness()
        h.c.observe("FRONT_RIGHT", True, 0.0, 0.0)
        ack, arm = 0.02, 0.35
        h.c.handle_event({"event": "ack", "id": 1}, ack)
        t = 0.0
        while not h.motors.stops and t < 20:
            t += 1 / fps
            angle = max(0.0, t - latency - ack - arm) * speed
            h.c.observe("UNKNOWN", True, angle % 180, t)
        self.assertTrue(h.motors.stops)
        return (t - ack - arm) * speed + speed * ramp / 2

    def test_final_angle_close_to_90(self):
        for speed in (10.0, 12.9, 16.0):
            with self.subTest(speed=speed):
                self.assertAlmostEqual(self.simulate(speed), 90.0, delta=6.0)


if __name__ == "__main__":
    unittest.main()


class ServerMotorsReconnectTests(unittest.TestCase):
    """The auto link keeps working when motor_server.py is restarted."""

    def start_server(self, port=0):
        import threading
        from cardvision.motors import CommandServer, FakeArduino, MotorBus, load_motor_config
        arduino = FakeArduino(3)
        arduino.arm_known = True  # as if the arm had been sent home (the table needs it up)
        bus = MotorBus(arduino, load_motor_config())
        bus.arm_angle["align"] = 180
        server = CommandServer(bus, "127.0.0.1", port)
        thread = threading.Thread(target=lambda: [server.poll(0.005) for _ in iter(
            lambda: server.shutdown_requested, True)], daemon=True)
        thread.start()
        return server, thread

    def wait_events(self, motors, kinds, seconds=3.0):
        import time
        deadline, seen = time.monotonic() + seconds, []
        while time.monotonic() < deadline:
            seen += [e.get("event") for e in motors.events(time.monotonic())]
            if all(kind in seen for kind in kinds):
                return seen
            time.sleep(0.02)
        self.fail(f"wanted {kinds}, saw {seen}")

    def test_lost_then_reconnected(self):
        from cardvision.auto import ServerMotors
        server, thread = self.start_server()
        port = server.port
        motors = ServerMotors(f"127.0.0.1:{port}", retry_seconds=0.1, vision_motors=["table"])
        self.wait_events(motors, ["connected", "auto"])
        server.handle(json.dumps({"cmd": "auto", "on": True}))
        self.assertEqual(motors.turn("table", 1, 10.0, 1.0)["motor"], "table")
        server.shutdown_requested = True
        thread.join(2)
        server.close()
        self.wait_events(motors, ["lost"])
        with self.assertRaises(RuntimeError):
            motors.turn("table", 1, 10.0, 1.0)
        server2, thread2 = self.start_server(port)
        self.addCleanup(server2.close)
        self.addCleanup(setattr, server2, "shutdown_requested", True)
        self.wait_events(motors, ["connected"])
        motors.close()
