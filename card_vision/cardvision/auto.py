"""Vision auto mode: drives motor_server.py from stable card poses. No OpenCV needed.

Also stops manual turns sent with stop=vision (panel "카메라로 정지", motorctl vturn):
see ManualVisionTurns. Only rotations about the camera axis (the table) can be
measured this way; a flip about a horizontal axis only changes the card's apparent
width (cos of the angle), which is almost flat near 180 deg.

Flow for one card (all moves go through motor_server, source "auto"). "Target" = auto.target_pose:
card horizontal, chip toward the exit (FRONT_LEFT = image left, 180 deg).
  0. optional pre_steps (e.g. the align arm down and up)    -- once a card is present
  chip visible (front): table turns until the chip points to the exit (camera: long axis
               horizontal and the chip not on the other side) -> arm hold -> arm home -> done
  no chip (back):  table turns the short way until the long axis is horizontal -> arm hold
               -> flip out (end switch) -> look: the chip side seen from the other side
               -> (no chip seen within pose_timeout_seconds: assume it is on the wrong side)
               flip back (end switch) -> arm home -> remember where the chip is now
               (flip_mirror of what was seen) -> table half turn if that is not the exit
  back card, once its chip is at the exit: eject = arm hold -> flip out -> arm home (the
               card drops through the plate) -> arm hold (the firmware flips only while it holds)
               -> flip back -> arm home -> done
  A tilted card has no pose yet: the table first turns it horizontal, then it is decided.
  The flip plate stops at its end switches (firmware); a flip that ends without reaching
  its switch (time cap) is an error.
The firmware refuses a flip unless the arm holds the card, and a table turn unless the arm is up.
Steps chained without a decision in between (hold -> flip) run after settle_seconds;
before every decision: wait settle_seconds, reset the pose filter, and use new frames only.
ALIGNED and ERROR clear once the card has been absent for card_gone_frames.
"""
from __future__ import annotations

import threading
import time
import math
from collections import deque
from typing import Callable, Protocol

MAX_CAMERA_TURN_DEG = 3600
PEEK_VOTES = 3  # flipped: frames by which one chip side must lead the other  # "until the target": motor_server caps the time at max_turn_ms (safety)
WATCH_INTERVAL_S = 0.3  # "watching" to motor_server at most this often (it stops turns after 1.5 s without)
POSES = ("FRONT_UP", "FRONT_DOWN", "FRONT_LEFT", "FRONT_RIGHT", "BACK_VERTICAL", "BACK_HORIZONTAL")
DEFAULTS = {"limit_factor": 1.4, "stop_lead_deg": 4.0, "max_frame_step_deg": 45.0,
            "max_tracking_gap_seconds": 0.6, "arm_seconds": 0.35, "settle_seconds": 0.6,
            "pose_timeout_seconds": 10.0, "max_moves": 26, "card_gone_frames": 10,
            "card_hold_frames": 8, "card_present_frames": 5, "done_margin_seconds": 3.0,
            "flip_limit_factor": 1.5}
FLIP_OUT_DIR = 1  # firmware: flip dir 1 runs to the flipped end switch, -1 back to the flat one
OPPOSITE = {"FRONT_LEFT": "FRONT_RIGHT", "FRONT_RIGHT": "FRONT_LEFT"}
# where the chip is (in the image) after flipping back, from the side seen while flipped
MIRRORS = {"up_down": {"FRONT_LEFT": "FRONT_LEFT", "FRONT_RIGHT": "FRONT_RIGHT"},       # hinge along the image x axis
           "left_right": {"FRONT_LEFT": "FRONT_RIGHT", "FRONT_RIGHT": "FRONT_LEFT"}}  # hinge along the image y axis


class Motors(Protocol):
    def turn(self, motor: str, direction: int, degrees: float, limit_factor: float,
             stop: str = "time") -> dict: ...
    def move(self, motor: str, position: str | int) -> dict: ...
    def stop(self, turn_id: int) -> None: ...


def parse_auto_settings(raw: dict) -> dict:
    cfg = dict(raw)
    for key, value in DEFAULTS.items():
        cfg[key] = type(value)(cfg.get(key, value))
    if cfg.get("target_pose") not in OPPOSITE:
        raise ValueError("auto.target_pose must be FRONT_LEFT or FRONT_RIGHT (the table aligns the card horizontal)")
    align = cfg.get("table_align") or {}
    cfg["table_align"] = {"cw_dir": int(align.get("cw_dir", 1)), "tolerance_deg": float(align.get("tolerance_deg", 5.0)),
                          "stop_window_deg": float(align.get("stop_window_deg", 6.0))}
    align = cfg["table_align"]
    if align["cw_dir"] not in (1, -1):
        raise ValueError("auto.table_align.cw_dir must be 1 or -1")
    if not 0 < align["tolerance_deg"] <= align["stop_window_deg"] < 45:
        raise ValueError("auto.table_align: need 0 < tolerance_deg <= stop_window_deg < 45")
    flip = cfg.get("flip", {})
    cfg["flip"] = {**_move(flip, "auto.flip"), "return_dir": int(flip.get("return_dir", -int(flip.get("dir", 1))))}
    if cfg["flip"]["dir"] != FLIP_OUT_DIR or cfg["flip"]["return_dir"] != -FLIP_OUT_DIR:
        raise ValueError(f"auto.flip: dir must be {FLIP_OUT_DIR} (toward the flipped end switch) "
                         f"and return_dir {-FLIP_OUT_DIR}")
    if not cfg["flip_limit_factor"] >= 1.0:
        raise ValueError("auto.flip_limit_factor must be >= 1")
    cfg.setdefault("flip_mirror", "up_down")
    if cfg["flip_mirror"] not in MIRRORS:
        raise ValueError(f"auto.flip_mirror must be one of {list(MIRRORS)}")
    cfg["pre_steps"] = [_step(step, "auto.pre_steps") for step in cfg.get("pre_steps") or []]
    cfg.setdefault("hold_position", "hold")
    cfg.setdefault("release_position", "home")
    for key in ("table_motor", "flip_motor", "arm_motor"):
        if not isinstance(cfg.get(key), str):
            raise ValueError(f"auto.{key} must name a motor from motors.json")
    if not 0 < cfg["max_frame_step_deg"] < 90:
        raise ValueError("auto.max_frame_step_deg must be in (0, 90)")
    return cfg


