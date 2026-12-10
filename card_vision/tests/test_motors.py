"""Motor service: fake Arduino, bus, TCP server and client. Standard library only."""
import json
from collections import deque
import threading
import time
import unittest
from unittest.mock import Mock

from cardvision.motors import (CommandError, CommandServer, FakeArduino, MotorBus, MotorClient, SerialLink,
                               load_motor_config, parse_text_command)

CFG = load_motor_config()  # the real motors.json: also checks that it is valid


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class ClientTests(unittest.TestCase):
    def test_request_keeps_events_after_the_reply_in_the_same_packet(self):
        client = MotorClient.__new__(MotorClient)
        client.sock = Mock()
        client.timeout = 1.
        client.req = 0
        client.pending_events = deque()
        reply = {"reply": True, "req": 1, "ok": True}
        event = {"event": "failed", "id": 2, "reason": "arduino_not_held"}
        client._read = Mock(side_effect=[[reply, event], []])
        self.assertEqual(client.request({"cmd": "status"}), reply)
        self.assertEqual(client.events(), [event])


class SilentLink:
    def __init__(self):
        self.sent = []

    def send(self, line):
        self.sent.append(line)

    def poll(self):
        return []

    def describe(self):
        return "silent"


def home_arm(arduino, clock, turn_id=60000):
    """Send the arm home like an operator after boot (the table refuses to turn before that)."""
    arduino.send(f"MOVE {turn_id} 2 180 15")
    clock.t += 0.7 + 0.5 + 0.01
    lines = arduino.poll()
    assert lines == [f"ACK {turn_id}", f"DONE {turn_id} 2 REACHED 1200 180"], lines


