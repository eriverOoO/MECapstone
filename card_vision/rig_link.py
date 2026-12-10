"""One session for the PC rig console (pi_connect/rig_console.py): camera, vision, motors, health.

Started over SSH by the console (or locally for a simulation). Latency first:
- every camera frame is encoded right after capture, before vision runs, so vision never delays
  the picture; vision results travel separately as small overlay messages;
- the encoder gets only the newest frame (late frames are dropped, never queued);
- video goes over the SSH session's stdout.

Video channel (stdout), framed as  kind(1 byte) + length(4 bytes, big endian) + payload:
    H  header JSON {width, height, fps}       V  H.264 Annex-B bytes
    O  vision overlay JSON (one per processed frame)
stderr: "@S {json}" status about once a second, "@M <json>" motor_server replies/events,
        "@E {json}" auto-mode events; anything else is a diagnostic line.
stdin:  "#vision on|off"  "#motors retry"
        "#ping <t>"      answered with @S {"pong": t}
                         (once pings start, CONSOLE_TIMEOUT_S without one stops every motor)
        "#vision off" also stops camera-stopped turns: nobody watches the table any more
        anything else    a motorctl.py command (text such as "turn table 90 +", or JSON)
"""
import argparse
import json
import math
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time

import cv2
import numpy as np

from cardvision.auto import AutoController, ManualVisionTurns, ServerMotors

AUTO_LOG = "/tmp/mecapstone-auto.log"  # auto-mode debug trail on the Pi (appended, one JSON per line)
from cardvision.config import load_config
from cardvision.motors import (DEFAULT_CONFIG, CommandError, connect_verified, listen_address,
                               load_motor_config, parse_text_command)
from cardvision.vision.pipeline import VisionPipeline
from live_preview import POSE_HINTS, PreviewWriter

HERE = Path(__file__).resolve().parent
CONSOLE_TIMEOUT_S = 8.0  # no #ping for this long (console pings every 2 s): stop the motors
CONSOLE_EXIT_S = 30.0    # still no #ping this much later: end the session and free the camera
MOTOR_RETRY_S = 3.0      # motor server not connected: start/connect it again this often
VISION_STALL_S = 1.0     # no processed frame for this long: camera-stopped turns are stopped
OUT_LOCK = threading.Lock()


def report(prefix: str, message) -> None:
    text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
    with OUT_LOCK:
        sys.stderr.write(f"{prefix} {text}\n")
        sys.stderr.flush()


def encoder_command(ffmpeg: str, width: int, height: int, fps: float) -> list[str]:
    """H.264 tuned for delay, not size: no B-frames, no lookahead, one-frame VBV, headers repeated."""
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pixel_format", "bgr24", "-video_size", f"{width}x{height}",
            "-framerate", f"{fps:g}", "-i", "pipe:0",
            "-vf", "scale=trunc(iw*3/8)*2:-2",  # stream at 3/4 size: lighter on a weak link (overlay uses source size)
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-bf", "0",
            "-g", str(max(1, int(round(fps)))), "-pix_fmt", "yuv420p",
            "-b:v", "1500k", "-maxrate", "1500k", "-bufsize", f"{int(1500 / max(fps, 1)) + 1}k",
            "-x264-params", "repeat-headers=1:sliced-threads=1:rc-lookahead=0:sync-lookahead=0",
            "-flush_packets", "1", "-f", "h264", "pipe:1"]


# ----- camera ---------------------------------------------------------------------------------
class DemoCamera:
    """Synthetic turning card for testing the console without a Pi (no personal data)."""

    def __init__(self, width: int, height: int, fps: float = 30.0):
        card = np.full((189, 300, 3), (155, 90, 45), np.uint8)  # plain blue card, gold contact pad
        cv2.rectangle(card, (2, 2), (297, 186), (225, 225, 225), 2)
        cv2.rectangle(card, (36, 66), (78, 110), (45, 175, 215), -1)
        for y in (78, 88, 98):
            cv2.line(card, (36, y), (78, y), (30, 120, 160), 1)
        cv2.putText(card, "DEMO", (150, 160), cv2.FONT_HERSHEY_SIMPLEX, .7, (235, 235, 235), 2)
        self.card = card
        self.width, self.height, self.fps = width, height, fps
        self.index, self.started, self.next_at = 0, time.monotonic(), time.monotonic()

    def read(self):
        self.next_at += 1 / self.fps
        time.sleep(max(0.0, self.next_at - time.monotonic()))
        t = time.monotonic() - self.started
        angle = (t * 12) % 360 if int(t / 6) % 2 else 90 * (int(t / 12) % 4)  # turn, then hold still
        h, w = self.card.shape[:2]
        matrix = cv2.getRotationMatrix2D((w / 2, h / 2), -angle, 1.0)
        matrix[:, 2] += [self.width / 2 - w / 2, self.height / 2 - h / 2]
        frame = np.full((self.height, self.width, 3), (38, 40, 42), np.uint8)
        cv2.warpAffine(self.card, matrix, (self.width, self.height), frame, borderMode=cv2.BORDER_TRANSPARENT)
        index, self.index = self.index, self.index + 1
        return True, frame, index, t

    def close(self):
        pass


