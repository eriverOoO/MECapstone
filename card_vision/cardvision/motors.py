"""Motor service for arduino/CardMotors (serial protocol v9). Standard library only.

One process (motor_server.py) owns the serial port. Everything else -- the PC
button panel, motorctl.py, and the vision auto mode -- talks to it over a local
TCP socket with one JSON object per line. Replies carry "reply": true and the
request's "req" number; events ("turn", "ack", "done", "failed", "auto",
"estop", ...) are broadcast to every client.

Motors (motors.json):
  continuous  360-degree servos (table, flip): TURN for a time; degrees -> ms via ms_per_rev.
              The flip plate stops at its end switches (flat / flipped); the time is only its cap.
  positional  180-degree servo (align arm): MOVE to an angle; named positions home/hold
The firmware enforces the kill switch and the interlocks (flip only while the arm
holds the card, table only while the arm is up); this module reports its refusals.
"""
from __future__ import annotations

from collections import deque
import glob
import json
import math
import os
from pathlib import Path
import selectors
import socket
import threading
import time
from typing import Callable

READY = "READY9"
BOOT = "BOOT9"           # unsolicited after an Arduino reset
HEARTBEAT_S = 0.25        # MotorBus sends HB this often
HOST_TIMEOUT_S = 1.0      # firmware stops every motion after this much host silence
VISION_SILENT_S = 1.5     # no "watching" from the camera process this long: its camera-stopped turns stop
DIRECTIONS = {1: "forward", -1: "reverse"}
VISION_LIMIT_FACTOR = 1.4  # Arduino time limit of a camera-stopped turn, as a multiple of the calibrated time
DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "motors.json"
# Firmware timing, used for the fake Arduino and for "no DONE" deadlines.
ARM_MS, RAMP_MS, SETTLE_MS = 350, 250, 350
ARM_HOME_MS, ARM_SETTLE_MS = 700, 500
# Firmware roles by motor index (CardMotors.ino TABLE, FLIP, ARM).
TABLE_INDEX, FLIP_INDEX, ARM_INDEX = 0, 1, 2
FLIP_SWITCH_HEADROOM = 1.5  # flip by degrees: time cap = calibrated time x this (the end switch ends it)
NAK_TEXT = {
    "estop": "kill switch / ESTOP is active",
    "not_held": "the align arm must hold the card (move it to hold) before flipping",
    "not_released": "the align arm must be up (home) before the table turns",
    "reboot": "the Arduino restarted during the motion",
    "unplugged": "the Arduino USB cable was disconnected during the motion",
    "arm_busy": "the arm moves only while table and flip are stopped",
    "busy": "motor is busy",
    "type": "wrong command for this motor type",
    "args": "the Arduino rejected the arguments",
    "flip_not_level": "the flip plate is not on its flat end switch: hold the card with the arm "
                      "and turn the flip back (dir -1); it stops at the switch",
    "switch_fault": "both flip end switches read pressed: check their wiring (a broken wire reads pressed)",
    "at_switch": "the flip plate is already at that end switch",
}
FLIP_MAX_MS = 20000  # firmware MAX_FLIP_MS
FLIP_OUT_DIR = 1     # firmware FLIP_OUT_DIR: this flip dir runs to the flipped switch, the other to the flat one
FLIP_SWITCH_DEG = 180.0  # where the fake's flipped switch sits (the flat one is at 0)


UNPLUGGED = "Arduino USB is disconnected: plug it back in (it reconnects by itself)"
ARM_UNKNOWN = ("the align arm position is unknown (start, Arduino reset or kill): "
               "move it home first (move align home) before the table turns")


DEFAULT_PINS = (8, 6, 7)   # firmware default signal pins: table, flip, align arm
KILL_PIN = 2


def check_pins(pins, count: int) -> list[int]:
    """Servo signal pins for an Uno: 3..19 (A0..A5 = 14..19), all different; 0/1 are USB serial,
    2 is the kill switch. Raises CommandError otherwise."""
    try:
        values = [int(pin) for pin in pins]
    except (TypeError, ValueError):
        raise CommandError("pins must be whole numbers") from None
    if len(values) != count:
        raise CommandError(f"give {count} pins, one per motor")
    if any(not 3 <= pin <= 19 or pin == 13 for pin in values):
        raise CommandError("pins must be 3..19 except 13 (0/1 are USB serial, 2 is the kill switch, "
                           "13 blinks on every reset)")
    if len(set(values)) != len(values):
        raise CommandError("every motor needs its own pin")
    return values


class CommandError(ValueError):
    """A request the service refuses; the message goes back to the client."""


def load_motor_config(path: str | Path = DEFAULT_CONFIG) -> dict:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    motors = cfg.get("motors")
    if not isinstance(motors, dict) or not motors:
        raise ValueError("motors.json: 'motors' must name at least one motor")
    indexes = set()
    for name, motor in motors.items():
        index = motor.get("index")
        if not isinstance(index, int) or index < 0 or index in indexes:
            raise ValueError(f"motors.json: motor {name} needs a unique index >= 0")
        indexes.add(index)
        kind = motor.setdefault("type", "continuous")
        if kind == "continuous":
            rev = motor.get("ms_per_rev", {})
            for key in DIRECTIONS.values():
                if not isinstance(rev.get(key), (int, float)) or rev[key] <= 0:
                    raise ValueError(f"motors.json: motors.{name}.ms_per_rev.{key} must be positive")
        elif kind == "positional":
            positions = motor.get("positions", {})
            if not positions or not all(isinstance(v, int) and 0 <= v <= 180 for v in positions.values()):
                raise ValueError(f"motors.json: motors.{name}.positions must map names to 0..180")
            step = motor.setdefault("step_ms", 15)
            if not isinstance(step, int) or not 5 <= step <= 100:
                raise ValueError(f"motors.json: motors.{name}.step_ms must be 5..100")
        else:
            raise ValueError(f"motors.json: motors.{name}.type must be continuous or positional")
    cfg.setdefault("max_turn_ms", 60000)
    cfg.setdefault("min_turn_ms", 50)
    cfg.setdefault("ack_timeout_seconds", 1.0)
    cfg.setdefault("listen", "127.0.0.1:8765")
    # Use a distinct default port for simulation; command connections still check the server type.
    cfg.setdefault("listen_fake", "127.0.0.1:8766")
    if cfg["listen_fake"] == cfg["listen"]:
        raise ValueError("motors.json: listen and listen_fake must differ")
    return cfg


def listen_address(cfg: dict, fake: bool) -> str:
    """Where the motor server for a real (fake=False) or simulated Arduino listens."""
    return cfg["listen_fake"] if fake else cfg["listen"]


def split_address(address: str) -> tuple[str, int]:
    host, _, port = address.rpartition(":")
    return host or "127.0.0.1", int(port)


def find_serial_port() -> str:
    ports = sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*"))
    if not ports:
        raise OSError("No Arduino serial port (/dev/ttyACM* or /dev/ttyUSB*); pass --serial PORT")
    return ports[0]