class FakeArduinoTests(unittest.TestCase):
    """The fake must behave like CardMotors.ino v8: timing, interlocks and the kill switch."""

    def setUp(self):
        self.clock = Clock()
        self.arduino = FakeArduino(3, self.clock, hold_deg=0)  # raw protocol tests below use hold = 0
        home_arm(self.arduino, self.clock)

    def test_table_refused_while_the_arm_position_is_unknown(self):
        fresh = FakeArduino(3, self.clock, hold_deg=0)  # just booted: the arm may be anywhere
        fresh.send("TURN 1 0 1 1000")
        self.assertEqual(fresh.poll(), ["NAK 1 NOT_RELEASED"])
        home_arm(fresh, self.clock, 2)
        fresh.send("TURN 3 0 1 1000")
        self.assertEqual(fresh.poll(), ["ACK 3"])
        fresh.send("STOP 3")
        self.clock.t += 1.0
        fresh.poll()
        fresh.press_kill(True)  # limp after a kill: unknown again
        fresh.press_kill(False)
        self.clock.t += 0.2
        fresh.send("RESET")
        fresh.send("TURN 4 0 1 1000")
        self.assertEqual(fresh.poll(), ["ESTOP 1", "ESTOP 0", "NAK 4 NOT_RELEASED"])

    def test_reboot_clears_a_software_estop_and_forgets_the_arm(self):
        a = self.arduino
        a.send("ESTOP")
        a.reboot()
        a.send("PING")
        a.send("TURN 1 0 1 1000")
        self.assertEqual(a.poll(), ["ESTOP 1", "BOOT9 3 ESTOP 0", "READY9 3 ESTOP 0", "NAK 1 NOT_RELEASED"])

    def test_timeout_reports_done_after_arm_ramp_and_settle(self):
        self.arduino.send("TURN 5 0 1 1000")
        self.assertEqual(self.arduino.poll(), ["ACK 5"])
        self.clock.t += 0.35 + 1.0 + 0.25 + 0.34
        self.assertEqual(self.arduino.poll(), [])
        self.clock.t += 0.02
        self.assertEqual(self.arduino.poll(), ["DONE 5 0 TIMEOUT 1000"])

    def test_stop_busy_and_unknown_stop(self):
        self.arduino.send("TURN 1 0 1 5000")
        self.arduino.send("TURN 2 0 1 5000")
        self.assertEqual(self.arduino.poll(), ["ACK 1", "NAK 2 BUSY"])
        self.clock.t += 0.35 + 2.0
        self.arduino.send("STOP 1")
        self.arduino.send("STOP 9")
        self.clock.t += 0.7
        self.assertEqual(self.arduino.poll(), ["NAK 9 NOT_RUNNING", "DONE 1 0 STOPPED 2000"])

    def test_flip_needs_hold_and_table_needs_the_arm_up(self):
        a = self.arduino
        a.send("TURN 1 1 1 3000")
        self.assertEqual(a.poll(), ["NAK 1 NOT_HELD"])
        a.send("MOVE 2 2 0 15")       # first move homes to 180 (0.7 s), then 180 steps of 15 ms
        self.assertEqual(a.poll(), ["ACK 2"])
        self.clock.t += 0.7 + 180 * 0.015 + 0.5 - 0.01
        self.assertEqual(a.poll(), [])
        self.clock.t += 0.02
        self.assertEqual(a.poll(), ["DONE 2 2 REACHED 3900 0"])
        a.send("TURN 3 0 1 1000")
        a.send("TURN 4 1 1 3000")
        self.assertEqual(a.poll(), ["NAK 3 NOT_RELEASED", "ACK 4"])
        a.send("MOVE 5 2 180 15")
        self.assertEqual(a.poll(), ["NAK 5 ARM_BUSY"])  # never under a turning plate
        a.send("TURN 6 2 1 1000")
        self.assertEqual(a.poll(), ["NAK 6 TYPE"])  # the arm takes MOVE, not TURN

    def test_flip_stops_at_its_end_switches_and_the_table_needs_the_flat_one(self):
        a = self.arduino  # 13 deg/s: 180 deg take about 13.8 s
        a.send("MOVE 2 2 0 15")  # hold the card
        self.clock.t += 0.7 + 180 * 0.015 + 0.5 + 0.01
        a.poll()
        a.send("TURN 3 1 -1 3000")  # already on the flat switch: no "finished" flip from a broken wire
        self.assertEqual(a.poll(), ["NAK 3 AT_SWITCH"])
        a.send("TURN 4 1 1 2000")  # cap before the flipped switch: TIMEOUT, plate stands in between
        self.clock.t += 0.35 + 2.0 + 0.25 + 0.35 + 0.01
        self.assertEqual(a.poll(), ["ACK 4", "DONE 4 1 TIMEOUT 2000"])
        self.assertFalse(a.flip_level)
        a.send("LEVEL")
        self.assertEqual(a.poll(), ["LEVEL 0"])
        a.send("TURN 5 1 1 20000")  # on to the flipped switch: stops there, before the cap
        self.clock.t += 0.35 + 20.0
        lines = a.poll()
        self.assertEqual(lines[0], "ACK 5")
        self.assertTrue(lines[1].startswith("DONE 5 1 REACHED "), lines)
        self.assertLess(int(lines[1].split()[4]), 20000)
        self.assertAlmostEqual(a.angle_now(1), 180.0)
        a.send("TURN 6 1 -1 20000")  # back -180 to the flat switch
        self.clock.t += 0.35 + 14.0 + 0.35 + 0.01
        lines = a.poll()
        self.assertTrue(lines[-1].startswith("DONE 6 1 REACHED "), lines)
        self.assertAlmostEqual(a.angle_now(1), 0.0)
        self.assertTrue(a.flip_level)
        a.send("MOVE 7 2 180 15")
        self.clock.t += 180 * 0.015 + 0.5 + 0.01
        a.poll()
        a.send("TURN 8 0 1 1000")
        self.assertEqual(a.poll(), ["ACK 8"])

    def test_switch_query_reports_both_end_switches(self):
        a = self.arduino
        a.send("SW")
        self.assertEqual(a.poll(), ["SW 1 0"])  # plate flat
        a.angles[1] = 180.0
        a.send("SW")
        self.assertEqual(a.poll(), ["SW 0 1"])
        self.assertEqual(parse_text_command("sw"), {"cmd": "switches"})

    def test_table_ignores_the_flip_end_switches(self):
        a = self.arduino
        a.angles[1] = 40.0  # plate off its flat switch: only the flip cares
        a.send("MOVE 2 2 180 15")
        self.clock.t += 0.7 + 0.5 + 0.01
        a.poll()
        a.send("TURN 3 0 1 1000")
        self.assertEqual(a.poll(), ["ACK 3"])

    def test_flip_turn_time_is_capped(self):
        a = self.arduino
        a.send("MOVE 2 2 0 15")
        self.clock.t += 0.7 + 180 * 0.015 + 0.5 + 0.01
        a.poll()
        a.send("TURN 3 1 1 20001")
        a.send("TURN 4 1 1 20000")
        self.assertEqual(a.poll(), ["NAK 3 ARGS", "ACK 4"])

    def test_pins_are_reported_set_and_checked(self):
        a = self.arduino
        a.send("PINS")
        a.send("PINS 9 10 11")
        a.send("PINS 2 10 11")    # the kill switch pin
        a.send("PINS 9 9 11")     # shared pin
        a.send("PINS 9 10")       # one missing
        self.assertEqual(a.poll(), ["PINS 8 6 7", "PINS 9 10 11", "PINS ERR ARGS", "PINS ERR ARGS", "PINS ERR ARGS"])
        a.send("MOVE 1 2 0 15")
        a.send("PINS 3 4 5")      # never while a motor moves
        self.assertEqual(a.poll(), ["ACK 1", "PINS ERR BUSY"])

    def test_arm_stopped_while_homing_is_not_taken_for_up(self):
        a = self.arduino
        a.send("MOVE 1 2 180 15")  # after boot the arm position is unknown: it homes first
        self.clock.t += 0.3
        a.send("STOP 1")
        self.clock.t += 0.6
        a.poll()
        a.send("TURN 2 0 1 1000")
        self.assertEqual(a.poll(), ["NAK 2 NOT_RELEASED"])

    def test_pin_13_is_refused(self):
        self.arduino.send("PINS 13 6 7")
        self.assertEqual(self.arduino.poll(), ["PINS ERR ARGS"])

    def test_arm_stop_holds_where_it_is(self):
        a = self.arduino
        a.send("MOVE 1 2 0 10")
        self.clock.t += 0.7 + 0.5  # 50 steps
        a.send("STOP 1")
        self.clock.t += 0.6
        self.assertEqual(a.poll(), ["ACK 1", "DONE 1 2 STOPPED 1700 130"])  # includes the 0.5 s settle

    def test_kill_switch_latches_until_released_and_reset(self):
        a = self.arduino
        a.send("TURN 1 0 1 5000")
        self.clock.t += 1.35
        a.press_kill(True)
        self.assertEqual(a.poll(), ["ACK 1", "DONE 1 0 ESTOP 1000", "ESTOP 1"])
        a.send("TURN 2 0 1 1000")
        a.send("RESET")
        a.send("PING")
        self.assertEqual(a.poll(), ["NAK 2 ESTOP", "NAK 0 ESTOP_ACTIVE", "READY9 3 ESTOP 1"])
        a.press_kill(False)
        a.send("RESET")  # too soon: the switch must read closed for 100 ms
        self.clock.t += 0.2
        a.send("RESET")
        a.send("TURN 3 0 1 1000")  # the arm went limp: unknown until it is sent home again
        self.assertEqual(a.poll(), ["NAK 0 ESTOP_ACTIVE", "ESTOP 0", "NAK 3 NOT_RELEASED"])
        home_arm(a, self.clock)
        a.send("TURN 4 0 1 1000")
        self.assertEqual(a.poll(), ["ACK 4"])

    def test_software_estop(self):
        a = self.arduino
        a.send("ESTOP")
        a.send("TURN 1 0 1 1000")
        self.clock.t += 0.2
        a.send("RESET")
        self.assertEqual(a.poll(), ["ESTOP 1", "NAK 1 ESTOP", "ESTOP 0"])

    def test_bad_arguments(self):
        for line in ("TURN 1 7 1 1000", "TURN 1 0 2 1000", "TURN 1 0 1 10", "TURN x 0 1 100", "MOVE 1 2 200 15"):
            self.arduino.send(line)
        self.arduino.send("SPIN")
        self.assertEqual(self.arduino.poll(), ["NAK 1 ARGS", "NAK 1 ARGS", "NAK 1 ARGS", "NAK 0 ARGS",
                                               "NAK 1 ARGS", "ERR_UNKNOWN"])


class BusTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.bus = MotorBus(FakeArduino(3, self.clock), CFG, self.clock)
        self.home()

    def home(self):
        self.bus.move("align", "home")
        self.assertEqual([e["event"] for e in self.run_for(1.3)], ["ack", "done"])

    def run_for(self, seconds: float, step: float = 0.1) -> list[dict]:
        """Poll like motor_server's loop does (the poll also sends the heartbeat)."""
        events = []
        for _ in range(int(round(seconds / step))):
            self.clock.t += step
            events += self.bus.poll()
        return events

    def test_lost_estop_line_is_recovered_from_the_refusal(self):
        self.bus.link.send("ESTOP")
        self.bus.link.out.clear()  # the "ESTOP 1" line never reached the host
        self.assertFalse(self.bus.estop)
        self.bus.turn("table", 1, degrees=10)
        events = self.bus.poll()
        self.assertTrue(self.bus.estop)
        self.assertIn({"event": "estop", "on": True}, events)

    def test_flip_limit_is_checked_before_sending(self):
        with self.assertRaises(CommandError):
            self.bus.turn("flip", 1, ms=15000, limit_factor=1.4)

    def test_degrees_use_ms_per_rev(self):
        started = self.bus.turn("table", 1, degrees=90)
        self.assertEqual((started["nominal_ms"], started["limit_ms"]), (6000, 6000))  # 24000 ms per rev
        started = self.bus.turn("flip", -1, degrees=180, limit_factor=1.5)
        self.assertEqual(started["limit_ms"], 7800)  # reverse 10400 ms per rev
        events = self.bus.poll()
        self.assertEqual([e["event"] for e in events], ["ack", "failed"])
        self.assertEqual(events[1]["reason"], "arduino_not_held")  # the arm does not hold a card
        with self.assertRaises(CommandError):
            self.bus.turn("table", 1, degrees=90)  # busy

    def test_refuses_bad_requests(self):
        for kwargs in ({"degrees": 90, "ms": 100}, {}, {"degrees": 0}, {"ms": 70000}, {"ms": 10}):
            with self.subTest(kwargs=kwargs), self.assertRaises(CommandError):
                self.bus.turn("table", 1, **kwargs)
        with self.assertRaises(CommandError):
            self.bus.turn("nope", 1, degrees=90)
        with self.assertRaises(CommandError):
            self.bus.stop(42)

    def test_done_event_and_status(self):
        turn = self.bus.turn("table", 1, ms=500)
        self.bus.poll()
        self.assertTrue(self.bus.status()[0]["busy"])
        done = self.run_for(2.0)
        self.assertEqual(done[0]["event"], "done")
        self.assertEqual((done[0]["id"], done[0]["outcome"], done[0]["run_ms"]), (turn["id"], "TIMEOUT", 500))
        self.assertFalse(self.bus.status()[0]["busy"])

    def test_arm_positions_and_types(self):
        with self.assertRaises(CommandError):
            self.bus.turn("align", 1, ms=500)
        with self.assertRaises(CommandError):
            self.bus.move("table", "hold")
        with self.assertRaises(CommandError):
            self.bus.move("align", "middle")
        move = self.bus.move("align", "hold")
        self.assertEqual((move["angle"], move["nominal_ms"]), (25, 700 + 155 * 15 + 500))
        self.bus.poll()
        done = self.run_for(4.0)[0]
        self.assertEqual((done["outcome"], done["angle"]), ("REACHED", 25))
        self.assertEqual(self.bus.status()[2]["angle"], 25)
        flip = self.bus.turn("flip", 1, degrees=180)
        self.assertEqual((flip["nominal_ms"], flip["limit_ms"]), (3400, 5100))  # cap 1.5x: the end switch stops it
        self.assertEqual(self.bus.poll()[0]["event"], "ack")  # held: the flip is allowed

    def test_silent_host_stops_motions(self):
        turn = self.bus.turn("table", 1, ms=5000)
        self.run_for(1.0)  # heartbeats flow: still running
        self.assertTrue(self.bus.status()[0]["busy"])
        self.clock.t += 1.5  # motor_server hung: no HB for 1.5 s
        done = [e for e in self.bus.poll() + self.run_for(1.0) if e["event"] == "done"][0]  # after the ramp down
        self.assertEqual((done["id"], done["outcome"]), (turn["id"], "HOST_LOST"))
        self.assertLess(done["run_ms"], 5000)
        self.bus.turn("table", 1, ms=500)  # not latched: the next command works
        self.assertEqual(self.bus.poll()[0]["event"], "ack")

    def test_arm_stops_where_it_is_when_the_host_goes_silent(self):
        self.bus.move("align", "hold")
        self.run_for(1.0)  # homing (0.7 s) then a few steps
        self.clock.t += 3.0
        done = self.bus.poll()[0]
        self.assertEqual(done["outcome"], "HOST_LOST")
        self.assertTrue(0 < done["angle"] < 180)

    def test_no_watchdog_without_heartbeat(self):
        arduino = FakeArduino(3, self.clock)  # e.g. Serial Monitor tests: nobody sends HB
        home_arm(arduino, self.clock)
        arduino.send("TURN 1 0 1 3000")
        self.clock.t += 5.0
        self.assertEqual(arduino.poll(), ["ACK 1", "DONE 1 0 TIMEOUT 3000"])

    def test_table_refused_until_the_arm_is_homed(self):
        bus = MotorBus(FakeArduino(3, self.clock), CFG, self.clock)
        with self.assertRaisesRegex(CommandError, "move it home"):
            bus.turn("table", 1, ms=500)
        bus.turn("flip", 1, ms=500)  # the flip is the firmware's call (NOT_HELD), not refused here

    def test_arduino_reboot_fails_motions_and_forgets_the_arm(self):
        turn = self.bus.turn("table", 1, ms=5000)
        self.bus.poll()
        self.bus.link.reboot()
        events = self.bus.poll()
        self.assertEqual([(e["event"], e.get("reason")) for e in events],
                         [("failed", "arduino_reboot"), ("reboot", None)])
        self.assertEqual(events[0]["id"], turn["id"])
        self.assertFalse(self.bus.status()[0]["busy"])
        with self.assertRaisesRegex(CommandError, "move it home"):
            self.bus.turn("table", 1, ms=500)

    def test_lost_done_sends_stop_and_forgets_the_arm(self):
        link = SilentLink()
        bus = MotorBus(link, CFG, self.clock)
        move = bus.move("align", "hold")
        bus.turns[move["id"]]["acked"] = True
        self.clock.t += move["nominal_ms"] / 1000 + 2.5
        events = bus.poll()
        self.assertEqual((events[0]["event"], events[0]["reason"]), ("failed", "no_done"))
        self.assertIn(f"STOP {move['id']}", link.sent)
        self.assertIsNone(bus.arm_angle["align"])

    def test_kill_switch_events_and_refusals(self):
        self.bus.turn("table", 1, ms=5000)
        self.bus.poll()
        self.bus.link.press_kill(True)
        events = self.bus.poll()
        self.assertEqual([(e["event"], e.get("outcome", e.get("on"))) for e in events],
                         [("done", "ESTOP"), ("estop", True)])
        with self.assertRaises(CommandError):
            self.bus.turn("table", 1, ms=500)
        self.bus.reset()
        self.assertEqual(self.bus.poll()[0]["event"], "reset_refused")
        self.bus.link.press_kill(False)
        self.clock.t += 0.2
        self.bus.reset()
        self.assertEqual(self.bus.poll(), [{"event": "estop", "on": False}])
        with self.assertRaisesRegex(CommandError, "move it home"):  # limp during the kill
            self.bus.turn("table", 1, ms=500)
        self.home()
        self.bus.turn("table", 1, ms=500)

    def test_no_ack_fails_and_frees_the_motor(self):
        link = SilentLink()
        bus = MotorBus(link, CFG, self.clock)
        bus.arm_angle["align"] = 180  # pretend homed: this test is about the ACK
        bus.turn("table", 1, ms=1000)
        self.clock.t += 1.5
        events = bus.poll()
        self.assertEqual((events[0]["event"], events[0]["reason"]), ("failed", "no_ack"))
        self.assertEqual(link.sent[-1], "STOP 1")
        bus.turn("table", 1, ms=1000)  # not busy any more