def usb_camera_index() -> int | None:
    for node in sorted(Path("/sys/class/video4linux").glob("video*")):
        try:
            if "/usb" in os.path.realpath(node / "device") and (node / "index").read_text().strip() == "0":
                return int(node.name[5:])
        except (OSError, ValueError):
            continue
    return None


def open_camera(spec: str, width: int, height: int, lens_position: float | None = None):
    from cardvision.sources import CameraSource, PiCameraSource, VideoSource
    if spec == "demo":
        return DemoCamera(width, height), "demo"
    if spec.startswith("file:"):
        return VideoSource(spec[5:]), "file"
    if spec in ("auto", "picamera"):
        try:
            from picamera2 import Picamera2
            if Picamera2.global_camera_info():
                return PiCameraSource(width, height, low_latency=True, autofocus=True,
                                      lens_position=lens_position), "picamera"
        except ImportError:
            if spec == "picamera":
                raise
        if spec == "picamera":
            raise OSError("no CSI camera found (check the ribbon cable)")
    if spec.startswith("usb:") or spec == "auto":
        index = int(spec[4:]) if spec.startswith("usb:") else usb_camera_index()
        if index is not None:
            return CameraSource(index, width, height=height, low_latency=True), f"usb:{index}"
    raise OSError("no camera found on the Raspberry Pi (CSI or USB)")


class Latest:
    """Single-slot mailbox: the consumer always gets the newest item, never a backlog."""

    def __init__(self):
        self.condition = threading.Condition()
        self.item = None
        self.closed = False

    def put(self, item) -> None:
        with self.condition:
            self.item = item
            self.condition.notify()

    def take(self, timeout: float = 0.5):
        with self.condition:
            if self.item is None and not self.closed:
                self.condition.wait(timeout)
            item, self.item = self.item, None
            return item

    def close(self) -> None:
        with self.condition:
            self.closed = True
            self.condition.notify_all()


# ----- video channel --------------------------------------------------------------------------
class Channel:
    def __init__(self):
        self.lock = threading.Lock()
        self.out = None
        self.broken = threading.Event()
        self.mode = "pending"

    def attach(self, writer, mode: str) -> None:
        self.out, self.mode = writer, mode

    def send(self, kind: bytes, payload: bytes, wait: bool = True) -> bool:
        """wait=False (overlays from the control loop): skip the message rather than queue behind
        a video write that the network is holding up. Returns whether it was sent."""
        if self.out is None or self.broken.is_set():
            return False
        if not self.lock.acquire(blocking=wait):
            return False
        try:
            self.out(kind + struct.pack(">I", len(payload)) + payload)
            return True
        except (OSError, ValueError):
            self.broken.set()
            return False
        finally:
            self.lock.release()


def open_video_channel(channel: Channel) -> None:
    """Video goes over this SSH session's stdout: one connection, nothing else to open or secure."""
    stdout = sys.stdout.buffer

    def write(data: bytes) -> None:
        stdout.write(data)
        stdout.flush()

    channel.attach(write, "ssh")
    report("@S", {"video": "ssh"})