# ----- links -------------------------------------------------------------------
class FakeArduino:
    """Behaves like CardMotors.ino v9 (replies, timing, interlocks, kill switch) without hardware.

    Motor 0 table and 1 flip are continuous, 2 is the positional align arm.
    press_kill(True/False) simulates the kill switch.
    """

    def __init__(self, motor_count: int = 3, clock: Callable[[], float] = time.monotonic,
                 deg_per_s: float = 13.0, home_deg: int = 180, hold_deg: int = 25,
                 speeds: dict[int, tuple[float, float]] | None = None):
        self.clock = clock
        self.count = motor_count
        self.deg_per_s = deg_per_s
        self.speeds = speeds or {}  # motor -> (forward, reverse) deg/s; default deg_per_s both ways
        self.home_deg, self.hold_deg = home_deg, hold_deg
        self.out: deque[str] = deque()
        self.turns: list[dict | None] = [None] * motor_count
        self.angles = [0.0] * motor_count  # continuous: simulated shaft angle, for display/tests
        self.arm_angle, self.arm_known, self.arm_attached = float(home_deg), False, False
        self.kill_pressed, self.latched, self.kill_clear_since = False, False, clock()
        self.pins = list(DEFAULT_PINS[:motor_count])
        self.lock = threading.RLock()  # the simulated camera reads angles from another thread
        self.heartbeat_on, self.last_host = False, clock()

    # ----- protocol ------------------------------------------------------------------
    def send(self, line: str) -> None:
        with self.lock:
            self._advance(self.clock())
            self._send(line)
            self.last_host = self.clock()

    def _nak(self, turn_id, reason: str) -> None:
        self.out.append(f"NAK {turn_id} {reason}")

    def _send(self, line: str) -> None:
        now = self.clock()
        parts = line.split()
        if not parts:
            return
        name = parts[0]
        if name == "PING":
            self.out.append(f"{READY} {self.count} ESTOP {int(self.latched)}")
        elif name in ("TURN", "MOVE"):
            try:
                turn_id, motor, a, b = (int(p) for p in parts[1:])
            except ValueError:
                self._nak(parts[1] if len(parts) > 1 and parts[1].isdigit() else 0, "ARGS")
                return
            self._begin(name, turn_id, motor, a, b, now)
        elif name == "STOP":
            stopped = False
            for motor, turn in enumerate(self.turns):
                if turn is not None and turn["stop"] is None and (len(parts) == 1 or str(turn["id"]) == parts[1]):
                    self._stop(motor, now)
                    stopped = True
            if len(parts) == 2 and not stopped:
                self._nak(parts[1], "NOT_RUNNING")
        elif name == "HB":
            self.heartbeat_on = True
        elif name == "ESTOP":
            self._kill(now)
        elif name == "LEVEL":
            self.out.append(f"LEVEL {int(self.flip_level)}")
        elif name == "SW":
            self.out.append(f"SW {int(self.flip_level)} {int(self._flip_switch(FLIP_OUT_DIR))}")
        elif name == "PINS":
            if len(parts) > 1:
                try:
                    pins = check_pins(parts[1:], self.count)
                except CommandError:
                    self.out.append("PINS ERR ARGS")
                    return
                if any(turn is not None for turn in self.turns):
                    self.out.append("PINS ERR BUSY")
                    return
                self.pins = pins
                self.arm_attached, self.arm_known = False, False
            self.out.append("PINS " + " ".join(map(str, self.pins)))
        elif name == "RESET":
            if self.kill_pressed or now - self.kill_clear_since < 0.1:
                self._nak(0, "ESTOP_ACTIVE")
            else:
                self.latched = False
                self.out.append("ESTOP 0")
        else:
            self.out.append("ERR_UNKNOWN")

    def _flip_switch(self, direction: int) -> bool:
        """The end switch a flip in `direction` runs to is pressed (plate within 1 deg of it)."""
        if self.count <= FLIP_INDEX:
            return False
        end = FLIP_SWITCH_DEG if direction == FLIP_OUT_DIR else 0.0
        return abs(self.angles[FLIP_INDEX] - end) <= 1.0

    @property
    def flip_level(self) -> bool:
        """The flat end switch is pressed (firmware LEVEL / table interlock)."""
        return self.count <= FLIP_INDEX or self._flip_switch(-FLIP_OUT_DIR)

    def _arm_holds(self) -> bool:
        return (self.arm_known and self.arm_angle == self.hold_deg and self.turns[ARM_INDEX] is None
                and self.arm_attached)

    def _arm_up(self) -> bool:
        return self.turns[ARM_INDEX] is None and self.arm_known and self.arm_angle == self.home_deg

    def _begin(self, name: str, turn_id: int, motor: int, a: int, b: int, now: float) -> None:
        positional = motor == ARM_INDEX
        if name == "TURN" and (a not in (1, -1) or not 50 <= b <= 60000):
            return self._nak(turn_id, "ARGS")
        if name == "MOVE" and (not 0 <= a <= 180 or not 5 <= b <= 100):
            return self._nak(turn_id, "ARGS")
        if not 1 <= turn_id <= 65535 or not 0 <= motor < self.count:
            return self._nak(turn_id, "ARGS")
        if self.latched:
            return self._nak(turn_id, "ESTOP")
        if self.turns[motor] is not None:
            return self._nak(turn_id, "BUSY")
        if positional != (name == "MOVE"):
            return self._nak(turn_id, "TYPE")
        if name == "TURN":
            if motor == FLIP_INDEX and not self._arm_holds():
                return self._nak(turn_id, "NOT_HELD")
            if motor == TABLE_INDEX and not self._arm_up():
                return self._nak(turn_id, "NOT_RELEASED")
            if motor == FLIP_INDEX and b > FLIP_MAX_MS:
                return self._nak(turn_id, "ARGS")
            if motor == FLIP_INDEX and self._flip_switch(a):
                return self._nak(turn_id, "AT_SWITCH")
            self.turns[motor] = {"id": turn_id, "kind": "turn", "dir": a, "limit": b / 1000,
                                 "start": now, "stop": None, "host": False, "lost": False}
        else:
            if self.turns[TABLE_INDEX] is not None or self.turns[FLIP_INDEX] is not None:
                return self._nak(turn_id, "ARM_BUSY")
            homing = 0.0
            if not self.arm_attached:
                if not self.arm_known:
                    self.arm_angle = float(self.home_deg)
                self.arm_attached, self.arm_known, homing = True, True, ARM_HOME_MS / 1000
            self.turns[motor] = {"id": turn_id, "kind": "move", "target": a, "step": b / 1000,
                                 "start": now, "from": self.arm_angle, "homing": homing,
                                 "stop": None, "host": False, "lost": False}
        self.out.append(f"ACK {turn_id}")

    def _arm_now(self, turn: dict, now: float) -> float:
        """Arm angle at `now` (whole 1-degree steps, like the firmware)."""
        moving_for = (min(now, turn["stop"]) if turn["stop"] is not None else now) - turn["start"] - turn["homing"]
        steps = int(max(0.0, moving_for) / turn["step"])
        distance = turn["target"] - turn["from"]
        return turn["from"] + max(-abs(distance), min(abs(distance), steps)) * (1 if distance >= 0 else -1)

    def _stop(self, motor: int, now: float) -> None:
        turn = self.turns[motor]
        turn["stop"], turn["host"] = now, True
        if turn["kind"] == "move":
            turn["held_at"] = self._arm_now(turn, now)
            if now - turn["start"] < turn["homing"]:
                turn["lost_position"] = True  # stopped while homing: the firmware forgets the angle

    def _kill(self, now: float) -> None:
        for motor, turn in enumerate(self.turns):
            if turn is None:
                continue
            if turn["kind"] == "turn":
                run_start = turn["start"] + ARM_MS / 1000
                run_ms = int(round(max(0.0, min(now, turn["stop"] or now) - run_start) * 1000))
                self.angles[motor] += turn["dir"] * self._speed(motor, turn["dir"]) * run_ms / 1000
                self.out.append(f"DONE {turn['id']} {motor} ESTOP {run_ms}")
            else:
                self.arm_angle = self._arm_now(turn, now)
                self.out.append(f"DONE {turn['id']} {motor} ESTOP "
                                f"{int(round((now - turn['start']) * 1000))} {int(self.arm_angle)}")
            self.turns[motor] = None
        self.arm_attached, self.arm_known = False, False
        if not self.latched:
            self.latched = True
            self.out.append("ESTOP 1")

    def reboot(self) -> None:
        """Simulate a board reset (brown-out, port reopen): motions vanish, the arm is unknown,
        and a software ESTOP is cleared (firmware KILL_SWITCH = false); a pressed switch still latches."""
        with self.lock:
            self.turns = [None] * self.count
            self.arm_attached, self.arm_known = False, False
            self.heartbeat_on = False
            self.latched = self.kill_pressed
            self.out.append(f"{BOOT} {self.count} ESTOP {int(self.latched)}")

    def press_kill(self, pressed: bool) -> None:
        with self.lock:
            now = self.clock()
            self._advance(now)
            self.kill_pressed = pressed
            if pressed:
                self._kill(now)
            else:
                self.kill_clear_since = now

    def _advance(self, now: float) -> None:
        if self.kill_pressed:
            self.kill_clear_since = now
        if self.heartbeat_on and now - self.last_host >= HOST_TIMEOUT_S:
            silent_since = self.last_host + HOST_TIMEOUT_S
            for motor, turn in enumerate(self.turns):
                if turn is not None and turn["stop"] is None:
                    self._stop(motor, max(turn["start"], silent_since))
                    turn["lost"] = True
            self.heartbeat_on = False
        for motor, turn in enumerate(self.turns):
            if turn is None:
                continue
            if turn["kind"] == "move":
                if turn["stop"] is None:
                    if self._arm_now(turn, now) == turn["target"]:
                        steps = abs(turn["target"] - turn["from"])
                        turn["stop"] = turn["start"] + turn["homing"] + steps * turn["step"]
                        turn["held_at"] = turn["target"]
                    else:
                        continue
                if now >= turn["stop"] + ARM_SETTLE_MS / 1000:
                    self.arm_angle = float(turn["held_at"])
                    if turn.get("lost_position"):
                        self.arm_known = False
                    if self.arm_angle == self.home_deg:
                        self.arm_attached = False
                    run_ms = int(round((turn["stop"] + ARM_SETTLE_MS / 1000 - turn["start"]) * 1000))
                    outcome = "HOST_LOST" if turn["lost"] else "STOPPED" if turn["host"] else "REACHED"
                    self.out.append(f"DONE {turn['id']} {motor} {outcome} {run_ms} {int(self.arm_angle)}")
                    self.turns[motor] = None
                continue
            run_start = turn["start"] + ARM_MS / 1000
            if motor == FLIP_INDEX and turn["stop"] is None:
                # end switch: the firmware stops at once (no ramp) when the plate reaches it
                end = FLIP_SWITCH_DEG if turn["dir"] == FLIP_OUT_DIR else 0.0
                reach = run_start + max(0.0, (end - self.angles[motor]) * turn["dir"]) / self._speed(motor, turn["dir"])
                if reach <= run_start + turn["limit"] and now >= reach:
                    turn["stop"], turn["switch"] = reach, True
            if turn["stop"] is None and now - run_start >= turn["limit"]:
                turn["stop"] = run_start + turn["limit"]
            if turn.get("switch"):
                if now >= turn["stop"] + SETTLE_MS / 1000:
                    run_ms = int(round(max(0.0, turn["stop"] - run_start) * 1000))
                    self.angles[motor] = FLIP_SWITCH_DEG if turn["dir"] == FLIP_OUT_DIR else 0.0
                    self.out.append(f"DONE {turn['id']} {motor} REACHED {run_ms}")
                    self.turns[motor] = None
                continue
            if turn["stop"] is not None:
                brake_start = max(turn["stop"], run_start)
                if now >= brake_start + (RAMP_MS + SETTLE_MS) / 1000:
                    run_ms = int(round(max(0.0, brake_start - run_start) * 1000))
                    self.angles[motor] += turn["dir"] * self._speed(motor, turn["dir"]) * (
                        run_ms / 1000 + (RAMP_MS / 2000 if run_ms else 0))
                    outcome = "HOST_LOST" if turn["lost"] else "STOPPED" if turn["host"] else "TIMEOUT"
                    self.out.append(f"DONE {turn['id']} {motor} {outcome} {run_ms}")
                    self.turns[motor] = None

    def angle_now(self, motor: int) -> float:
        """Simulated shaft angle including a turn in progress (ramps approximated as half speed)."""
        with self.lock:
            now = self.clock()
            self._advance(now)
            if motor == ARM_INDEX:
                turn = self.turns[motor]
                return self._arm_now(turn, now) if turn is not None and turn["stop"] is None else \
                    (turn["held_at"] if turn is not None else self.arm_angle)
            angle, turn = self.angles[motor], self.turns[motor]
            if turn is None:
                return angle
            run_start = turn["start"] + ARM_MS / 1000
            brake = turn["stop"] if turn["stop"] is not None else now
            running = max(0.0, min(now, brake) - run_start)
            braking = max(0.0, min(now - brake, RAMP_MS / 1000)) if turn["stop"] is not None else 0.0
            if turn.get("switch"):
                braking = 0.0  # stopped at the end switch without a ramp
            return angle + turn["dir"] * self._speed(motor, turn["dir"]) * (running + braking / 2)

    def _speed(self, motor: int, direction: int) -> float:
        forward, reverse = self.speeds.get(motor, (self.deg_per_s, self.deg_per_s))
        return forward if direction > 0 else reverse

    def poll(self) -> list[str]:
        with self.lock:
            self._advance(self.clock())
            lines = list(self.out)
            self.out.clear()
            return lines

    def close(self) -> None:
        pass

    def describe(self) -> str:
        return "simulation"

    @property
    def estop_at_start(self) -> bool:
        return self.latched