class PinsBusTests(unittest.TestCase):
    def test_unknown_arm_gets_the_longest_time_budget(self):
        clock = Clock()
        bus = MotorBus(FakeArduino(3, clock), CFG, clock)
        # unknown arm going home: it may be stopped near 0 and step all the way up
        self.assertGreaterEqual(bus.move("align", "home")["nominal_ms"], 180 * CFG["motors"]["align"]["step_ms"])

    def test_setting_pins_forgets_the_arm_even_when_they_are_unchanged(self):
        clock = Clock()
        bus = MotorBus(FakeArduino(3, clock), CFG, clock)
        bus.move("align", "home")
        for _ in range(13):
            clock.t += 0.1
            bus.poll()
        self.assertEqual(bus.arm_unknown(), [])
        bus.set_pins([8, 6, 7])
        clock.t += 0.1
        bus.poll()
        self.assertEqual(bus.arm_unknown(), ["align"])


class TextCommandTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_text_command("turn table 180 +"),
                         {"cmd": "turn", "motor": "table", "deg": 180.0, "dir": 1})
        self.assertEqual(parse_text_command("run flip 5000 -"),
                         {"cmd": "turn", "motor": "flip", "ms": 5000.0, "dir": -1})
        self.assertEqual(parse_text_command("stop 3"), {"cmd": "stop", "id": 3})
        self.assertEqual(parse_text_command("auto on"), {"cmd": "auto", "on": True})
        self.assertEqual(parse_text_command("pins"), {"cmd": "pins"})
        self.assertEqual(parse_text_command("pins 9 10 11"), {"cmd": "pins", "pins": ["9", "10", "11"]})
        for bad in ("", "turn table x +", "turn table 90", "spin"):
            with self.subTest(bad=bad), self.assertRaises(CommandError):
                parse_text_command(bad)