def _step(raw: dict, where: str) -> dict:
    """{motor, deg, dir} = timed turn of a continuous servo; {motor, pos} = positional servo move."""
    if "pos" in raw:
        return {"kind": "position", "motor": str(raw["motor"]), "pos": raw["pos"]}
    return {"kind": "timed", "motor": str(raw["motor"]), **_move(raw, where)}


def _move(raw: dict, where: str) -> dict:
    degrees, direction = float(raw.get("deg", 0)), int(raw.get("dir", 0))
    if not 0 < degrees <= 720 or direction not in (1, -1):
        raise ValueError(f"{where}: needs deg in (0, 720] and dir 1 or -1")
    return {"deg": degrees, "dir": direction}


def wrap_axis_delta(delta: float) -> float:
    """Smallest signed change between two axis angles that are defined modulo 180."""
    return (delta + 90.0) % 180.0 - 90.0


class VisionStop:
    """Closed-loop stop for a table turn, fed one camera frame at a time.

    The card's long axis is only defined modulo 180 deg, so a 180 or 360 deg turn
    ends where it started. The tracker therefore adds up the small change between
    consecutive frames (picking the 180-deg alias closest to the measured speed),
    and asks for a stop stop_lead_deg before the target to cover latency and the
    ramp-down. If the card is lost for longer than max_tracking_gap_seconds it
    falls back to the calibrated time (nominal_ms); the Arduino's own limit
    (nominal * limit_factor) is the last line of defence.
    """

    def __init__(self, cfg: dict, target_deg: float, nominal_ms: float, start_angle: float | None, now: float,
                 expected_sign: int | None = None):
        self.cfg, self.target, self.nominal_ms = cfg, float(target_deg), float(nominal_ms)
        self.prev_angle = start_angle
        self.last_track = now if start_angle is not None else None
        self.ack_time: float | None = None
        self.rotated_signed = 0.0
        self.mode = "vision"
        self.stop_reason: str | None = None
        self.expected_sign = expected_sign

    @property
    def rotated(self) -> float:
        return abs(self.rotated_signed)

    @property
    def text(self) -> str:
        return f"{self.rotated:.0f}/{self.target:.0f} deg ({self.mode})"

    def acked(self, now: float) -> None:
        self.ack_time = now

    def observe(self, card_detected: bool, angle: float | None, now: float) -> str | None:
        """Feed one frame; returns a stop reason the first time the motor should stop.

        Keep calling after the stop (until DONE and the settle time) so that
        `rotated` also includes the coast-down; that is the measured result.
        """
        if card_detected and angle is not None:
            if self.prev_angle is None:
                self.prev_angle, self.last_track = angle, now
            else:
                step = self._resolve_step(angle, now)
                if step is not None:
                    self.rotated_signed += step
                    self.prev_angle, self.last_track = angle, now
        if self.stop_reason is not None or self.ack_time is None:
            return None
        lost = self.last_track is None or now - self.last_track > self.cfg["max_tracking_gap_seconds"]
        lead = self.cfg["stop_lead_deg"]
        if self.expected_sign is not None:
            if lost:
                self.stop_reason = "tracking_lost"
                return self.stop_reason
            if self.rotated_signed * self.expected_sign < -5.0:
                self.stop_reason = "unexpected_rotation_direction"
                return self.stop_reason
        lead = min(lead, self.target / 3)  # a small correction turn must not stop before it starts
        if self.rotated >= self.target - lead:
            self.stop_reason = "vision_target"
            return self.stop_reason
        self.mode = "open_loop" if lost else "vision"
        if lost and (now - self.ack_time - self.cfg["arm_seconds"]) * 1000 >= self.nominal_ms:
            self.stop_reason = "open_loop_nominal_time"
            return self.stop_reason
        return None

    def _resolve_step(self, angle: float, now: float) -> float | None:
        """Change since the last tracked frame (180-deg alias nearest to the speed-based prediction)."""
        step = wrap_axis_delta(angle - self.prev_angle)
        predicted = 0.0
        if self.ack_time is not None and self.last_track is not None:
            tracked_for = self.last_track - (self.ack_time + self.cfg["arm_seconds"])
            if tracked_for > 0.2 and self.rotated > 5.0:
                predicted = self.rotated_signed / tracked_for * (now - self.last_track)
        step = min((step + k * 180.0 for k in (-2, -1, 0, 1, 2)), key=lambda s: abs(s - predicted))
        return step if abs(step - predicted) <= self.cfg["max_frame_step_deg"] else None