class SerialLink:
    """Non-blocking line link to the real Arduino with the READY9 handshake.

    Pulling the USB cable is a normal way to stop the rig, so a lost port is not fatal: the link
    reports "LINK 0", drops what is sent meanwhile, reopens the port about once a second (any
    Arduino port when find is given) and reports "LINK 1 ESTOP <0|1>" after a fresh handshake.
    """

    RETRY_S = 1.0
    HANDSHAKE_S = 6.0
    BOOT_QUIET_S = 2.0

    def __init__(self, port: str, baud: int = 115200, *, handshake_seconds: float = 6.0,
                 find: Callable[[], str] | None = None, serial_module=None):
        if serial_module is None:
            import serial as serial_module  # pyserial; Raspberry Pi OS: sudo apt install python3-serial
        self.serial = serial_module
        self.name, self.baud, self.find = port, baud, find
        self.port = None
        self.buffer = ""
        self.estop_at_start = True
        self.state = "lost"            # lost -> handshake -> connected
        self.error: str | None = None  # why the last reconnect attempt failed
        self.next_try = 0.0
        self.deadline = self.next_ping = 0.0
        self.events: list[str] = []
        # The first connection is waited for: a missing or wrong board is an error at start.
        self._open(self.name)
        self.deadline = time.monotonic() + handshake_seconds
        while self.state == "handshake":
            self.events.clear()
            self._handshake(time.monotonic())
            if self.state == "lost":
                raise OSError(self.error)
            time.sleep(0.02)
        self.events.clear()

    @property
    def connected(self) -> bool:
        return self.state == "connected"

    def _open(self, port: str) -> None:
        # Linux lets a second process open the same tty (and reset the board via DTR): refuse that.
        # Windows ports are exclusive already, and pyserial's flag is POSIX-only.
        extra = {"exclusive": True} if os.name == "posix" else {}
        self.port = self.serial.Serial(port, self.baud, timeout=0, write_timeout=1, **extra)
        self.name, self.buffer = port, ""
        self.state = "handshake"
        self.deadline = time.monotonic() + self.HANDSHAKE_S
        # Opening the port resets the board. Old Nano/CH340 bootloaders stay in the bootloader
        # while bytes arrive, so an early PING keeps the sketch from ever starting: wait for
        # BOOT9 or this long before the first PING.
        self.next_ping = time.monotonic() + self.BOOT_QUIET_S

    def _lose(self, why: str) -> None:
        was_connected = self.state == "connected"
        try:
            if self.port is not None:
                self.port.close()
        except Exception:
            pass
        self.port, self.state, self.error = None, "lost", why
        self.next_try = time.monotonic() + self.RETRY_S
        if was_connected:
            self.events.append("LINK 0")

    def _handshake(self, now: float) -> None:
        for line in self._read():
            if line.startswith(BOOT):
                self.next_ping = now  # the sketch is running: no bootloader left to disturb
            if line.startswith(READY):
                self.estop_at_start = line.split()[-1] == "1"
                self.state, self.error = "connected", None
                self._write("STOP")
                self.events.append(f"LINK 1 ESTOP {int(self.estop_at_start)}")
                return
            if line.startswith("READY"):
                return self._lose(f"{self.name} runs an older sketch ({line.split()[0]}); upload arduino/CardMotors")
        if now >= self.next_ping:  # ping until the sketch answers
            self.next_ping = now + 0.5
            self._write("PING")
        if self.state == "handshake" and now > self.deadline:
            self._lose(f"No {READY} from {self.name}; is arduino/CardMotors uploaded?")

    def _write(self, line: str) -> None:
        if self.port is None:
            return
        try:
            self.port.write((line + "\n").encode("ascii"))
        except (OSError, self.serial.SerialException) as error:
            self._lose(f"Arduino USB lost ({error})")

    def _read(self) -> list[str]:
        if self.port is None:
            return []
        try:
            waiting = self.port.in_waiting
            if waiting:
                self.buffer += self.port.read(waiting).decode("ascii", errors="replace")
        except (OSError, self.serial.SerialException) as error:
            self._lose(f"Arduino USB lost ({error})")
            return []
        lines = self.buffer.split("\n")
        self.buffer = lines.pop()
        return [line.strip() for line in lines if line.strip()]

    def send(self, line: str) -> None:
        if self.state == "connected":  # unplugged: nothing to send to (MotorBus refuses motions)
            self._write(line)

    def poll(self) -> list[str]:
        now = time.monotonic()
        lines: list[str] = []
        if self.state == "connected":
            lines = self._read()
        elif self.state == "handshake":
            self._handshake(now)
        elif now >= self.next_try:
            self.next_try = now + self.RETRY_S
            try:
                self._open(self.find() if self.find else self.name)
            except (OSError, ValueError, self.serial.SerialException) as error:
                self.error = f"Arduino not found ({error})"
        events, self.events = self.events, []
        return events + lines

    def close(self) -> None:
        try:
            self.send("STOP")
        finally:
            if self.port is not None:
                self.port.close()

    def describe(self) -> str:
        return f"serial {self.name}"