class ServerTests(unittest.TestCase):
    """Real TCP on an ephemeral localhost port with a real-time fake Arduino."""

    def setUp(self):
        self.server = CommandServer(MotorBus(FakeArduino(3), CFG), "127.0.0.1", 0)
        self.running = True
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.client = MotorClient(f"127.0.0.1:{self.server.port}")
        self.seen = []
        home = self.client.request({"cmd": "move", "motor": "align", "pos": "home"})["turn"]
        self.wait_for("done", home["id"])

    def serve(self):
        while self.running and not self.server.shutdown_requested:
            self.server.poll(0.005)

    def tearDown(self):
        self.client.close()
        self.running = False
        self.thread.join(2)
        self.server.close()

    def wait_for(self, kind, turn_id, seconds=3.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.seen.extend(self.client.events(0.05))
            for event in self.seen:
                if event.get("event") == kind and event.get("id") == turn_id:
                    return event
        self.fail(f"no {kind} for {turn_id}")

    def test_turn_status_busy_and_interlock(self):
        status = self.client.request({"cmd": "status"})
        self.assertEqual([m["name"] for m in status["motors"]], ["table", "flip", "align"])
        a = self.client.request({"cmd": "turn", "motor": "table", "ms": 100, "dir": 1})["turn"]
        b = self.client.request({"cmd": "turn", "motor": "flip", "ms": 100, "dir": -1})["turn"]
        busy = self.client.request({"cmd": "turn", "motor": "table", "ms": 100, "dir": 1})
        self.assertFalse(busy["ok"])
        self.assertEqual(self.wait_for("done", a["id"])["outcome"], "TIMEOUT")
        self.assertEqual(self.wait_for("failed", b["id"])["reason"], "arduino_not_held")
        self.assertFalse(status["estop"])

    def test_auto_mode_locks_manual_moves_and_stop_all_ends_it(self):
        self.assertTrue(self.client.request({"cmd": "vision", "motors": ["table"]})["ok"])  # the camera process
        self.assertTrue(self.client.request({"cmd": "auto", "on": True})["auto"])
        manual = self.client.request({"cmd": "turn", "motor": "table", "deg": 90, "dir": 1})
        self.assertIn("auto mode is on", manual["error"])
        auto = self.client.request({"cmd": "turn", "motor": "table", "deg": 90, "dir": 1, "source": "auto"})
        self.assertTrue(auto["ok"])
        self.assertTrue(self.client.request({"cmd": "stop"})["ok"])
        self.assertEqual(self.wait_for("done", auto["turn"]["id"])["outcome"], "STOPPED")
        self.assertFalse(self.client.request({"cmd": "status"})["auto"])

    def test_losing_the_camera_process_switches_auto_off(self):
        camera = MotorClient(f"127.0.0.1:{self.server.port}")
        self.assertTrue(camera.request({"cmd": "vision", "motors": ["table"]})["ok"])
        self.assertTrue(camera.request({"cmd": "auto", "on": True})["auto"])
        camera.close()  # crash or restart: it must not resume the sequence on its own when back
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.client.request({"cmd": "status"})["auto"]:
            time.sleep(0.02)
        self.assertFalse(self.client.request({"cmd": "status"})["auto"])

    def test_host_lost_switches_auto_off(self):
        self.server.auto = True
        self.server.bus.poll = lambda: [{"event": "done", "id": 9, "motor": "flip", "outcome": "HOST_LOST"}]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.server.auto:
            time.sleep(0.02)
        self.assertFalse(self.server.auto)

    def test_camera_stopped_turn_stops_when_the_camera_process_goes_quiet(self):
        from unittest.mock import patch
        import cardvision.motors as motors_module
        camera = MotorClient(f"127.0.0.1:{self.server.port}")
        self.assertTrue(camera.request({"cmd": "vision", "motors": ["table"]})["ok"])
        with patch.object(motors_module, "VISION_SILENT_S", 0.4):
            turn = self.client.request({"cmd": "turn", "motor": "table", "deg": 90, "dir": 1,
                                        "stop": "vision"})["turn"]
            for _ in range(4):  # watching keeps it running
                time.sleep(0.2)
                camera.sock.sendall(b'{"cmd": "watching"}\n')
            self.assertNotIn("done", [e.get("event") for e in self.client.events(0.0)
                                      if e.get("id") == turn["id"]])
            done = self.wait_for("done", turn["id"])  # silence: stopped by the server
        self.assertEqual(done["outcome"], "STOPPED")
        self.assertTrue(any(e.get("event") == "vision_stalled" for e in self.seen))
        camera.close()

    def test_only_the_camera_process_sends_auto_moves(self):
        self.assertTrue(self.client.request({"cmd": "auto", "on": True})["auto"])
        auto = self.client.request({"cmd": "turn", "motor": "table", "deg": 90, "dir": 1, "source": "auto"})
        self.assertIn("vision client", auto["error"])

    def test_malformed_values_are_refused_not_fatal(self):
        for request in ({"cmd": "turn", "motor": "table", "dir": "x", "ms": 500},
                        {"cmd": "turn", "motor": "table", "dir": 1, "ms": float("nan")},
                        {"cmd": "turn", "motor": "table", "dir": 1, "ms": float("inf")},
                        {"cmd": "turn", "motor": "table", "dir": 1, "deg": 90, "limit_factor": "big"},
                        {"cmd": "stop", "id": "abc"}, {"cmd": "move", "motor": "align", "angle": "up"},
                        {"cmd": "turn", "motor": "table", "dir": 1, "ms": 500, "source": "robot"}):
            with self.subTest(request=request):
                self.assertFalse(self.client.request(request)["ok"])
        self.assertTrue(self.thread.is_alive())
        self.assertTrue(self.client.request({"cmd": "status"})["ok"])

    def test_bad_json_and_unknown_command(self):
        self.client.sock.sendall(b"not json\n")
        deadline = time.monotonic() + 2
        replies = []
        while not replies and time.monotonic() < deadline:
            replies = [m for m in self.client._read(0.1) if m.get("reply")]
        self.assertFalse(replies[0]["ok"])
        self.assertFalse(self.client.request({"cmd": "dance"})["ok"])

    def test_shutdown(self):
        self.assertTrue(self.client.request({"cmd": "shutdown"})["ok"])
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())


