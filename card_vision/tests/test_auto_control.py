"""Vision auto mode decisions; pure Python with a fake motor service."""
import json
import unittest

from cardvision.auto import AutoController, parse_auto_settings, wrap_axis_delta

CONFIG = {
    "table_motor": "table", "flip_motor": "flip", "arm_motor": "align", "target_pose": "FRONT_LEFT",
    "flip": {"deg": 180, "dir": 1}, "pre_steps": [],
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

    def frame(self, pose="UNKNOWN", angle=0.0, card=True, dt=0.1, quad=None):
        self.t += dt
        self.c.observe(pose, card, angle if card else None, self.t, frame_pose=pose, card_quad=quad)

    def finish(self, outcome=None):
        """DONE for the current move and any chained ones (hold -> flip), then let it settle.
        Default outcome as the firmware reports it: REACHED for arm moves and flips (end switch),
        TIMEOUT for table turns."""
        while self.c.state == "MOVING":
            self.finish_one(outcome)
            self.frame(dt=1.0)  # past settle_seconds -> next chained step or WAIT_POSE
        self.assertState("WAIT_POSE")

    def finish_one(self, outcome=None):
        """DONE for the current move only; the controller is then settling."""
        move_id = self.c.move["id"]
        done = outcome or ("REACHED" if self.c.move["kind"] in ("position", "switch") else "TIMEOUT")
        self.c.handle_event({"event": "ack", "id": move_id}, self.t)
        self.c.handle_event({"event": "done", "id": move_id, "outcome": done, "run_ms": 1}, self.t)

    def assertState(self, state):
        assert self.c.state == state, (self.c.state, self.c.reason)


class SettingsTests(unittest.TestCase):
    def test_validation(self):
        parse_auto_settings(CONFIG)
        for bad in ({"target_pose": "BACK_VERTICAL"}, {"target_pose": "FRONT_UP"},
                    {"table_align": {"tolerance_deg": 10, "stop_window_deg": 5}}, {"table_align": {"cw_dir": 0}},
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

    def test_front_at_the_exit_is_held_released_and_done(self):
        h = Harness()
        h.frame("FRONT_LEFT", 2.0)
        self.assertEqual(h.motors.turns, [("align", "pos", "hold")])
        h.finish()  # hold, then the chained release
        self.assertEqual(h.motors.turns, [("align", "pos", "hold"), ("align", "pos", "home")])
        h.frame("UNKNOWN", 2.0)  # whatever it shows now: done (a front card is not ejected)
        h.assertState("ALIGNED")

    def axis_turn_until(self, h, angles, pose="UNKNOWN"):
        """ACK the current table turn, feed angles until a STOP goes out; returns the angle it stopped at."""
        move_id = h.c.move["id"]
        h.c.handle_event({"event": "ack", "id": move_id}, h.t)
        for angle in angles:
            h.frame(pose, angle)
            if move_id in h.motors.stops:
                return angle
        return None

    def test_front_turns_until_the_chip_points_to_the_exit(self):
        # shown angle grows clockwise: 35 -> turn counter-clockwise (dir -cw_dir) the short way
        for start, direction in ((35, -1), (85, -1), (95, 1), (150, 1)):
            with self.subTest(start=start):
                h = Harness()
                h.frame("FRONT_UP", start)
                self.assertEqual(h.motors.turns, [("table", direction, 3600.0)])  # no lap limit
                self.assertEqual(h.c.move["kind"], "axis")
        h = Harness()
        h.frame("FRONT_UP", 60)
        self.assertEqual(self.axis_turn_until(h, (55, 40, 25, 12, 9, 7.5, 5.5)), 5.5)  # stop_window_deg 6
        h.finish("STOPPED")
        h.frame("FRONT_LEFT", 2.0)
        self.assertEqual(h.motors.turns[-1], ("align", "pos", "hold"))

    def test_chip_on_the_wrong_side_is_passed_until_it_comes_round(self):
        h = Harness()
        h.frame("FRONT_UP", 60)
        move_id = h.c.move["id"]
        h.c.handle_event({"event": "ack", "id": move_id}, h.t)
        h.frame("FRONT_RIGHT", 4)  # horizontal, but the chip points away from the exit: go on
        h.frame("FRONT_RIGHT", 178)
        self.assertEqual(h.motors.stops, [])
        for angle in (150, 120, 90, 60, 30):
            h.frame("UNKNOWN", angle)
        self.assertEqual(h.motors.stops, [])
        h.frame("FRONT_LEFT", 5)
        self.assertEqual(h.motors.stops, [move_id])

    def test_horizontal_front_card_with_chip_on_the_wrong_side_turns_half_round(self):
        h = Harness()
        h.frame("FRONT_RIGHT", 2)
        self.assertEqual(h.motors.turns, [("table", -1, 3600.0)])
        self.assertIsNone(self.axis_turn_until(h, (1, 178, 120, 60)))
        self.assertEqual(self.axis_turn_until(h, (10, 5), pose="FRONT_LEFT"), 5)

    def test_cw_dir_sets_which_motor_direction_is_clockwise(self):
        h = Harness(table_align={"cw_dir": -1})
        h.frame("FRONT_UP", 35)
        self.assertEqual(h.motors.turns, [("table", 1, 3600.0)])
        self.assertIn("to 0 deg", h.c.status_text)

    def test_tilted_card_without_a_pose_is_turned_horizontal_first(self):
        h = Harness(card_present_frames=3)
        for _ in range(3):
            h.frame("UNKNOWN", 40.0)
        self.assertEqual(h.motors.turns, [("table", -1, 3600.0)])
        self.axis_turn_until(h, (30, 20, 10, 5.5))
        h.finish("STOPPED")
        h.frame("BACK_HORIZONTAL", 1.0)
        self.assertEqual(h.motors.turns[-1], ("align", "pos", "hold"))  # now a back card: hold to flip

    def test_back_card_flips_remembers_the_chip_and_turns_it_to_the_exit(self):
        h = Harness()
        h.frame("BACK_VERTICAL", 80)
        self.assertEqual(h.motors.turns, [("table", -1, 3600.0)])  # only horizontal, the short way (80 -> 0)
        self.axis_turn_until(h, (60, 30, 10, 4), pose="BACK_HORIZONTAL")
        h.finish("STOPPED")
        h.frame("BACK_HORIZONTAL", 2, quad="before hold")
        self.assertIsNone(h.c.card_hint)  # not flipped yet
        h.frame("BACK_HORIZONTAL", 2, quad="moving")  # the arm is moving onto the card
        h.finish_one()  # the hold is done
        h.frame("BACK_HORIZONTAL", 2, quad="held")  # settling after the hold
        h.frame("BACK_HORIZONTAL", 2, dt=1.0)  # settled: the flip out starts
        h.finish()
        self.assertEqual(h.motors.turns[-2:], [("align", "pos", "hold"), ("flip", 1, 180.0)])
        self.assertEqual(h.c.card_hint, "held")  # where the card was once held, for the flipped vision
        h.frame("FRONT_RIGHT", 2, quad="flipped")  # flipped: chip seen on the right in some frames (through the plate)
        self.assertEqual(h.c.card_hint, "held")  # flipped frames do not move it
        h.frame("BACK_HORIZONTAL", 2)
        h.frame(card=False)
        self.assertIsNone(h.c.remembered)
        h.frame("FRONT_RIGHT", 2)
        h.frame("FRONT_LEFT", 2)
        h.frame("FRONT_RIGHT", 2)
        self.assertIsNone(h.c.remembered)  # 3 to 1: one side must lead by 3
        h.frame("FRONT_RIGHT", 2)
        self.assertEqual(h.c.remembered, "FRONT_RIGHT")  # up_down mirror keeps left/right
        self.assertIsNone(h.c.card_hint)  # flipping back
        h.finish()  # flip back, then release
        self.assertEqual(h.motors.turns[-2:], [("flip", -1, 180.0), ("align", "pos", "home")])
        h.frame("BACK_HORIZONTAL", 2)
        self.assertEqual(h.motors.turns[-1], ("table", 1, 3600.0))  # half turn: chip from right to the exit
        self.assertIsNone(self.axis_turn_until(h, (2, 1, 178), pose="BACK_HORIZONTAL"))
        self.assertEqual(self.axis_turn_until(h, (120, 60, 20, 5), pose="BACK_HORIZONTAL"), 5)
        h.finish("STOPPED")
        h.frame("BACK_HORIZONTAL", 1)
        self.assertEqual(h.motors.turns[-1], ("align", "pos", "hold"))  # at the exit: the eject starts
        h.finish()
        self.assertEqual(h.motors.turns[6:], [("align", "pos", "hold"), ("flip", 1, 180.0), ("align", "pos", "home"),
                   ("align", "pos", "hold"), ("flip", -1, 180.0), ("align", "pos", "home")])
        h.frame(card=False)
        h.assertState("ALIGNED")
        self.assertEqual(len(h.motors.turns), 12)  # turn, hold, flip, flip back, release, half turn + eject (6)

    def test_back_card_with_chip_already_at_the_exit_needs_no_turn(self):
        for mirror, seen in (("up_down", "FRONT_LEFT"), ("left_right", "FRONT_RIGHT")):
            with self.subTest(mirror=mirror):
                h = Harness(flip_mirror=mirror)
                h.frame("BACK_HORIZONTAL", 0)
                h.finish()
                for _ in range(3):
                    h.frame(seen, 0)
                self.assertEqual(h.c.remembered, "FRONT_LEFT")
                h.finish()
                h.frame("BACK_HORIZONTAL", 0)
                h.finish()  # eject
                h.frame(card=False)
                h.assertState("ALIGNED")
                self.assertEqual(h.motors.turns, [("align", "pos", "hold"), ("flip", 1, 180.0),
                                                  ("flip", -1, 180.0), ("align", "pos", "home")] + [("align", "pos", "hold"), ("flip", 1, 180.0), ("align", "pos", "home"),
                   ("align", "pos", "hold"), ("flip", -1, 180.0), ("align", "pos", "home")])

    def test_flip_that_shows_no_chip_goes_on_with_a_half_turn_and_the_eject(self):
        h = Harness()
        h.frame("BACK_HORIZONTAL", 0)
        h.finish()
        for _ in range(5):
            h.frame("BACK_HORIZONTAL", 0)
        h.assertState("WAIT_POSE")  # keeps looking for the chip until the pose timeout
        h.frame("BACK_HORIZONTAL", 0, dt=60)  # gives up: flip back, release
        self.assertEqual(h.motors.turns[-1], ("flip", -1, 180.0))
        self.assertIsNone(h.c.card_hint)
        h.finish()
        self.assertEqual(h.motors.turns[-2:], [("flip", -1, 180.0), ("align", "pos", "home")])
        h.frame("BACK_HORIZONTAL", 2)
        self.assertEqual(h.motors.turns[-1], ("table", 1, 3600.0))  # half turn whatever the chip side was
        self.assertIsNone(self.axis_turn_until(h, (2, 1, 178), pose="BACK_HORIZONTAL"))
        self.assertEqual(self.axis_turn_until(h, (120, 60, 20, 5), pose="BACK_HORIZONTAL"), 5)
        h.finish("STOPPED")
        h.frame("BACK_HORIZONTAL", 1)
        self.assertEqual(h.motors.turns[-1], ("align", "pos", "hold"))  # the eject
        h.finish()
        self.assertEqual(h.motors.turns[-6:], [("align", "pos", "hold"), ("flip", 1, 180.0), ("align", "pos", "home"),
                                               ("align", "pos", "hold"), ("flip", -1, 180.0), ("align", "pos", "home")])
        h.frame(card=False)
        h.assertState("ALIGNED")

    def test_small_correction_does_not_stop_at_once(self):
        h = Harness()
        h.frame("FRONT_LEFT", 7.0)  # chip at the exit, outside tolerance 5 but inside stop_window 6
        self.assertEqual(self.axis_turn_until(h, (7.0, 6.9, 5.0, 3.4)), 3.4)  # stops half way (3.5)

    def test_lost_card_stops_the_axis_turn(self):
        h = Harness()
        h.frame("FRONT_LEFT", 60)
        h.c.handle_event({"event": "ack", "id": 1}, h.t)
        for _ in range(9):  # card_hold_frames 8
            h.frame(card=False)
        self.assertEqual(h.motors.stops, [1])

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

    def test_pre_steps_run_once_when_a_card_is_present(self):
        h = Harness(card_present_frames=5, pre_steps=[{"motor": "align", "pos": "hold"}, {"motor": "align", "pos": "home"},
                                                       {"motor": "table", "deg": 360, "dir": 1}])
        for _ in range(4):
            h.frame("UNKNOWN")
        self.assertEqual(h.motors.turns, [])
        h.frame("UNKNOWN")  # the card has been on the stage for card_present_frames: no pose needed
        self.assertEqual(h.motors.turns, [("align", "pos", "hold")])
        h.finish()
        self.assertEqual(h.motors.turns, [("align", "pos", "hold"), ("align", "pos", "home"), ("table", 1, 360.0)])
        h.frame("FRONT_LEFT")
        h.finish()  # hold and release at the exit
        h.frame("FRONT_LEFT")
        h.assertState("ALIGNED")

    def test_the_guide_aligns_any_card_whatever_it_shows(self):
        for pose, angle in (("UNKNOWN", 40.0), ("BACK_VERTICAL", 90.0), ("FRONT_UP", 90.0)):
            h = Harness(card_present_frames=3, pre_steps=[{"motor": "align", "pos": "hold"}])
            for _ in range(3):
                h.frame(pose, angle)
            self.assertEqual(h.motors.turns, [("align", "pos", "hold")], pose)

    def test_no_pose_after_the_first_steps_times_out(self):
        h = Harness(pre_steps=[{"motor": "align", "pos": "hold"}])
        for _ in range(5):
            h.frame("FRONT_DOWN")
        h.finish()  # the arm knocked the card away: no pose from now on
        for _ in range(12):
            h.frame("UNKNOWN", dt=1.0)
        h.assertState("ERROR")
        self.assertEqual(h.c.reason, "no_stable_pose")

    def test_a_vision_pause_does_not_eat_the_pose_wait(self):
        h = Harness(pre_steps=[{"motor": "align", "pos": "hold"}])
        for _ in range(5):
            h.frame("FRONT_DOWN")
        h.finish()
        h.t += 30.0  # vision paused for 30 s: no frames at all
        h.c.vision_resumed(h.t)
        h.frame("UNKNOWN")  # the first frames after resuming have no pose yet
        h.assertState("WAIT_POSE")

    def test_failed_event_and_pose_timeout(self):
        h = Harness()
        h.frame("FRONT_RIGHT")
        h.c.handle_event({"event": "failed", "id": 1, "reason": "no_ack"}, h.t)
        self.assertEqual((h.c.state, h.c.reason), ("ERROR", "motor_no_ack"))
        for _ in range(10):
            h.frame(card=False)
        h.assertState("WAIT_POSE")  # card removed -> ready for the next one
        h.frame("FRONT_RIGHT")
        h.finish()
        h.frame("UNKNOWN", dt=11.0)
        self.assertEqual(h.c.reason, "no_stable_pose")

    def test_auto_off_during_move_stops_it(self):
        h = Harness()
        h.frame("FRONT_RIGHT")
        h.c.set_enabled(False, h.t)
        self.assertEqual(h.motors.stops, [1])
        self.assertIsNone(h.c.move)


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