# ----- bus ---------------------------------------------------------------------
class MotorBus:
    """Turns named motor requests into protocol lines and serial lines into events."""

    def __init__(self, link, cfg: dict, clock: Callable[[], float] = time.monotonic):
        self.link, self.cfg, self.clock = link, cfg, clock
        self.motors = cfg["motors"]
        self.by_index = {motor["index"]: name for name, motor in self.motors.items()}
        self.next_id = 0
        self.turns: dict[int, dict] = {}  # id -> motion in flight
        self.last: dict[str, dict] = {}   # motor -> last finished motion
        self.estop = bool(getattr(link, "estop_at_start", False))
        self.arm_angle: dict[str, int | None] = {n: None for n, m in self.motors.items() if m["type"] == "positional"}
        self.last_heartbeat = float("-inf")
        self.pins: list[int] | None = None  # as the Arduino reports them (PINS)
        self.pins_set = False

    def connected(self) -> bool:
        return bool(getattr(self.link, "connected", True))

    def arm_unknown(self) -> list[str]:
        """Positional motors whose angle is unknown (server start, Arduino reset, kill, lost DONE)."""
        return [name for name, angle in self.arm_angle.items() if angle is None]

    def active(self, motor: str) -> dict | None:
        return next((t for t in self.turns.values() if t["motor"] == motor), None)

    def _check(self, motor: str, kind: str) -> dict:
        if motor not in self.motors:
            raise CommandError(f"unknown motor {motor!r}; known: {', '.join(self.motors)}")
        spec = self.motors[motor]
        if spec["type"] != kind:
            raise CommandError(f"{motor} is a {spec['type']} servo: use "
                               f"{'move' if spec['type'] == 'positional' else 'turn'}")
        if not self.connected():
            raise CommandError(UNPLUGGED)
        if self.estop:
            raise CommandError("kill switch / ESTOP is active: release it and press reset")
        if self.active(motor) is not None:
            raise CommandError(f"motor {motor} is busy")
        return spec

    def _start(self, motor: str, line: str, record: dict) -> dict:
        self.next_id = self.next_id % 65535 + 1
        turn = {"id": self.next_id, "motor": motor, "sent": self.clock(), "acked": False, **record}
        self.turns[turn["id"]] = turn
        self.link.send(line.format(id=turn["id"]))
        return turn

    def turn(self, motor: str, direction: int, *, degrees: float | None = None, ms: float | None = None,
             limit_factor: float = 1.0, source: str = "manual", stop: str = "time") -> dict:
        spec = self._check(motor, "continuous")
        if spec["index"] == TABLE_INDEX and self.arm_unknown():
            raise CommandError(ARM_UNKNOWN)
        if direction not in DIRECTIONS:
            raise CommandError("dir must be 1 or -1")
        if (degrees is None) == (ms is None):
            raise CommandError("give exactly one of deg or ms")
        if degrees is not None:
            if not 0 < degrees <= 3600:
                raise CommandError("deg must be in (0, 3600]")
            nominal = degrees / 360.0 * spec["ms_per_rev"][DIRECTIONS[direction]]
        else:
            nominal = float(ms)
            if not math.isfinite(nominal):
                raise CommandError("ms must be a finite number")
        if not limit_factor >= 1.0 or not math.isfinite(limit_factor):
            raise CommandError("limit_factor must be >= 1")
        if spec["index"] == FLIP_INDEX and degrees is not None:
            # the end switch stops a flip; the calibrated time is only its cap, so leave headroom
            limit_factor = max(limit_factor, FLIP_SWITCH_HEADROOM)
        limit = int(round(nominal * limit_factor))
        if stop == "vision" and degrees is not None:
            # the camera stops it ("turn until the target"); the time cap is only the safety
            limit = min(limit, self.cfg["max_turn_ms"])
        if not self.cfg["min_turn_ms"] <= limit <= self.cfg["max_turn_ms"]:
            raise CommandError(f"turn time {limit} ms is outside "
                               f"{self.cfg['min_turn_ms']}..{self.cfg['max_turn_ms']} ms")
        if spec["index"] == FLIP_INDEX and limit > FLIP_MAX_MS:
            raise CommandError(f"flip turns are capped at {FLIP_MAX_MS} ms (firmware); asked {limit} ms")
        turn = self._start(motor, f"TURN {{id}} {spec['index']} {direction} {limit}",
                           {"kind": "turn", "dir": direction, "deg": degrees, "nominal_ms": int(round(nominal)),
                            "limit_ms": limit, "deadline_ms": limit + ARM_MS + RAMP_MS + SETTLE_MS,
                            "source": source, "stop": stop})
        return {key: turn[key] for key in ("id", "motor", "dir", "deg", "nominal_ms", "limit_ms", "stop")}

    def move(self, motor: str, target: int | str, *, step_ms: int | None = None, source: str = "manual") -> dict:
        spec = self._check(motor, "positional")
        if isinstance(target, str) and not target.lstrip("-").isdigit():
            if target not in spec["positions"]:
                raise CommandError(f"{motor} positions: {', '.join(spec['positions'])} or 0..180")
            angle = spec["positions"][target]
        else:
            angle = int(target)
        if not 0 <= angle <= 180:
            raise CommandError("angle must be 0..180")
        step = int(step_ms or spec["step_ms"])
        if not 5 <= step <= 100:
            raise CommandError("step_ms must be 5..100")
        start = self.arm_angle.get(motor)
        # unknown (boot, kill, a stopped move): it may home to 180 first or step on from where it
        # stopped, so budget the longer of the two
        distance = abs(angle - start) if start is not None else max(angle, 180 - angle)
        nominal = ARM_HOME_MS + distance * step + ARM_SETTLE_MS
        turn = self._start(motor, f"MOVE {{id}} {spec['index']} {angle} {step}",
                           {"kind": "move", "angle": angle, "nominal_ms": nominal, "limit_ms": nominal,
                            "deadline_ms": nominal, "source": source, "stop": "position", "dir": 0, "deg": None})
        return {"id": turn["id"], "motor": motor, "angle": angle, "nominal_ms": nominal, "stop": "position"}

    def stop(self, turn_id: int | None = None) -> None:
        if turn_id is None:
            self.link.send("STOP")
        elif turn_id in self.turns:
            self.link.send(f"STOP {turn_id}")
        else:
            raise CommandError(f"turn {turn_id} is not running")

    def kill(self) -> None:
        self.link.send("ESTOP")

    def reset(self) -> None:
        self.link.send("RESET")

    def set_pins(self, pins) -> None:
        """Change the servo signal pins (the Arduino keeps them in EEPROM)."""
        values = check_pins(pins, len(self.motors))
        busy = [name for name in self.motors if self.active(name) is not None]
        if busy:
            raise CommandError(f"wait until motors stop: {', '.join(busy)}")
        self.pins_set = True  # the firmware forgets the arm position on every successful set
        self.link.send("PINS " + " ".join(map(str, values)))

    def level(self) -> None:
        """Ask whether the flip plate sits on its flat end switch (reply: LEVEL 0|1)."""
        self.link.send("LEVEL")

    def switches(self) -> None:
        """Ask for both flip end switches as read now (reply: SW <flat> <flipped>)."""
        self.link.send("SW")

    def _fail(self, turn: dict, reason: str) -> dict:
        self.turns.pop(turn["id"], None)
        self.last[turn["motor"]] = {"id": turn["id"], "result": "failed", "reason": reason}
        event = {"event": "failed", "id": turn["id"], "motor": turn["motor"], "reason": reason,
                 "source": turn["source"]}
        if reason.startswith("arduino_"):
            event["detail"] = NAK_TEXT.get(reason[len("arduino_"):], reason)
        return event

    def heartbeat(self) -> None:
        """Tell the firmware the host is alive; it stops every motion after HOST_TIMEOUT_S of silence."""
        now = self.clock()
        if now - self.last_heartbeat >= HEARTBEAT_S:
            self.last_heartbeat = now
            self.link.send("HB")

    def poll(self) -> list[dict]:
        self.heartbeat()
        events = []
        for line in self.link.poll():
            parts = line.split()
            kind = parts[0]
            if kind == "ACK" and len(parts) == 2 and parts[1].isdigit() and int(parts[1]) in self.turns:
                turn = self.turns[int(parts[1])]
                turn["acked"] = True
                events.append({"event": "ack", "id": turn["id"], "motor": turn["motor"], "source": turn["source"]})
            elif kind == "NAK" and len(parts) == 3:
                if parts[2] == "NOT_RUNNING":
                    continue  # a STOP raced with the time limit; DONE follows or already came
                if parts[2] == "ESTOP_ACTIVE":
                    events.append({"event": "reset_refused", "detail": "release the kill switch first"})
                    continue
                if parts[2] == "ESTOP" and not self.estop:
                    # the "ESTOP 1" line was lost: the refusal still tells us the latch is on
                    self.estop = True
                    events.append({"event": "estop", "on": True})
                turn_id = int(parts[1]) if parts[1].isdigit() else 0
                turn = self.turns.get(turn_id) or next(
                    (t for t in sorted(self.turns.values(), key=lambda t: t["sent"]) if not t["acked"]), None)
                if turn is not None:
                    events.append(self._fail(turn, f"arduino_{parts[2].lower()}"))
            elif kind == "DONE" and len(parts) in (5, 6) and parts[1].isdigit() and int(parts[1]) in self.turns:
                turn = self.turns.pop(int(parts[1]))
                run_ms = int(parts[4]) if parts[4].isdigit() else -1
                done = {"event": "done", "id": turn["id"], "motor": turn["motor"], "dir": turn["dir"],
                        "outcome": parts[3], "run_ms": run_ms, "nominal_ms": turn["nominal_ms"],
                        "source": turn["source"]}
                if len(parts) == 6 and parts[5].isdigit():
                    done["angle"] = int(parts[5])
                    # a stopped move (above all one stopped while homing) leaves the arm unsure
                    self.arm_angle[turn["motor"]] = int(parts[5]) if parts[3] == "REACHED" else None
                self.last[turn["motor"]] = {"id": turn["id"], "result": parts[3].lower(), "run_ms": run_ms,
                                            **({"angle": done["angle"]} if "angle" in done else {})}
                events.append(done)
            elif kind == "ESTOP" and len(parts) == 2 and parts[1] in ("0", "1"):
                self.estop = parts[1] == "1"
                if self.estop:
                    for name in self.arm_angle:
                        self.arm_angle[name] = None  # the arm went limp
                events.append({"event": "estop", "on": self.estop})
            elif kind == "LEVEL" and len(parts) == 2 and parts[1] in ("0", "1"):
                events.append({"event": "level", "on": parts[1] == "1"})
            elif kind == "SW" and len(parts) == 3 and {parts[1], parts[2]} <= {"0", "1"}:
                events.append({"event": "switches", "flat": parts[1] == "1", "flipped": parts[2] == "1"})
            elif kind == "PINS" and len(parts) >= 2:
                if parts[1] == "ERR":
                    self.pins_set = False
                    events.append({"event": "pins_refused", "reason": parts[2] if len(parts) > 2 else "?"})
                elif all(part.isdigit() for part in parts[1:]):
                    self.pins = [int(p) for p in parts[1:]]
                    if self.pins_set:  # the answer to a set, not to a query
                        self.pins_set = False
                        for name in self.arm_angle:
                            self.arm_angle[name] = None
                    events.append({"event": "pins", "pins": self.by_name_pins()})
            elif kind == BOOT:
                events.extend(self._rebooted(len(parts) == 4 and parts[3] == "1"))
            elif kind == "LINK" and line == "LINK 0":
                events.extend(self._fail(turn, "arduino_unplugged") for turn in list(self.turns.values()))
                for name in self.arm_angle:
                    self.arm_angle[name] = None
                events.append({"event": "arduino", "connected": False, "detail": UNPLUGGED})
            elif kind == "LINK" and len(parts) == 4:
                # plugged back in: the board restarted, exactly like a reset
                events.extend(self._rebooted(parts[3] == "1"))
                events.append({"event": "arduino", "connected": True, "port": self.link.describe()})
                self.link.send("PINS")
            elif kind.startswith("READY"):
                continue
            else:
                events.append({"event": "serial", "line": line})
        now = self.clock()
        for turn in list(self.turns.values()):
            if not turn["acked"] and now - turn["sent"] > self.cfg["ack_timeout_seconds"]:
                self.link.send(f"STOP {turn['id']}")
                events.append(self._fail(turn, "no_ack"))
            elif turn["acked"] and now - turn["sent"] > turn["deadline_ms"] / 1000 + 2:
                # A lost DONE: make sure the motor really stops, and forget an arm angle we no longer know.
                self.link.send(f"STOP {turn['id']}")
                if turn["motor"] in self.arm_angle:
                    self.arm_angle[turn["motor"]] = None
                events.append(self._fail(turn, "no_done"))
        return events

    def _rebooted(self, estop: bool) -> list[dict]:
        """The Arduino restarted: every motion in flight is gone and the arm position is unknown."""
        events = [self._fail(turn, "arduino_reboot") for turn in list(self.turns.values())]
        for name in self.arm_angle:
            self.arm_angle[name] = None
        self.estop = estop
        events.append({"event": "reboot", "estop": estop,
                       "detail": "Arduino restarted; move the arm home before turning the table"})
        return events

    def by_name_pins(self) -> dict[str, int] | None:
        if self.pins is None:
            return None
        return {name: self.pins[motor["index"]] for name, motor in self.motors.items()
                if motor["index"] < len(self.pins)}

    def status(self) -> list[dict]:
        rows = []
        for name, motor in sorted(self.motors.items(), key=lambda item: item[1]["index"]):
            turn = self.active(name)
            row = {"name": name, "label": motor.get("label", name), "index": motor["index"], "type": motor["type"],
                   "busy": turn is not None, "turn_id": turn["id"] if turn else None,
                   "source": turn["source"] if turn else None,
                   "stop": turn["stop"] if turn else None, "last": self.last.get(name),
                   "pin": (self.by_name_pins() or {}).get(name)}
            if motor["type"] == "continuous":
                row["ms_per_rev"] = motor["ms_per_rev"]
            else:
                row.update(positions=motor["positions"], angle=self.arm_angle.get(name), step_ms=motor["step_ms"])
            rows.append(row)
        return rows