if __name__ == "__main__":
    unittest.main()

    def test_pins_change_from_the_panel_and_bad_ones_are_refused(self):
        reply = self.client.request({"cmd": "pins", "pins": {"table": 9, "flip": 10, "align": 11}})
        self.assertTrue(reply["ok"])
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = {row["name"]: row["pin"] for row in self.client.request({"cmd": "status"})["motors"]}
            if rows["table"] == 9:
                break
            time.sleep(0.02)
        self.assertEqual(rows, {"table": 9, "flip": 10, "align": 11})
        for bad in ({"table": 1, "flip": 10, "align": 11}, {"table": 9, "flip": 10}):
            with self.subTest(bad=bad):
                self.assertFalse(self.client.request({"cmd": "pins", "pins": bad})["ok"])


class CalibrationTests(unittest.TestCase):
    def make_server(self, config_path=None):
        cfg = load_motor_config(config_path) if config_path else load_motor_config()
        server = CommandServer(MotorBus(FakeArduino(3), cfg), "127.0.0.1", 0, config_path=config_path)
        self.addCleanup(server.close)
        return server

    def test_in_memory_when_no_config_path(self):
        server = self.make_server()
        reply = server.handle(json.dumps({"cmd": "calibrate", "motor": "flip", "dir": -1, "ms_per_rev": 9500}))
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["saved"])
        self.assertEqual(server.bus.motors["flip"]["ms_per_rev"]["reverse"], 9500)
        turn = server.bus.turn("flip", -1, degrees=180)
        self.assertEqual(turn["nominal_ms"], 4750)

    def test_saved_to_motors_json(self):
        import shutil
        import tempfile
        from pathlib import Path
        from cardvision.motors import DEFAULT_CONFIG
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        path = folder / "motors.json"
        shutil.copy(DEFAULT_CONFIG, path)
        server = self.make_server(path)
        self.assertTrue(server.handle(json.dumps({"cmd": "calibrate", "motor": "table", "dir": 1,
                                                  "ms_per_rev": 12345.4}))["saved"])
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["motors"]["table"]["ms_per_rev"], {"forward": 12345, "reverse": 24000})
        self.assertEqual(saved["motors"]["align"]["type"], "positional")
        self.assertIn("_note", saved)  # other content kept

    def test_rejects_bad_values_and_parses_text(self):
        server = self.make_server()
        for bad in ({"motor": "flip", "dir": 1, "ms_per_rev": 10}, {"motor": "x", "dir": 1, "ms_per_rev": 9000},
                    {"motor": "align", "dir": 1, "ms_per_rev": 9000},
                    {"motor": "flip", "dir": 0, "ms_per_rev": 9000}):
            with self.subTest(bad=bad):
                self.assertFalse(server.handle(json.dumps({"cmd": "calibrate", **bad}))["ok"])
        self.assertEqual(parse_text_command("calibrate flip - 9500"),
                         {"cmd": "calibrate", "motor": "flip", "dir": -1, "ms_per_rev": 9500.0})
        self.assertEqual(parse_text_command("shutdown"), {"cmd": "shutdown"})