# ----- motors ---------------------------------------------------------------------------------
class MotorBridge:
    """Pass console commands to motor_server.py and its replies/events back as @M lines."""

    def __init__(self, serial: str, fake: bool):
        self.serial, self.fake = serial, fake
        self.sock = None
        self.address = listen_address(load_motor_config(), fake)
        self.lock = threading.Lock()
        self.starting = threading.Lock()  # one start at a time: the retry thread and "#motors retry"

    def start(self) -> bool:
        if not self.starting.acquire(blocking=False):
            return False
        try:
            return self.sock is not None or self._start()
        finally:
            self.starting.release()

    def keep_connected(self, stop: threading.Event) -> None:
        """Arduino plugged in late, slow to boot, or its server gone: keep trying, no reconnect needed."""
        while not stop.wait(MOTOR_RETRY_S):
            if self.sock is None and self.start():
                report("@S", {"arduino": {"ok": True}})

    def _start(self) -> bool:
        import motorctl
        args = argparse.Namespace(config=DEFAULT_CONFIG, fake=self.fake, serial=self.serial, server=None)
        try:
            motorctl.ensure_server(args, self.address)
            # checked again on the connection that carries the console's commands
            sock, early, partial = connect_verified(self.address, self.fake)
        except OSError as error:
            report("@S", {"arduino": {"ok": False, "error": str(error).strip()[-300:]}})
            return False
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = sock
        for line in early:
            report("@M", line)
        threading.Thread(target=self._read, args=(sock, partial), daemon=True).start()
        report("@M", {"event": "connected", "server": self.address})
        return True

    def _read(self, sock, buffer: str = "") -> None:
        while True:
            try:
                data = sock.recv(65536)
            except OSError:
                break
            if not data:
                break
            buffer += data.decode("utf-8", errors="replace")
            *lines, buffer = buffer.split("\n")
            for line in lines:
                if line.strip():
                    report("@M", line)
        with self.lock:
            if self.sock is sock:
                self.sock = None
        report("@M", {"event": "disconnected"})

    def send(self, line: str) -> None:
        try:
            message = json.loads(line) if line.startswith("{") else parse_text_command(line)
        except (CommandError, ValueError) as error:
            report("@M", {"reply": True, "ok": False, "error": str(error)})
            return
        error = None
        with self.lock:  # the stdin thread and the deadman both send: keep lines whole
            sock = self.sock
            if sock is not None:
                try:
                    sock.sendall((json.dumps(message) + "\n").encode("utf-8"))
                except OSError as failure:
                    error = str(failure)
        if sock is None:
            report("@M", {"reply": True, "ok": False, "error": "motor server is not connected (아두이노 확인)"})
        elif error is not None:
            report("@M", {"reply": True, "ok": False, "error": error})

    def close(self) -> None:
        with self.lock:
            sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.sendall(b'{"cmd": "stop"}\n')
            except OSError:
                pass
            sock.close()