# ----- TCP server ----------------------------------------------------------------
class CommandServer:
    """Line-JSON server around a MotorBus; single-threaded, call poll() in a loop."""

    def __init__(self, bus: MotorBus, host: str = "127.0.0.1", port: int = 8765,
                 log: Callable[[dict], None] | None = None, config_path: str | Path | None = None):
        self.bus = bus
        self.config_path = Path(config_path) if config_path else None  # None: calibration not saved
        self.auto = False
        self.vision_client: socket.socket | None = None  # live_preview.py --motors, if running
        self.vision_seen = 0.0  # bus clock of the last line from the vision client
        self.vision_motors: list[str] = []               # motors it can stop by camera
        self.vision_name = ""
        self.shutdown_requested = False
        self.log = log or (lambda event: None)
        self.selector = selectors.DefaultSelector()
        self.listener = socket.create_server((host, port))
        self.listener.setblocking(False)
        self.port = self.listener.getsockname()[1]
        self.selector.register(self.listener, selectors.EVENT_READ)
        self.clients: dict[socket.socket, str] = {}
        bus.link.send("PINS")  # learn the servo pins; the answer arrives as a "pins" event

    def poll(self, timeout: float = 0.01) -> None:
        for key, _ in self.selector.select(timeout):
            if key.fileobj is self.listener:
                try:
                    client, _ = self.listener.accept()
                except OSError:  # a client that gave up before we got to it
                    continue
                client.setblocking(False)
                self.clients[client] = ""
                self.selector.register(client, selectors.EVENT_READ)
                continue
            client = key.fileobj
            try:
                data = client.recv(4096)
            except (ConnectionError, OSError):
                data = b""
            if not data:
                self._drop(client)
                continue
            self.clients[client] += data.decode("utf-8", errors="replace")
            *lines, self.clients[client] = self.clients[client].split("\n")
            for line in lines:
                if line.strip():
                    if client is self.vision_client:
                        self.vision_seen = self.bus.clock()
                    self._send(client, self.handle(line, client))
        self._check_vision_watch()
        for event in self.bus.poll():
            self.broadcast(event)
            if ((event.get("event") == "estop" and event["on"]) or event.get("event") in ("reboot", "arduino")
                    or (event.get("event") == "done" and event.get("outcome") == "HOST_LOST")):
                # the mechanism may be stopped half way: the operator must look before auto resumes
                self._set_auto(False)

    def handle(self, line: str, client: socket.socket | None = None) -> dict:
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise CommandError("request must be a JSON object")
        except ValueError as error:
            return {"reply": True, "ok": False, "error": f"bad request: {error}"}
        reply = {"reply": True, "req": request.get("req")}
        try:
            reply.update(ok=True, **self._dispatch(request, client))
        except OSError as error:
            reply.update(ok=False, error=f"serial: {error}")
        except (ValueError, KeyError, TypeError, OverflowError) as error:  # CommandError is a ValueError
            reply.update(ok=False, error=str(error) or type(error).__name__)
        return reply

    def _check_source(self, request: dict, client: socket.socket | None) -> str:
        source = request.get("source", "manual")
        if source not in ("manual", "auto"):
            raise CommandError("source must be manual or auto")
        if source == "manual" and self.auto:
            raise CommandError("auto mode is on; turn it off for manual moves")
        if source == "auto":
            if not self.auto:
                raise CommandError("auto mode is off")
            if client is not None and client is not self.vision_client:
                raise CommandError("only the camera process (vision client) sends auto moves")
        return source

    def _dispatch(self, request: dict, client: socket.socket | None = None) -> dict:
        command = request.get("cmd")
        if command == "watching":  # the camera process is alive and processing frames
            return {}
        if command == "status":
            return {"motors": self.bus.status(), "auto": self.auto, "link": self.bus.link.describe(),
                    "arduino_connected": self.bus.connected(),
                    "estop": self.bus.estop,
                    "vision": self.vision_motors, "vision_name": self.vision_name}
        if command == "turn":
            source = self._check_source(request, client)
            stop = request.get("stop", "time")
            if stop not in ("time", "vision"):
                raise CommandError("stop must be time or vision")
            limit_factor = float(request.get("limit_factor", 1.0))
            if stop == "vision":
                if request.get("deg") is None:
                    raise CommandError("a camera-stopped turn needs deg")
                if request["motor"] not in self.vision_motors:
                    raise CommandError(f"no camera tracking for {request['motor']}: start the camera preview "
                                       "with motors (live_preview.py --motors)")
                # headroom so the camera, not the timer, ends the turn; the timer is the safety net
                limit_factor = max(limit_factor, VISION_LIMIT_FACTOR)
            started = self.bus.turn(request["motor"], int(request["dir"]),
                                    degrees=request.get("deg"), ms=request.get("ms"),
                                    limit_factor=limit_factor, source=source, stop=stop)
            self.broadcast({"event": "turn", **started, "source": source})
            return {"turn": started}
        if command == "move":
            source = self._check_source(request, client)
            started = self.bus.move(request["motor"], request.get("pos", request.get("angle")),
                                    step_ms=request.get("step_ms"), source=source)
            self.broadcast({"event": "turn", **started, "source": source})
            return {"turn": started}
        if command == "estop":  # software kill: latched in the Arduino like the switch
            self.bus.kill()
            self._set_auto(False)
            return {}
        if command == "reset":
            self.bus.reset()
            return {}
        if command == "switches":
            self.bus.switches()
            return {}
        if command == "level":
            self.bus.level()
            return {}
        if command == "pins":
            if "pins" not in request:
                self.bus.link.send("PINS")  # the answer comes as a "pins" event
                return {"pins": self.bus.by_name_pins()}
            if self.auto:
                raise CommandError("turn auto mode off first")
            pins = request["pins"]
            if isinstance(pins, dict):  # {"table": 8, ...}
                unknown = [name for name in pins if name not in self.bus.motors]
                if unknown or len(pins) != len(self.bus.motors):
                    raise CommandError(f"give a pin for each motor: {', '.join(self.bus.motors)}")
                pins = [pins[name] for name, _ in sorted(self.bus.motors.items(), key=lambda m: m[1]["index"])]
            self.bus.set_pins(pins)
            return {}
        if command == "stop":
            turn_id = request.get("id")
            if turn_id is None:
                self.bus.stop()
                self._set_auto(False)
            else:
                self.bus.stop(int(turn_id))
            return {}
        if command == "auto":
            if request["on"] and self.auto is False:
                busy = [row["name"] for row in self.bus.status() if row["busy"]]
                if busy:
                    raise CommandError(f"wait until motors stop: {', '.join(busy)}")
                if not self.bus.connected():
                    raise CommandError(UNPLUGGED)
                if self.bus.arm_unknown():
                    raise CommandError(ARM_UNKNOWN)
            self._set_auto(bool(request["on"]))
            return {"auto": self.auto}
        if command == "vision":  # sent by live_preview.py --motors on connect
            if request.get("on", True):
                motors = [str(m) for m in request.get("motors", [])]
                unknown = [m for m in motors if m not in self.bus.motors]
                if unknown:
                    raise CommandError(f"unknown motor(s) {unknown}")
                if self.vision_client is not None and self.vision_client is not client:
                    self._vision_gone("replaced")
                self.vision_client, self.vision_motors = client, motors
                self.vision_name = str(request.get("name", "camera"))
            elif client is self.vision_client:
                self._vision_gone("off")
                return {"vision": []}
            self.broadcast({"event": "vision", "motors": self.vision_motors, "name": self.vision_name})
            return {"vision": self.vision_motors}
        if command == "measured":  # camera result of a turn, relayed to the panel
            event = {"event": "measured"}
            for key in ("id", "motor", "target_deg", "rotated_deg", "stop_reason", "source"):
                if key in request:
                    event[key] = request[key]
            self.broadcast(event)
            return {}
        if command == "calibrate":
            return self._calibrate(request["motor"], int(request["dir"]), float(request["ms_per_rev"]))
        if command == "shutdown":  # ends motor_server.py; clients reconnect with --ensure-server
            self.bus.stop()
            self._set_auto(False)
            self.shutdown_requested = True
            return {}
        raise CommandError(f"unknown cmd {command!r}")

    def _calibrate(self, motor: str, direction: int, ms_per_rev: float) -> dict:
        if motor not in self.bus.motors:
            raise CommandError(f"unknown motor {motor!r}")
        if self.bus.motors[motor]["type"] != "continuous":
            raise CommandError(f"{motor} is positional: nothing to calibrate in ms per turn")
        if direction not in DIRECTIONS:
            raise CommandError("dir must be 1 or -1")
        if not 1000 <= ms_per_rev <= 600000:
            raise CommandError("ms_per_rev must be 1000..600000")
        key, value = DIRECTIONS[direction], int(round(ms_per_rev))
        self.bus.motors[motor]["ms_per_rev"][key] = value
        saved = False
        if self.config_path is not None:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            data["motors"][motor]["ms_per_rev"][key] = value
            temporary = self.config_path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
            temporary.replace(self.config_path)
            saved = True
        self.broadcast({"event": "calibrated", "motor": motor, "dir": direction, "ms_per_rev": value,
                        "saved": saved})
        return {"motors": self.bus.status(), "saved": saved}

    def _check_vision_watch(self) -> None:
        """A camera-stopped turn needs a camera process that is still processing frames. It says
        so with "watching" lines; when they stop (camera or vision stalled, process frozen) the
        turn is stopped here instead of running on to its time limit."""
        if self.vision_client is None:
            return
        now = self.bus.clock()
        for turn in list(self.bus.turns.values()):
            if (turn.get("stop") == "vision" and turn["motor"] in self.vision_motors
                    and not turn.get("watch_stopped")
                    and now - max(self.vision_seen, turn["sent"]) > VISION_SILENT_S):
                turn["watch_stopped"] = True
                try:
                    self.bus.stop(turn["id"])
                except (CommandError, OSError):
                    pass
                self.broadcast({"event": "vision_stalled", "id": turn["id"], "motor": turn["motor"],
                                "reason": "the camera process stopped reporting frames"})

    def _vision_gone(self, why: str) -> None:
        """The camera process left: stop its turns now instead of overshooting to the time limit."""
        self.vision_client, motors, self.vision_motors = None, self.vision_motors, []
        for turn in list(self.bus.turns.values()):
            if turn["stop"] == "vision" and turn["motor"] in motors:
                try:
                    self.bus.stop(turn["id"])
                except (CommandError, OSError):
                    pass
        self.broadcast({"event": "vision", "motors": [], "reason": why})
        # a restarted camera process must not pick the sequence up from "start" on its own
        self._set_auto(False)

    def _set_auto(self, on: bool) -> None:
        if self.auto != on:
            self.auto = on
            self.broadcast({"event": "auto", "on": on})

    def broadcast(self, event: dict) -> None:
        self.log(event)
        for client in list(self.clients):
            self._send(client, event)

    def _send(self, client: socket.socket, message: dict) -> None:
        try:
            client.sendall((json.dumps(message) + "\n").encode("utf-8"))
        except OSError:
            self._drop(client)

    def _drop(self, client: socket.socket) -> None:
        if client in self.clients:
            self.selector.unregister(client)
            del self.clients[client]
            client.close()
            if client is self.vision_client:
                self._vision_gone("disconnected")

    def close(self) -> None:
        for client in list(self.clients):
            self._drop(client)
        self.selector.close()
        self.listener.close()