class FakeSerial:
    """Stands in for pyserial: one Uno on a USB cable that can be pulled and plugged back in."""

    class SerialException(OSError):
        pass

    def __init__(self):
        self.plugged, self.opened, self.port = True, [], None

    def Serial(self, port, baud, **options):
        if not self.plugged:
            raise self.SerialException(f"could not open port {port}")
        self.opened.append(port)
        self.port = FakeSerialPort(self)
        return self.port


class FakeSerialPort:
    def __init__(self, cable):
        self.cable, self.inbox, self.lines = cable, b"BOOT9 3 ESTOP 0\n", []

    @property
    def in_waiting(self):
        if not self.cable.plugged:
            raise self.cable.SerialException("device disconnected")
        return len(self.inbox)

    def read(self, size):
        data, self.inbox = self.inbox[:size], self.inbox[size:]
        return data

    def write(self, data):
        if not self.cable.plugged:
            raise self.cable.SerialException("write failed")
        for line in data.decode("ascii").split():
            self.lines.append(line)
            if line == "PING":
                self.inbox += b"READY9 3 ESTOP 0\n"
            elif line == "PINS":
                self.inbox += b"PINS 8 6 7\n"

    def close(self):
        pass


class UsbReplugTests(unittest.TestCase):
    """Pulling the Arduino's USB cable stops the rig; plugging it back in must just work again."""

    def setUp(self):
        self.cable = FakeSerial()
        self.link = SerialLink("/dev/ttyACM0", find=lambda: "/dev/ttyACM1", serial_module=self.cable)
        self.link.RETRY_S = 0.0
        self.server = CommandServer(MotorBus(self.link, CFG), "127.0.0.1", 0)
        self.addCleanup(self.server.close)

    def poll_until(self, kind, seconds=2.0):
        events, deadline = [], time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.server.poll(0)
            for message in self.sent():
                events.append(message)
            if any(e.get("event") == kind for e in events):
                return events
            time.sleep(0.01)
        self.fail(f"no {kind} event in {events}")

    def sent(self):
        events = self.captured[:]
        self.captured.clear()
        return events

    def request(self, **message):
        return self.server.handle(json.dumps(message))

    def test_unplug_cancels_and_refuses_then_replug_reconnects(self):
        self.captured = []
        self.server.broadcast = self.captured.append
        self.assertTrue(self.request(cmd="move", motor="align", pos="home")["ok"])
        self.server.auto = True

        self.cable.plugged = False
        events = self.poll_until("arduino")
        self.assertFalse(next(e for e in events if e.get("event") == "arduino")["connected"])
        self.assertTrue(any(e.get("event") == "failed" and e["reason"] == "arduino_unplugged" for e in events))
        self.assertFalse(self.server.auto)  # auto mode never resumes by itself
        self.assertFalse(self.request(cmd="status")["arduino_connected"])
        refused = self.request(cmd="move", motor="align", pos="home")
        self.assertFalse(refused["ok"])
        self.assertIn("USB", refused["error"])
        self.assertFalse(self.request(cmd="auto", on=True)["ok"])

        self.cable.plugged = True  # comes back under another name
        events = self.poll_until("arduino")
        self.assertTrue(any(e.get("event") == "reboot" for e in events))
        self.assertEqual(self.cable.opened[-1], "/dev/ttyACM1")
        self.assertTrue(self.request(cmd="status")["arduino_connected"])
        # like after any reset: the arm position is unknown until it is sent home
        self.assertFalse(self.request(cmd="turn", motor="table", deg=90, dir=1)["ok"])
        self.assertTrue(self.request(cmd="move", motor="align", pos="home")["ok"])

    def test_a_missing_board_at_start_is_still_an_error(self):
        self.cable.plugged = False
        with self.assertRaises(OSError):
            SerialLink("/dev/ttyACM0", serial_module=self.cable)