# ----- health ---------------------------------------------------------------------------------
def pi_health() -> dict:
    health = {}
    try:
        health["cpu_temp_c"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except (OSError, ValueError):
        pass
    if hasattr(os, "getloadavg"):
        health["load"] = round(os.getloadavg()[0], 2)
    tool = shutil.which("vcgencmd")
    if tool:
        try:
            text = subprocess.run([tool, "get_throttled"], capture_output=True, text=True, timeout=1).stdout
            health["throttled"] = text.strip().split("=")[-1]
        except (OSError, subprocess.SubprocessError):
            pass
    return health


def overlay(observation, seq: int, captured: float, control_text, gripper_axis) -> dict:
    def points(value):
        return None if value is None else np.round(np.asarray(value, float), 1).tolist()

    stable = observation.stable_card_pose.value if observation.stable_card_pose else "UNKNOWN"
    hint = None
    if stable == "UNKNOWN":
        hint = ("Waiting for consistent frames" if observation.card_pose and observation.card_pose.value != "UNKNOWN"
                else POSE_HINTS.get(observation.pose_reason))
    return {"seq": seq, "age_ms": round((time.monotonic() - captured) * 1000, 1),
            "vision_ms": round(observation.processing_ms, 1),
            "card": points(observation.card_quad), "chip": points(observation.chip_polygon),
            "chip_detected": bool(observation.chip_detected), "chip_presence": observation.chip_presence,
            "chip_direction_deg": observation.chip_direction_deg,
            "axis_deg": observation.card_axis_angle_deg, "gripper_axis_deg": gripper_axis,
            "pose": observation.card_pose.value if observation.card_pose else "UNKNOWN",
            "stable_pose": stable, "held": bool(getattr(observation, "pose_held", False)),
            "hint": hint, "control": control_text}


# ----- main -----------------------------------------------------------------------------------
def run(args) -> int:
    config = load_config(args.config)
    width, height = config["input"]["width"], config["input"].get("height") or config["input"]["width"] * 9 // 16
    pipeline = VisionPipeline(config)
    gripper_axis = config.get("auto", {}).get("gripper_axis_deg")
    vision_on = threading.Event()
    if args.vision:
        vision_on.set()
    stop = threading.Event()
    channel = Channel()
    bridge = MotorBridge(args.serial, args.fake) if args.motors else None
    stats = {"captured": 0, "processed": 0, "vision_ms": 0.0, "encoded_dropped": 0}
    # Operator deadman: the console pings every 2 s. Once pings have started, silence for
    # CONSOLE_TIMEOUT_S (network drop, frozen PC) stops every motor and switches auto off.
    console = {"last_ping": None, "lost": False}

    def read_stdin() -> None:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#ping"):
                console["last_ping"], console["lost"] = time.monotonic(), False
                report("@S", {"pong": line[5:].strip()})  # right away: the console measures the round trip
            elif line in ("#vision on", "#vision off"):
                (vision_on.set if line.endswith("on") else vision_on.clear)()
                report("@S", {"vision_enabled": vision_on.is_set()})
            elif line == "#motors retry":
                if bridge is not None and bridge.sock is None and bridge.start():
                    report("@S", {"arduino": {"ok": True}})
            elif bridge is not None:
                bridge.send(line)
        stop.set()  # the console closed the session

    def deadman() -> None:
        """Runs apart from the control loop: that loop writes to the network (overlays, status)
        and can stall with it, which is exactly when the motors must stop."""
        while not stop.wait(0.25):
            last_ping = console["last_ping"]
            if last_ping is None:
                continue
            silent = time.monotonic() - last_ping
            if bridge is not None and not console["lost"] and silent > CONSOLE_TIMEOUT_S:
                console["lost"] = True
                bridge.send('{"cmd": "stop"}')  # stops every motion and switches auto off
                report("@S", {"console_lost": True, "detail": "no #ping from the console: motors stopped"})
            if silent > CONSOLE_EXIT_S:
                stop.set()  # the console is gone: end the session so the camera is free again
                if not finished.wait(5.0):
                    os._exit(3)  # the control loop is stuck on a dead connection; motors already stopped
                return

    finished = threading.Event()
    threading.Thread(target=read_stdin, daemon=True).start()
    threading.Thread(target=deadman, daemon=True).start()
    report("@S", {"pi": {"ok": True, "host": socket.gethostname(), "python": sys.version.split()[0],
                         **pi_health()}})
    if bridge is not None:
        if bridge.start():
            report("@S", {"arduino": {"ok": True}})
        threading.Thread(target=bridge.keep_connected, args=(stop,), daemon=True).start()

    source = None
    if args.camera == "none":
        report("@S", {"camera": {"ok": False, "error": "camera disabled (--camera none)"}})
    else:
        try:
            source, camera_name = open_camera(args.camera, width, height, config["input"].get("lens_position"))
            report("@S", {"camera": {"ok": True, "name": camera_name}})
        except Exception as error:  # noqa: BLE001 - every camera failure is reported, motors keep working
            report("@S", {"camera": {"ok": False, "error": str(error)}})
    camera = {"source": source}
    frames = Latest()
    encoder = writer = None
    if source is not None:
        open_video_channel(channel)
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            report("@S", {"camera": {"ok": False, "error": "FFmpeg is required on the Pi (sudo apt install ffmpeg)"}})
            source.close()
            source = None
    if source is not None:
        first = None
        while first is None and not stop.is_set():
            ok, raw, index, stamp = source.read()
            if not ok:
                break
            first = (raw, index, stamp, time.monotonic())
        if first is None:
            report("@S", {"camera": {"ok": False, "error": "the camera delivered no frame"}})
        else:
            prepared = pipeline.prepare(first[0])
            frame_h, frame_w = prepared.shape[:2]
            fps = float(getattr(source, "fps", 30.0) or 30.0)
            channel.send(b"H", json.dumps({"width": frame_w, "height": frame_h, "fps": fps}).encode())
            encoder = subprocess.Popen(encoder_command(ffmpeg, frame_w, frame_h, fps),
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            writer = PreviewWriter(encoder, drop_late=True)

            def pump_video() -> None:
                while True:
                    chunk = encoder.stdout.read1(65536)
                    if not chunk:
                        if not stop.is_set():
                            report("@S", {"camera": {"ok": False, "error": "the video encoder (ffmpeg) stopped"}})
                        return
                    channel.send(b"V", chunk)

            def capture(item) -> None:
                try:
                    capture_frames(item)
                except Exception as error:  # noqa: BLE001 - a dead capture thread must not look like a frozen camera
                    report("@S", {"camera": {"ok": False, "error": f"capture failed: {error}"}})
                    stop.set()

            def capture_frames(item) -> None:
                while not stop.is_set():
                    raw, index, stamp, taken = item
                    prepared = pipeline.prepare(raw)
                    data = prepared.tobytes()  # copy now: vision may work on `prepared` meanwhile
                    writer.put(lambda: data)
                    frames.put((prepared, raw.shape[:2], index, stamp, taken))
                    stats["captured"] += 1
                    ok, raw, index, stamp = camera["source"].read()
                    if not ok and args.camera.startswith("file:"):  # loop a test video
                        camera["source"].close()
                        camera["source"], _ = open_camera(args.camera, width, height, config["input"].get("lens_position"))
                        ok, raw, index, stamp = camera["source"].read()
                    if not ok:
                        report("@S", {"camera": {"ok": False, "error": "the camera stopped delivering frames"}})
                        stop.set()
                        return
                    item = (raw, index, stamp, time.monotonic())

            threading.Thread(target=pump_video, daemon=True).start()
            threading.Thread(target=capture, args=(first,), daemon=True).start()

    motors = controller = manual = None
    auto_log = None
    if bridge is not None and source is not None and args.auto and "auto" in config:
        # Debug trail of every auto decision and each change of what vision sees (one JSON per line).
        auto_log = open(AUTO_LOG, "a", buffering=1, encoding="utf-8")
        auto_log.write(json.dumps({"kind": "session_start", "wall": time.strftime("%Y-%m-%d %H:%M:%S")}) + "\n")

        def log_event(event):
            report("@E", event)
            auto_log.write(json.dumps({"wall": time.strftime("%H:%M:%S"), **event}, default=str) + "\n")
            if event.get("kind") == "move_done" and event.get("rotated_deg") is not None:
                motors.report({"id": event.get("id"), "motor": event["motor"], "target_deg": event["target_deg"],
                               "rotated_deg": event["rotated_deg"], "stop_reason": event["stop_reason"],
                               "source": "auto"})
        motors = ServerMotors(bridge.address, vision_motors=[config["auto"]["table_motor"]],
                              expect_fake=args.fake)
        controller = AutoController(config["auto"], motors, pipeline.reset, log_event)
        manual = ManualVisionTurns(controller.cfg, motors, log_event)

    seq = 0
    last_seen = None
    hold_frames = config["stability"].get("hold_frames", 0)
    last_card, missed = None, 0
    last_status = 0.0
    window = []
    vision_was_on = vision_on.is_set()
    last_processed = time.monotonic()
    vision_errors = 0
    try:
        while not stop.is_set() and not channel.broken.is_set():
            item = frames.take(0.25)
            now = time.monotonic()
            if vision_on.is_set() and not vision_was_on:
                # Resuming: frames from before the pause must not count as motion or as a held pose.
                pipeline.reset()
                last_card, missed, last_processed = None, 0, now
                if controller is not None:
                    controller.vision_resumed(now)
            vision_was_on = vision_on.is_set()
            if controller is not None:
                # Motor events and timeouts every pass, not only on processed frames.
                for event in motors.events(time.monotonic()):
                    kind = event.get("event")
                    if kind == "auto":
                        controller.set_enabled(bool(event.get("on")), time.monotonic())
                    elif kind in ("connected", "lost"):
                        detail = {"kind": f"motor_server_{kind}"}
                        if event.get("reason"):
                            detail["reason"] = event["reason"]
                        report("@E", detail)
                    else:
                        controller.handle_event(event, time.monotonic())
                        manual.handle_event(event, time.monotonic())
                if not vision_on.is_set():
                    # Nobody is watching the table: camera-stopped turns must not run on to their time limit.
                    controller.abort_camera_move("vision_paused", now)
                    manual.abort_all("vision_paused", now)
                elif now - last_processed > VISION_STALL_S:
                    controller.abort_camera_move("vision_stalled", now)
                    manual.abort_all("vision_stalled", now)
                controller.check_deadline(time.monotonic())
            if item is not None and vision_on.is_set():
                prepared, raw_shape, index, stamp, taken = item
                try:
                    _, observation = pipeline.process(prepared, index, stamp, prepared_from=raw_shape)
                except Exception as error:  # noqa: BLE001 - one bad frame must not end the session
                    vision_errors += 1
                    if vision_errors in (1, 10) or vision_errors % 100 == 0:
                        report("@S", {"vision_error": f"{type(error).__name__}: {error}", "count": vision_errors})
                    continue
                last_processed = time.monotonic()
                if motors is not None:
                    motors.watching(last_processed)
                seq += 1
                stats["processed"] += 1
                stats["vision_ms"] = observation.processing_ms
                if controller is not None:
                    controller.observe(observation.stable_card_pose.value, observation.card_detected,
                                       observation.card_axis_angle_deg, taken,
                                       frame_pose=observation.card_pose.value if observation.card_pose else None,
                                       card_quad=observation.card_quad)
                    pipeline.card_hint = controller.card_hint
                    manual.observe(observation.card_detected, observation.card_axis_angle_deg, taken,
                                   observation.card_pose.value if observation.card_pose else None)
                    seen = (observation.stable_card_pose.value, observation.card_detected,
                            None if observation.card_axis_angle_deg is None else round(observation.card_axis_angle_deg / 5) * 5,
                            controller.status_text)
                    if seen != last_seen:  # only changes: pose, card present, angle (5 deg steps), controller state
                        last_seen = seen
                        auto_log.write(json.dumps({"wall": time.strftime("%H:%M:%S"), "kind": "seen",
                                                   "pose": seen[0], "card": seen[1],
                                                   "angle": observation.card_axis_angle_deg, "auto": seen[3]}) + "\n")
                control_text = (manual.status_text or controller.status_text) if controller is not None else None
                data = overlay(observation, seq, taken, control_text, gripper_axis)
                if data["card"] is not None:
                    last_card, missed = {k: data[k] for k in ("card", "chip", "chip_detected", "axis_deg")}, 0
                else:
                    missed += 1
                    if last_card is not None and missed <= hold_frames:
                        data.update(last_card, held=True)  # a missed detection: the card is still there
                channel.send(b"O", json.dumps(data).encode(), wait=False)
            if now - last_status >= 1.0:
                window.append((now, stats["captured"], stats["processed"]))
                window[:] = window[-4:]
                t0, c0, p0 = window[0]
                span = max(now - t0, 1e-6)
                # No camera at all: leave the fps out, so the console keeps showing why (not just "0 fps").
                measured = len(window) > 1 and source is not None
                report("@S", {"pi": {"ok": True, **pi_health()},
                              "camera_fps": round((stats["captured"] - c0) / span, 1) if measured else None,
                              "vision_fps": round((stats["processed"] - p0) / span, 1) if measured else None,
                              "vision_ms": round(stats["vision_ms"], 1), "vision_enabled": vision_on.is_set(),
                              "encoder_dropped": writer.dropped if writer is not None else None,
                              "video": channel.mode})
                last_status = now
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        frames.close()
        if controller is not None and controller.move is not None:
            motors.stop(controller.move["id"])
        if manual is not None:
            for turn_id in list(manual.turns):
                motors.stop(turn_id)
        if motors is not None:
            motors.close()
        if bridge is not None:
            stop.set()  # the retry thread must not start a server again after this
            bridge.close()
        if encoder is not None:
            try:
                writer.close(timeout=0.5)
            except (OSError, ValueError):
                pass
            encoder.terminate()
            try:
                encoder.wait(timeout=2)
            except subprocess.TimeoutExpired:
                encoder.kill()
        if camera["source"] is not None:
            camera["source"].close()
        finished.set()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=HERE / "config_turntable.yaml")
    parser.add_argument("--camera", default="auto", help="auto | picamera | usb:N | file:PATH | demo | none")
    parser.add_argument("--serial", default="auto", help="Arduino serial port or auto")
    parser.add_argument("--fake", action="store_true", help="simulated Arduino")
    parser.add_argument("--no-motors", dest="motors", action="store_false")
    parser.add_argument("--no-auto", dest="auto", action="store_false", help="no vision auto mode / camera stops")
    parser.add_argument("--no-vision", dest="vision", action="store_false", help="start with vision paused")
    args = parser.parse_args(argv)
    os.chdir(HERE)
    try:
        return run(args)
    except (OSError, ValueError) as error:
        report("@S", {"fatal": str(error)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