# ----- client ------------------------------------------------------------------------
def check_server_kind(link: str, fake: bool, address: str) -> None:
    """Refuse a motor server of the other kind: a simulation must never drive the real board,
    and a real session must never silently run on a simulation."""
    simulated = link == "simulation"
    if fake and not simulated:
        raise OSError(f"the motor server on {address} drives real hardware ({link}), not a simulation; "
                      "stop it before starting a simulation")
    if not fake and simulated:
        raise OSError(f"the motor server on {address} is a simulation; "
                      "stop it before connecting the real Arduino")


def connect_verified(address: str, fake: bool | None, timeout: float = 3.0) -> tuple[socket.socket, list[str], str]:
    """A raw connection whose server kind was checked on this very connection (a check over a
    separate connection could meet a different server that took the port in between).
    Returns the socket, lines that arrived before the status reply, and a partial line."""
    sock = socket.create_connection(split_address(address), timeout=timeout)
    if fake is None:
        return sock, [], ""
    try:
        sock.sendall(b'{"cmd": "status", "req": "verify"}\n')
        buffer, early = "", []
        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"no status reply from the motor server on {address}")
            data = sock.recv(65536)
            if not data:
                raise ConnectionError(f"the motor server on {address} closed the connection")
            buffer += data.decode("utf-8", errors="replace")
            *lines, buffer = buffer.split("\n")
            for index, line in enumerate(lines):
                try:
                    message = json.loads(line) if line.strip() else None
                except ValueError:
                    message = None
                if isinstance(message, dict) and message.get("reply") and message.get("req") == "verify":
                    check_server_kind(str(message.get("link", "")), fake, address)
                    rest = [l for l in lines[index + 1:] if l.strip()]
                    return sock, early + rest, buffer
                if line.strip():
                    early.append(line)
    except BaseException:
        sock.close()
        raise