class AutoController:
    def __init__(self, cfg: dict, motors: Motors, reset_vision: Callable[[], None] | None = None,
                 log: Callable[[dict], None] | None = None):
        self.cfg = parse_auto_settings(cfg)
        self.gripper_axis = self.cfg.get("gripper_axis_deg")
        self.table_sign = self.cfg.get("table_positive_image_sign")
        if self.gripper_axis is not None and (not math.isfinite(self.gripper_axis) or self.table_sign not in (-1, 1)):
            raise ValueError("Axis alignment requires a finite gripper axis and a calibrated table sign (+1 or -1)")
        self.motors = motors
        self.reset_vision = reset_vision or (lambda: None)
        self.log = log or (lambda event: None)
        self.enabled = False
        self.move: dict | None = None
        self.axis_samples = deque(maxlen=self.cfg["card_present_frames"])
        self.new_card()

    # ----- state -------------------------------------------------------------------
    def new_card(self) -> None:
        self.state, self.reason = "WAIT_POSE", "waiting_for_card"
        self.phase = "start"
        self.pre_index = 0
        self.moves = 0
        self.queue: list[dict] = []  # steps to run back to back, without a new decision
        self.remembered: str | None = None  # back card: chip side after flipping back
        self.peek_votes = {"FRONT_LEFT": 0, "FRONT_RIGHT": 0}  # flipped: frames with the chip on each side
        self.held_quad = None  # back card: its corners just before the flip
        self.flipped = False   # from the flip out until the flip back starts
        self.frame_pose: str | None = None
        self.absent_frames = self.present_frames = 0
        self.last_angle: float | None = None
        self.wait_since = None
        self.settle_until = 0.0
        self.axis_samples.clear()

    def set_enabled(self, on: bool, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if on and not self.enabled:
            self.new_card()
            self.reset_vision()
        if not on and self.move is not None:
            self._stop_move("auto_off", now)
            self.move = None
        self.enabled = on
        self._emit("auto", on=on, t=now)

    def _emit(self, kind: str, **fields) -> None:
        self.log({"kind": kind, "state": self.state, "phase": self.phase, **fields})

    def _fail(self, reason: str, now: float) -> None:
        if self.move is not None:
            self._stop_move("error", now)
            self.move = None
        self.queue = []
        self.state, self.reason = "ERROR", reason
        self._emit("error", reason=reason, t=now)

    @property
    def status_text(self) -> str:
        if not self.enabled:
            return "auto OFF"
        if self.state == "MOVING" and self.move is not None:
            move = self.move
            if move["tracker"] is not None:
                return f"{self.phase}: {move['motor']} {move['tracker'].text}"
            if move["kind"] == "position":
                return f"{self.phase}: {move['motor']} -> {move['pos']}"
            if move["kind"] == "axis":
                return f"{self.phase}: {move['motor']} to {move.get('axis_target', 0):.0f} deg (camera)"
            how = "to end switch" if move["kind"] == "switch" else "timed"
            return f"{self.phase}: {move['motor']} {move['deg']:.0f} deg ({how})"
        extra = f" chip={self.remembered}" if self.remembered else ""
        return f"{self.state} {self.phase} {self.reason}{extra}"

    @property
    def card_hint(self):
        """While flipped: the card corners from before the flip, for the vision to look for."""
        return self.held_quad if self.enabled and self.flipped else None

    def abort_camera_move(self, reason: str, now: float) -> None:
        """Stop a camera-stopped move that can no longer be watched (vision paused)."""
        if self.move is not None and self.move["kind"] == "vision":
            self._fail(reason, now)

    def check_deadline(self, now: float) -> None:
        """The no-DONE timeout, also when no frames are being processed."""
        if self.enabled and self.state == "MOVING" and self.move is not None and now - self.move["sent"] > (
                self.move["limit_ms"] / 1000 + 2 * self.cfg["arm_seconds"] + self.cfg["done_margin_seconds"]):
            self._fail("no_done", now)

    # ----- inputs ----------------------------------------------------------------
    def observe(self, stable_pose: str | None, card_detected: bool, axis_angle_deg: float | None,
                now: float | None = None, frame_pose: str | None = None, card_quad=None) -> None:
        """One processed frame; `now` is when the frame was read (monotonic).

        frame_pose: this frame's pose (not the stable one): which side the chip is on while turning.
        card_quad: this frame's card corners; the last one seen before the flip (normally with the
        arm already holding it) is where to look for the card while flipped (card_hint).
        """
        now = time.monotonic() if now is None else now
        self.frame_pose = frame_pose if card_detected else None
        if card_quad is not None and not self.flipped and self.phase in ("back_turn", "back_peek") \
                and self.state != "MOVING":
            self.held_quad = card_quad
        if card_detected:
            self.absent_frames, self.present_frames = 0, self.present_frames + 1
            self.last_angle = axis_angle_deg
        else:
            # A card on the stage cannot vanish between two frames: a short run of missed
            # detections keeps the last angle and the presence count (card_hold_frames).
            self.absent_frames += 1
            if self.absent_frames > self.cfg["card_hold_frames"]:
                self.last_angle, self.present_frames = None, 0
        if not self.enabled:
            return
        if self.state == "MOVING":
            if self.move["kind"] == "vision":
                self._track(card_detected, axis_angle_deg, now)
            elif self.move["kind"] == "axis":
                self._track_axis(card_detected, axis_angle_deg, now)
            self.check_deadline(now)
            return
        if self.state == "SETTLING":
            if now >= self.settle_until and self.queue:
                self._run(self.queue.pop(0), now)
            elif now >= self.settle_until:
                self.reset_vision()
                self.axis_samples.clear()
                self.state, self.reason, self.wait_since = "WAIT_POSE", "verifying", now
            return
        if self.state in ("ALIGNED", "ERROR"):
            if self.absent_frames >= self.cfg["card_gone_frames"]:
                self._emit("card_removed", t=now)
                self.new_card()
                self.reset_vision()
            elif self.state == "ALIGNED" and self.gripper_axis is not None and (
                    self.last_angle is None or abs(wrap_axis_delta(self.gripper_axis - self.last_angle)) > 3.0):
                self.state, self.reason = "WAIT_POSE", "verifying_alignment_again"
                self.axis_samples.clear()
            return
        if self.gripper_axis is not None:
            self._align_axis(now)
        else:
            self._decide(stable_pose, now)

    def handle_event(self, event: dict, now: float | None = None) -> None:
        """Events from motor_server; only those for the current move matter."""
        now = time.monotonic() if now is None else now
        move = self.move
        if move is None or event.get("id") != move["id"]:
            return
        kind = event.get("event")
        if kind == "ack":
            move["ack_time"] = now
            if move["tracker"] is not None:
                move["tracker"].acked(now)
        elif kind == "done":
            self._emit("move_done", id=move["id"], motor=move["motor"], outcome=event.get("outcome"),
                       run_ms=event.get("run_ms"), stop_reason=move.get("stop_reason") or "time_limit",
                       rotated_deg=round(move["tracker"].rotated, 1) if move["tracker"] else None,
                       target_deg=move["deg"], t=now)
            self.move = None
            outcome = event.get("outcome")
            # A move that ended early (kill, host lost, someone else's STOP) leaves the mechanism
            # somewhere in between: continuing the sequence from there could flip or turn the card
            # past where it should be, so stop and let the operator look.
            if outcome in ("ESTOP", "HOST_LOST") or (outcome == "STOPPED" and not move.get("stop_sent")):
                self._fail(f"move_interrupted_{outcome.lower()}", now)
                return
            if move["kind"] == "switch" and outcome != "REACHED":
                # the time cap came before the end switch: the plate stands somewhere in between
                self._fail(f"flip_switch_not_reached_{str(outcome).lower()}", now)
                return
            if move.get("stop_reason") == "unexpected_rotation_direction":
                self._fail("check_table_direction_calibration", now)
                return
            self.state, self.reason = "SETTLING", "settling"
            self.settle_until = now + self.cfg["settle_seconds"]
        elif kind == "failed":
            self.move = None  # the server already gave up on it
            self._fail(f"motor_{event.get('reason', 'failed')}", now)

    # ----- decisions ----------------------------------------------------------------
    def _align_axis(self, now: float) -> None:
        """Check the settled card axis before and after every bounded table move."""
        if self.last_angle is None or not math.isfinite(self.last_angle):
            self.axis_samples.clear()
            self.reason = "waiting_for_card_outline"
            return
        if self.absent_frames:
            # last_angle is only held across a missed detection; a held value repeated
            # would look perfectly stable, so it never counts as a new sample.
            self.reason = "waiting_for_card_outline"
            return
        error = wrap_axis_delta(self.gripper_axis - self.last_angle)
        self.axis_samples.append(error)
        if len(self.axis_samples) < self.axis_samples.maxlen:
            return
        if any(abs(wrap_axis_delta(other - error)) > 3.0 for other in self.axis_samples):
            self.reason = "waiting_for_stable_axis"
            return
        if all(abs(other) <= 3.0 for other in self.axis_samples):
            self._aligned("gripper_parallel", now)
            return
        correction = wrap_axis_delta(error + sum(wrap_axis_delta(other - error) for other in self.axis_samples)
                                     / len(self.axis_samples))
        if abs(correction) <= 3.0:
            return
        self.phase = "gripper_axis"
        direction = self.table_sign if correction > 0 else -self.table_sign
        self._start("vision", self.cfg["table_motor"], min(abs(correction), 90.0), direction, now)

    def vision_resumed(self, now: float) -> None:
        """Vision was paused: no frames came, so the wait for a pose starts again now."""
        if self.wait_since is not None:
            self.wait_since = now

    def _decide(self, pose: str | None, now: float) -> None:
        cfg = self.cfg
        if self.phase == "start" and self.pre_index < len(cfg["pre_steps"]):
            # The guide aligns every card that lands on the stage, whatever side or angle it shows.
            if self.present_frames >= cfg["card_present_frames"]:
                self.pre_index = len(cfg["pre_steps"])
                self.queue = list(cfg["pre_steps"][1:])
                self._run(cfg["pre_steps"][0], now)
            return
        if self.phase == "eject":  # the card has dropped: the cycle is over
            self._aligned("ejected", now)
            return
        if self.phase == "done":  # front card: held and released at the exit direction
            self._aligned(cfg["target_pose"], now)
            return
        timed_out = self.wait_since is not None and now - self.wait_since > cfg["pose_timeout_seconds"]
        if self.phase == "back_peek":
            # Seen through the clear plate and its wrap, the chip shows only in some frames: count
            # the frames that see it instead of waiting for a stable pose. A blurred frame can
            # point the wrong way, so one side must lead the other by PEEK_VOTES.
            if self.frame_pose in self.peek_votes:
                self.peek_votes[self.frame_pose] += 1
            seen = max(self.peek_votes, key=self.peek_votes.get)
            if self.peek_votes[seen] - self.peek_votes[OPPOSITE[seen]] >= PEEK_VOTES:
                self._peeked(seen, now)
            elif timed_out:
                # no chip seen: go on with the rest anyway; the chip side is unknown, so the table
                # always makes the half turn and the card is ejected the same way
                self._emit("chip_not_found", votes=dict(self.peek_votes), t=now)
                self._flip_back(OPPOSITE[cfg["target_pose"]], now)
            return
        if timed_out:
            self._fail("no_stable_pose", now)
            return
        if self.last_angle is None or self.absent_frames:
            return  # a held angle is not a new reading
        horizontal = abs(wrap_axis_delta(self.last_angle)) <= cfg["table_align"]["tolerance_deg"]
        if pose is None or pose == "UNKNOWN":
            # tilted too far for a pose: turn it horizontal first (the short way), then decide
            if self.phase == "start" and not horizontal and self.present_frames >= cfg["card_present_frames"]:
                self._axis_turn(0.0, now)
            return
        back = pose.startswith("BACK")
        if self.phase in ("start", "front") and not back:
            self.phase = "front"
            if pose == cfg["target_pose"] and horizontal:
                # chip at the exit: hold (squares the card), release, done
                self.phase = "done"
                self.queue = [{"kind": "position", "motor": cfg["arm_motor"], "pos": cfg["release_position"]}]
                self._position(cfg["arm_motor"], cfg["hold_position"], now)
            else:
                self._axis_turn(0.0, now, chip=True)  # until the chip points to the exit
        elif self.phase == "front":
            self._fail("front_card_now_looks_like_back", now)
        elif self.phase in ("start", "back_turn"):
            # no chip: only horizontal toward the exit, then hold and flip to look at the chip
            self.phase = "back_turn"
            if not horizontal:
                self._axis_turn(0.0, now)
                return
            self.phase = "back_peek"
            self.queue = [{"kind": "switch", "motor": cfg["flip_motor"], "deg": cfg["flip"]["deg"],
                           "dir": cfg["flip"]["dir"]}]
            self._position(cfg["arm_motor"], cfg["hold_position"], now)
        elif self.phase == "back_rotate":
            if not back:
                self._fail("flip_back_failed", now)
            elif self.remembered != cfg["target_pose"]:
                self.remembered = cfg["target_pose"]  # after this half turn the chip is on the exit side
                self._axis_turn(0.0, now, half=True)
            elif not horizontal:
                self._axis_turn(0.0, now)
            else:
                self._eject(pose, now)

    def _peeked(self, seen: str, now: float) -> None:
        """Flipped: remember where the chip will be once flipped back, then flip back and release."""
        cfg = self.cfg
        remembered = MIRRORS[cfg["flip_mirror"]][seen]
        self._emit("chip_found", seen=seen, votes=dict(self.peek_votes), remembered=remembered, t=now)
        self._flip_back(remembered, now)

    def _flip_back(self, remembered: str, now: float) -> None:
        cfg = self.cfg
        self.remembered = remembered
        self.phase = "back_rotate"
        self.queue = [{"kind": "position", "motor": cfg["arm_motor"], "pos": cfg["release_position"]}]
        self._start("switch", cfg["flip_motor"], cfg["flip"]["deg"], cfg["flip"]["return_dir"], now)

    def _axis_turn(self, target_axis: float, now: float, half: bool = False, chip: bool = False) -> bool:
        """Turn the table until the card axis is near target_axis; False = already within tolerance.

        half: the axis is already right but the chip points the wrong way -> turn away from the
        target axis first (more than 45 deg), then stop when it comes back round to it (180 deg).
        chip: front card -> on the axis, stop only if this frame does not show the chip on the
        wrong side; else go on and stop the next time round (no lap limit, only the time cap).
        """
        align = self.cfg["table_align"]
        delta = wrap_axis_delta(self.last_angle - target_axis)
        if not half and not chip and abs(delta) <= align["tolerance_deg"]:
            return False
        # the short way: the shown angle grows clockwise (image y points down); cw_dir = motor dir for clockwise
        clockwise = half or delta < 0
        direction = align["cw_dir"] if clockwise else -align["cw_dir"]
        self._emit("axis_turn", angle=round(self.last_angle, 1), target=target_axis, delta=round(delta, 1),
                   way="cw" if clockwise else "ccw", half=half, chip=chip, t=now)
        self._start("axis", self.cfg["table_motor"], MAX_CAMERA_TURN_DEG, direction, now)  # until the target
        if self.move is not None:
            # a small correction already starts inside stop_window_deg: stop it half way instead of at once
            window = align["stop_window_deg"] if half else min(align["stop_window_deg"], max(abs(delta) / 2, 1.0))
            # starting on the axis with the chip on the wrong side: leave the axis first
            wrong_side = chip and self.frame_pose == OPPOSITE[self.cfg["target_pose"]] and abs(delta) <= window * 2
            self.move.update(axis_target=target_axis, armed=not (half or wrong_side), stop_window=window, chip=chip)
        return True

    def _track_axis(self, card_detected: bool, angle: float | None, now: float) -> None:
        move = self.move
        if move["stop_sent"]:
            return
        if not card_detected or angle is None:
            if self.absent_frames > self.cfg["card_hold_frames"]:
                self._stop_move("card_lost", now)
            return
        distance = abs(wrap_axis_delta(angle - move["axis_target"]))
        if not move["armed"]:
            if distance > 45.0:  # wait until the card has left the target axis
                move["armed"], move["stop_window"] = True, self.cfg["table_align"]["stop_window_deg"]
        elif distance <= move["stop_window"]:
            if move.get("chip") and self.frame_pose == OPPOSITE[self.cfg["target_pose"]]:
                move["armed"] = False  # chip on the wrong side: half a turn more
                return
            # stop a little early: camera latency and the ramp-down carry it a few degrees further
            self._stop_move("axis_reached", now)

    def _eject(self, pose: str, now: float) -> None:
        """Back card with its chip at the exit: hold it, flip out, open (it drops through the plate), hold again
        (the firmware flips only while the arm holds), flip back, open."""
        cfg = self.cfg
        self._emit("eject", pose=pose, t=now)
        self.phase, self.held_quad = "eject", None
        release = {"kind": "position", "motor": cfg["arm_motor"], "pos": cfg["release_position"]}
        hold = {"kind": "position", "motor": cfg["arm_motor"], "pos": cfg["hold_position"]}
        self.queue = [{"kind": "switch", "motor": cfg["flip_motor"], "deg": cfg["flip"]["deg"], "dir": cfg["flip"]["dir"]},
                      release, hold,
                      {"kind": "switch", "motor": cfg["flip_motor"], "deg": cfg["flip"]["deg"],
                       "dir": cfg["flip"]["return_dir"]},
                      release]
        self._position(cfg["arm_motor"], cfg["hold_position"], now)

    def _aligned(self, pose: str, now: float) -> None:
        self.state, self.reason = "ALIGNED", pose
        self._emit("aligned", pose=pose, moves=self.moves, t=now)

    def _run(self, step: dict, now: float) -> None:
        if step["kind"] == "position":
            self._position(step["motor"], step["pos"], now)
        else:
            self._start(step["kind"], step["motor"], step["deg"], step["dir"], now)

    def _position(self, motor: str, position, now: float) -> None:
        if self.moves >= self.cfg["max_moves"]:
            self._fail("max_moves_reached", now)
            return
        try:
            reply = self.motors.move(motor, position)
        except Exception as error:  # refused by the server or connection lost
            self._fail(f"move_refused: {error}", now)
            return
        self.moves += 1
        self.move = {"id": reply["id"], "kind": "position", "motor": motor, "pos": position, "deg": None,
                     "dir": 0, "nominal_ms": reply["nominal_ms"], "limit_ms": reply["nominal_ms"], "sent": now,
                     "ack_time": None, "stop_sent": False, "stop_reason": None, "tracker": None}
        self.state, self.reason = "MOVING", f"position_{motor}"
        self._emit("move_start", id=reply["id"], motor=motor, pos=position, move_kind="position", t=now)

    def _start(self, kind: str, motor: str, degrees: float, direction: int, now: float, pose: str | None = None) -> None:
        if self.moves >= self.cfg["max_moves"]:
            self._fail("max_moves_reached", now)
            return
        # vision: hard limit behind the camera stop; switch: time cap behind the end switch
        factor = {"vision": self.cfg["limit_factor"], "switch": self.cfg["flip_limit_factor"]}.get(kind, 1.0)
        try:
            # stop="vision" lets motor_server stop the turn itself if this camera process goes away
            camera = kind in ("vision", "axis")  # motor_server stops these itself if this process goes away
            reply = self.motors.turn(motor, direction, degrees, factor, stop="vision" if camera else "time")
        except Exception as error:  # refused by the server or connection lost
            self._fail(f"turn_refused: {error}", now)
            return
        self.moves += 1
        if kind == "switch":
            self.flipped = direction == FLIP_OUT_DIR
        self.move = {"id": reply["id"], "kind": kind, "motor": motor, "deg": degrees, "dir": direction,
                     "nominal_ms": reply["nominal_ms"], "limit_ms": reply["limit_ms"], "sent": now,
                     "ack_time": None, "stop_sent": False, "stop_reason": None,
                     # the frame that triggered the move is the rotation's starting point
                     "tracker": VisionStop(self.cfg, degrees, reply["nominal_ms"], self.last_angle, now,
                                           direction * self.table_sign if self.gripper_axis is not None else None)
                     if kind == "vision" else None}
        self.state, self.reason = "MOVING", f"{kind}_{motor}"
        self._emit("move_start", id=reply["id"], motor=motor, deg=degrees, dir=direction, move_kind=kind,
                   pose=pose, limit_ms=reply["limit_ms"], t=now)

    # ----- vision stop --------------------------------------------------------------
    def _track(self, card_detected: bool, angle: float | None, now: float) -> None:
        move = self.move
        reason = move["tracker"].observe(card_detected, angle, now)
        if reason is not None and not move["stop_sent"]:
            self._stop_move(reason, now)

    def _stop_move(self, reason: str, now: float) -> None:
        move = self.move
        if move is None or move["stop_sent"]:
            return
        move["stop_sent"], move["stop_reason"] = True, reason
        try:
            self.motors.stop(move["id"])
        except Exception as error:
            self._emit("stop_failed", error=str(error), t=now)
        self._emit("stop_sent", id=move["id"], reason=reason,
                   rotated_deg=round(move["tracker"].rotated, 1) if move["tracker"] else None, t=now)


class ManualVisionTurns:
    """Camera stops for turns that the panel or motorctl asked for with stop=vision.

    motor_server.py broadcasts every turn; this follows the manual ones marked "vision"
    and stops each when the card reaches the target direction (auto.target_pose, the one
    the console marks "목표"): long axis horizontal and the chip not on the other side.
    The turn's degrees are only the most it may turn. A card that starts there already,
    or shows its chip on the wrong side when horizontal, is passed and caught next time
    round. It keeps measuring through the coast-down until settle_seconds after DONE and
    reports the measured angle back to the server (which relays it to the panel).
    """

    def __init__(self, cfg: dict, motors, log: Callable[[dict], None] | None = None):
        self.cfg = cfg  # parsed auto settings (AutoController.cfg)
        self.motors = motors
        self.log = log or (lambda event: None)
        self.turns: dict[int, dict] = {}
        self.last_angle: float | None = None
        self.wrong_side = OPPOSITE[cfg["target_pose"]]
        self.window = cfg["table_align"]["stop_window_deg"]

    @property
    def status_text(self) -> str | None:
        if not self.turns:
            return None
        return "  ".join(f"manual {t['motor']} {t['tracker'].text}" for t in self.turns.values())

    def handle_event(self, event: dict, now: float) -> None:
        kind, turn_id = event.get("event"), event.get("id")
        if kind == "turn" and event.get("stop") == "vision" and event.get("source") == "manual":
            start = None if self.last_angle is None else abs(wrap_axis_delta(self.last_angle))
            self.turns[turn_id] = {"motor": event["motor"], "deg": float(event["deg"]), "done_at": None,
                                   # starting on the target axis: leave it first, stop next time round
                                   "armed": start is not None and start > 2 * self.window,
                                   "tracker": VisionStop(self.cfg, event["deg"], event["nominal_ms"],
                                                         self.last_angle, now)}
            self.log({"kind": "manual_vision_start", "id": turn_id, "motor": event["motor"],
                      "deg": event["deg"], "t": now})
            return
        turn = self.turns.get(turn_id)
        if turn is None:
            return
        if kind == "ack":
            turn["tracker"].acked(now)
        elif kind == "done":
            turn["done_at"] = now
        elif kind == "failed":
            self.turns.pop(turn_id)
            self._report(turn_id, turn, f"failed_{event.get('reason', '')}")

    def observe(self, card_detected: bool, angle: float | None, now: float, pose: str | None = None) -> None:
        """One processed frame; pose = this frame's card pose (not the stable one), for the chip side."""
        self.last_angle = angle if card_detected else None
        for turn_id, turn in list(self.turns.items()):
            tracker = turn["tracker"]
            reason = tracker.observe(card_detected, angle, now)  # measures; stops at the most it may turn
            if reason is None and tracker.stop_reason is None and tracker.ack_time is not None                     and card_detected and angle is not None:
                distance = abs(wrap_axis_delta(angle))  # from horizontal
                if not turn["armed"]:
                    turn["armed"] = distance > 45.0
                elif distance <= self.window:
                    if pose == self.wrong_side:
                        turn["armed"] = False  # chip on the other side: go on, half a turn more
                    else:
                        tracker.stop_reason = reason = "target_reached"
            if reason is not None and turn["done_at"] is None:
                try:
                    self.motors.stop(turn_id)
                except Exception as error:
                    self.log({"kind": "stop_failed", "id": turn_id, "error": str(error), "t": now})
                self.log({"kind": "stop_sent", "id": turn_id, "reason": reason,
                          "rotated_deg": round(turn["tracker"].rotated, 1), "t": now})
            if turn["done_at"] is not None and now - turn["done_at"] >= self.cfg["settle_seconds"]:
                self.turns.pop(turn_id)
                self._report(turn_id, turn, turn["tracker"].stop_reason or "time_limit")

    def abort_all(self, reason: str, now: float) -> None:
        """Stop every followed turn now (vision paused) and report it as ended by `reason`."""
        for turn_id, turn in list(self.turns.items()):
            if turn["done_at"] is None and turn["tracker"].stop_reason is None:
                try:
                    self.motors.stop(turn_id)
                except Exception as error:
                    self.log({"kind": "stop_failed", "id": turn_id, "error": str(error), "t": now})
            self.turns.pop(turn_id)
            self._report(turn_id, turn, reason)

    def _report(self, turn_id: int, turn: dict, reason: str) -> None:
        result = {"id": turn_id, "motor": turn["motor"], "target_deg": turn["deg"],
                  "rotated_deg": round(turn["tracker"].rotated, 1), "stop_reason": reason, "source": "manual"}
        self.log({"kind": "manual_vision_done", **result})
        self.motors.report(result)


class ServerMotors:
    """Motors adapter over motor_server.py that survives server restarts.

    events(now) reconnects every retry_seconds while the server is away. It reports
    {"event": "connected"} / {"event": "lost"} and, with them, the server's auto
    flag, so the controller switches itself off while it cannot move anything.
    """

    def __init__(self, address: str, retry_seconds: float = 2.0, connect: Callable | None = None,
                 vision_motors: tuple[str, ...] | list[str] = (), vision_name: str = "camera",
                 expect_fake: bool | None = None):
        from .motors import MotorClient
        self.address, self.retry_seconds = address, retry_seconds
        self.vision_motors = list(vision_motors)  # offered to the server for camera-stopped turns
        self.vision_name = vision_name
        self.connect = connect or MotorClient
        self.client = None
        self.next_try = 0.0
        self.attempt = None  # background connection attempt: thread and its result
        self.last_watch = 0.0
        self.expect_fake = expect_fake  # True/False: refuse a server of the other kind on (re)connect
        self.refused: str | None = None
        self.refusal_reported: str | None = None


    def _drop(self, now: float) -> None:
        if self.client is not None:
            try:
                self.client.close()
            except OSError:
                pass
        self.client, self.next_try = None, now + self.retry_seconds

    def events(self, now: float | None = None) -> list[dict]:
        now = time.monotonic() if now is None else now
        if self.client is None:
            # Connect in the background: a refused connection can block for seconds on
            # some systems, and the camera loop calling this must never stall.
            if self.attempt is None:
                if now < self.next_try:
                    return []
                result: dict = {}
                thread = threading.Thread(target=self._try_connect, args=(result,), daemon=True)
                self.attempt = (thread, result)
                thread.start()
            thread, result = self.attempt
            if thread.is_alive():
                return []
            self.attempt = None
            if "client" not in result:
                self.next_try = now + self.retry_seconds
                if self.refused is not None and self.refused != self.refusal_reported:
                    self.refusal_reported = self.refused  # say why once; keep refusing on every retry
                    return [{"event": "lost", "reason": self.refused}]
                return []
            self.client = result["client"]
            return [{"event": "connected"}, {"event": "auto", "on": bool(result["status"].get("auto"))}]
        try:
            return self.client.events()
        except (OSError, ValueError):
            self._drop(now)
            return [{"event": "lost"}, {"event": "auto", "on": False}]

    def _try_connect(self, result: dict) -> None:
        try:
            client = self.connect(self.address)
            result["status"] = client.request({"cmd": "status"})
            if self.expect_fake is not None:
                from .motors import check_server_kind
                try:
                    check_server_kind(str(result["status"].get("link", "")), self.expect_fake, self.address)
                except OSError as error:
                    self.refused = str(error)
                    client.close()
                    return
            if self.vision_motors:
                reply = client.request({"cmd": "vision", "on": True, "motors": self.vision_motors,
                                        "name": self.vision_name})
                if not reply.get("ok"):
                    raise ValueError(reply.get("error", "vision registration refused"))
            result["client"] = client
        except (OSError, ValueError):
            pass

    def turn(self, motor: str, direction: int, degrees: float, limit_factor: float, stop: str = "time") -> dict:
        return self._request({"cmd": "turn", "motor": motor, "dir": direction, "deg": degrees,
                              "limit_factor": limit_factor, "source": "auto", "stop": stop})

    def move(self, motor: str, position: str | int) -> dict:
        key = "angle" if isinstance(position, int) else "pos"
        return self._request({"cmd": "move", "motor": motor, key: position, "source": "auto"})

    def _request(self, message: dict) -> dict:
        if self.client is None:
            raise RuntimeError("motor server not connected")
        try:
            reply = self.client.request(message)
        except (OSError, ValueError) as error:
            self._drop(time.monotonic())
            raise RuntimeError(f"motor server: {error}") from error
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error", "refused"))
        return reply["turn"]

    def stop(self, turn_id: int) -> None:
        if self.client is None:
            return
        try:
            self.client.request({"cmd": "stop", "id": turn_id})
        except (OSError, ValueError):
            self._drop(time.monotonic())

    def watching(self, now: float | None = None) -> None:
        """Call after each processed frame: tells the server this process still watches the
        table, so its camera-stopped turns may keep running (no reply is awaited)."""
        now = time.monotonic() if now is None else now
        if self.client is None or now - self.last_watch < WATCH_INTERVAL_S:
            return
        self.last_watch = now
        try:
            self.client.sock.sendall(b'{"cmd": "watching"}\n')
        except OSError:
            self._drop(now)

    def report(self, result: dict) -> None:
        """Send a camera-measured result to the server, which relays it to the panel."""
        if self.client is None:
            return
        try:
            self.client.request({"cmd": "measured", **result})
        except (OSError, ValueError):
            self._drop(time.monotonic())

    def close(self) -> None:
        self._drop(0.0)