class MotorClient:
    """Blocking request/reply plus buffered events, for motorctl.py and live_preview.py.
    expect_fake=True/False checks the server kind on this connection before it is used."""

    def __init__(self, address: str = "127.0.0.1:8765", timeout: float = 3.0, expect_fake: bool | None = None):
        self.sock = socket.create_connection(split_address(address), timeout=timeout)
        self.sock.setblocking(False)
        self.timeout = timeout
        self.buffer = ""
        self.pending_events: deque[dict] = deque()
        self.req = 0
        if expect_fake is not None:
            try:
                status = self.request({"cmd": "status"})
                check_server_kind(str(status.get("link", "")), expect_fake, address)
            except BaseException:
                self.sock.close()
                raise

    def _read(self, wait: float) -> list[dict]:
        selector = selectors.DefaultSelector()
        selector.register(self.sock, selectors.EVENT_READ)
        try:
            if not selector.select(wait):
                return []
        finally:
            selector.close()
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("motor server closed the connection")
        self.buffer += data.decode("utf-8", errors="replace")
        *lines, self.buffer = self.buffer.split("\n")
        return [json.loads(line) for line in lines if line.strip()]

    def request(self, message: dict) -> dict:
        self.req += 1
        message = {**message, "req": self.req}
        self.sock.sendall((json.dumps(message) + "\n").encode("utf-8"))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            reply = None
            for item in self._read(max(0.0, deadline - time.monotonic())):
                if item.get("reply") and item.get("req") == self.req:
                    reply = item
                elif not item.get("reply"):
                    self.pending_events.append(item)
            if reply is not None:
                return reply
        raise TimeoutError("no reply from motor server")

    def events(self, wait: float = 0.0) -> list[dict]:
        found = list(self.pending_events)
        self.pending_events.clear()
        for item in self._read(wait if not found else 0.0):
            if not item.get("reply"):
                found.append(item)
        return found

    def close(self) -> None:
        self.sock.close()


def parse_text_command(line: str) -> dict:
    """Human syntax used by motorctl.py, .bat files, and the panel.

    status | stop [ID] | auto on|off | turn MOTOR DEG +|- | vturn MOTOR DEG +|- | run MOTOR MS +|-
    calibrate MOTOR +|- MS_PER_REV | shutdown | move MOTOR ANGLE|POSITION | estop | reset | level
    switches | sw            read both flip end switches (event "switches")
    pins [TABLE FLIP ARM]   show or set the servo signal pins (motor index order)
    vturn = turn stopped by the camera (needs live_preview.py --motors running)
    """
    words = line.split()
    if not words:
        raise CommandError("empty command")
    command = words[0].lower()
    if command in ("status", "shutdown", "estop", "reset", "level") and len(words) == 1:
        return {"cmd": command}
    if command in ("switches", "sw") and len(words) == 1:
        return {"cmd": "switches"}
    if command == "pins":
        if len(words) == 1:
            return {"cmd": "pins"}
        return {"cmd": "pins", "pins": words[1:]}
    if command == "move" and len(words) == 3:
        target = words[2]
        return {"cmd": "move", "motor": words[1], **({"angle": int(target)} if target.isdigit() else {"pos": target})}
    if command == "calibrate" and len(words) == 4 and words[2] in ("+", "-"):
        try:
            value = float(words[3])
        except ValueError:
            raise CommandError("ms_per_rev must be a number") from None
        return {"cmd": "calibrate", "motor": words[1], "dir": -1 if words[2] == "-" else 1, "ms_per_rev": value}
    if command == "status" and len(words) == 1:
        return {"cmd": "status"}
    if command == "stop" and len(words) <= 2:
        return {"cmd": "stop", **({"id": int(words[1])} if len(words) == 2 else {})}
    if command == "auto" and len(words) == 2 and words[1] in ("on", "off"):
        return {"cmd": "auto", "on": words[1] == "on"}
    if command in ("turn", "vturn", "run") and len(words) == 4 and words[3] in ("+", "-", "1", "-1"):
        direction = -1 if words[3] in ("-", "-1") else 1
        key = "ms" if command == "run" else "deg"
        try:
            amount = float(words[2])
        except ValueError:
            raise CommandError(f"{key} must be a number") from None
        request = {"cmd": "turn", "motor": words[1], key: amount, "dir": direction}
        if command == "vturn":
            request["stop"] = "vision"
        return request
    raise CommandError("usage: status | stop [ID] | auto on|off | turn MOTOR DEG +|- | vturn MOTOR DEG +|- | "
                       "run MOTOR MS +|- | move MOTOR ANGLE|home|hold | estop | reset | level | sw | pins [P0 P1 P2] | "
                       "calibrate MOTOR +|- MS_PER_REV | shutdown")
