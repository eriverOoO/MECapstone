"""Stream annotated camera frames as MPEG-TS on stdout, or measure the Pi locally."""

import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
from time import monotonic, perf_counter

import cv2
import numpy as np

from cardvision.config import load_config
from cardvision.sources import CameraSource, PiCameraSource, VideoSource, write_image
from cardvision.auto import AutoController, ManualVisionTurns, ServerMotors, wrap_axis_delta
from cardvision.motors import load_motor_config
from cardvision.vision.pipeline import VisionPipeline


POSE_HINTS = {
    "no_card": "Card outline missing",
    "ambiguous_card": "Multiple outlines",
    "low_image_quality": "Check focus / glare",
    "motion_or_first_frame": "Hold card still",
    "weak_chip_candidate": "Chip detail too weak",
    "ambiguous_chip_candidates": "Multiple chip candidates",
    "card_off_axis": "Align card horizontally or vertically",
    "chip_near_center": "Chip position uncertain",
    "chip_position_unconfirmed": "Candidate outside confirmed chip zone",
    "chip_unconfirmed": "Chip not confirmed",
}


def encoder_command(ffmpeg, width, height, fps, *, live):
    timing = ["-use_wallclock_as_timestamps", "1"] if live else []
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "warning",
            "-f", "rawvideo", "-pixel_format", "bgr24", "-video_size", f"{width}x{height}",
            "-framerate", str(fps), *timing, "-i", "pipe:0",
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p", "-fps_mode", "vfr",
            "-g", "15", "-crf", "23", "-maxrate", "2M", "-bufsize", "400k", "-flush_packets", "1",
            "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"]


class PreviewWriter:
    """Feeds the encoder from its own thread so a slow network never stalls vision and motor control.

    Live: only the newest frame waits; older ones are dropped (the viewer just skips them).
    File sources keep every frame (blocking writes), so recordings stay complete.
    """

    def __init__(self, encoder, *, drop_late: bool):
        self.encoder, self.drop_late = encoder, drop_late
        self.condition = threading.Condition()
        self.pending = None
        self.closed = False
        self.error: BaseException | None = None
        self.dropped = 0
        self.thread = threading.Thread(target=self._run, name="preview-encoder", daemon=True)
        if drop_late:
            self.thread.start()

    def put(self, render) -> None:
        """render() returns the frame bytes; it runs on the writer thread when live."""
        if self.error is not None:
            raise self.error
        if not self.drop_late:
            self.encoder.stdin.write(render())
            return
        with self.condition:
            if self.pending is not None:
                self.dropped += 1
            self.pending = render
            self.condition.notify()

    def _run(self) -> None:
        while True:
            with self.condition:
                while self.pending is None and not self.closed:
                    self.condition.wait()
                if self.pending is None:
                    return
                render, self.pending = self.pending, None
            try:
                self.encoder.stdin.write(render())
            except (OSError, ValueError) as error:  # viewer closed: BrokenPipeError
                self.error = error
                return

    def close(self, timeout: float = 2.0) -> None:
        with self.condition:
            self.closed = True
            self.condition.notify()
        if self.thread.is_alive():
            self.thread.join(timeout)
        if self.error is not None:
            raise self.error


def draw_axis_guides(image, observation, gripper_axis):
    height, width = image.shape[:2]
    center = np.array([width // 2, height // 2])
    radius = .4 * min(height, width)
    for axis in ((radius, 0), (0, radius)):
        start, end = np.rint([center - axis, center + axis]).astype(int)
        cv2.line(image, start, end, (65, 69, 73), 3, cv2.LINE_AA)
        cv2.line(image, start, end, (205, 208, 211), 1, cv2.LINE_AA)

    if gripper_axis is not None:
        theta = math.radians(gripper_axis % 180)
        offset = radius * np.array([math.cos(theta), math.sin(theta)])
        start, end = np.rint([center - offset, center + offset]).astype(int)
        cv2.line(image, start, end, (50, 200, 255), 2, cv2.LINE_AA)

    if observation is None or observation.card_quad is None or observation.card_axis_angle_deg is None:
        return "Waiting for card outline" if observation is not None else None

    corners = observation.card_quad
    start, end = np.rint([(corners[0] + corners[3]) / 2, (corners[1] + corners[2]) / 2]).astype(int)
    cv2.line(image, start, end, (50, 52, 53), 4, cv2.LINE_AA)
    cv2.line(image, start, end, (255, 228, 60), 2, cv2.LINE_AA)

    angle = observation.card_axis_angle_deg
    reference = min((0, 90), key=lambda axis: abs(wrap_axis_delta(axis - angle)))
    label = "H" if reference == 0 else "V"
    detail = f"Card axis {angle:.1f} deg   |   To {label} {wrap_axis_delta(reference - angle):+.1f} deg"
    if gripper_axis is not None:
        detail += f"   |   To gripper {wrap_axis_delta(gripper_axis - angle):+.1f} deg"
    return detail


def annotate(frame, observation, capture_clock, wait_ms, control_text=None, gripper_axis=None):
    image = frame.copy()
    axis_detail = draw_axis_guides(image, observation, gripper_axis)
    if observation is not None:
        if observation.card_quad is not None:
            cv2.polylines(image, [np.rint(observation.card_quad).astype(np.int32)], True, (255, 190, 65), 2)
        if observation.chip_polygon is not None:
            color = (85, 230, 110) if observation.chip_detected else (55, 185, 250)
            cv2.polylines(image, [np.rint(observation.chip_polygon).astype(np.int32)], True, color, 2)
        stable = observation.stable_card_pose.value
        heading = f"{stable}   |   Frame: {observation.card_pose.value}"
        if stable == "UNKNOWN":
            hint = ("Waiting for consistent frames" if observation.card_pose.value != "UNKNOWN"
                    else POSE_HINTS.get(observation.pose_reason))
            if hint:
                heading += f"   |   {hint}"
        detail = f"Pi {capture_clock}   Read wait {wait_ms:.0f} ms   Vision {observation.processing_ms:.0f} ms"
        detail += f"   Chip {observation.chip_presence}"
        if observation.chip_presence == "PRESENT" and observation.chip_direction_deg is not None:
            detail += f" at {observation.chip_direction_deg:.0f} deg"
    else:
        heading = "Camera preview"
        detail = f"Pi {capture_clock}   Read wait {wait_ms:.0f} ms"
    cv2.rectangle(image, (0, 0), (image.shape[1], 74 if control_text is None else 100), (20, 36, 43), -1)
    cv2.putText(image, heading, (14, 28), cv2.FONT_HERSHEY_SIMPLEX, .72, (225, 255, 250), 2, cv2.LINE_AA)
    cv2.putText(image, detail, (14, 56), cv2.FONT_HERSHEY_SIMPLEX, .55, (220, 225, 225), 1, cv2.LINE_AA)
    if control_text is not None:
        cv2.putText(image, f"Turntable: {control_text}", (14, 84), cv2.FONT_HERSHEY_SIMPLEX, .55,
                    (120, 220, 255), 1, cv2.LINE_AA)
    if axis_detail is not None:
        (text_width, text_height), baseline = cv2.getTextSize(axis_detail, cv2.FONT_HERSHEY_SIMPLEX, .55, 1)
        bottom = image.shape[0] - 14
        cv2.rectangle(image, (6, bottom - text_height - 6), (text_width + 22, bottom + baseline + 4),
                      (20, 36, 43), -1)
        cv2.putText(image, axis_detail, (14, bottom), cv2.FONT_HERSHEY_SIMPLEX, .55,
                    (255, 228, 60), 1, cv2.LINE_AA)
    return image


def run(args):
    config = load_config(args.config)
    gripper_axis = args.gripper_axis if args.gripper_axis is not None else config.get("auto", {}).get("gripper_axis_deg")
    if gripper_axis is not None and (not isinstance(gripper_axis, (int, float)) or not math.isfinite(gripper_axis)):
        raise ValueError("Gripper axis must be a finite angle in degrees")
    if args.chip_model is not None:
        config["chip"]["learned_model"] = str(args.chip_model.resolve())
    if args.background_image is not None:
        config["card"]["background"]["reference_image"] = str(args.background_image.resolve())
    if args.motors and args.gripper_axis is not None:
        if "auto" not in config or args.table_image_sign is None:
            raise ValueError("For motor alignment, set the observed direction with --table-image-sign")
        config["auto"].update(gripper_axis_deg=args.gripper_axis, table_positive_image_sign=args.table_image_sign)
    width = config["input"]["width"]
    height = config["input"].get("height")
    pipeline = None if args.without_vision or args.capture_empty is not None else VisionPipeline(config)
    if pipeline is not None and pipeline.pose_stabilizer is None:
        raise ValueError("Live preview requires a card pose profile, such as config_turntable.yaml")
    if args.motors and pipeline is None:
        raise ValueError("--motors needs vision; remove --without-vision")
    if args.motors and "auto" not in config:
        raise ValueError("--motors needs an auto section in the config")
    encoding = not args.benchmark and args.capture_empty is None
    ffmpeg = shutil.which("ffmpeg") if encoding else None
    if encoding and not ffmpeg:
        raise OSError("FFmpeg is required on the Pi (sudo apt install ffmpeg)")
    if args.picamera:
        source = PiCameraSource(width, height, low_latency=True, autofocus=True)
    elif args.camera is not None:
        source = CameraSource(args.camera, width, height=height, low_latency=True)
    else:
        source = VideoSource(args.source)

    if args.capture_empty is not None:
        try:
            frames = []
            for index in range(35):
                ok, frame, _, _ = source.read()
                if not ok:
                    raise OSError("Could not read a complete empty-stage sample")
                if index >= 30:
                    frames.append(frame.copy())
            write_image(args.capture_empty, np.median(frames, axis=0).astype(np.uint8))
        finally:
            source.close()
        print(f"Saved empty stage to {args.capture_empty}")
        return

    motors = controller = manual = None
    if args.motors:
        def log_event(event):
            print(json.dumps(event), file=sys.stderr, flush=True)  # stdout carries the video
            if event.get("kind") == "move_done" and event.get("rotated_deg") is not None:
                motors.report({"id": event.get("id"), "motor": event["motor"], "target_deg": event["target_deg"],
                               "rotated_deg": event["rotated_deg"], "stop_reason": event["stop_reason"],
                               "source": "auto"})

        address = load_motor_config()["listen"] if args.motors == "default" else args.motors
        # Offers camera stops for the table, so the panel can send camera-stopped turns too.
        motors = ServerMotors(address, vision_motors=[config["auto"]["table_motor"]])
        controller = AutoController(config["auto"], motors, pipeline.reset, log_event)
        manual = ManualVisionTurns(controller.cfg, motors, log_event)
    encoder = writer = None
    count = 0
    started = monotonic()
    read_total_ms = 0.0
    vision_total_ms = 0.0
    pose_counts = Counter()
    pose_reasons = Counter()
    try:
        while not args.max_frames or count < args.max_frames:
            read_start = perf_counter()
            ok, raw, index, timestamp = source.read()
            read_time = monotonic()
            wait_ms = (perf_counter() - read_start) * 1000
            if not ok:
                break
            capture_clock = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            frame, observation = pipeline.process(raw, index, timestamp) if pipeline is not None else (raw, None)
            if controller is not None:
                # Motor events first: a frame read before DONE must not count as settled.
                for event in motors.events(monotonic()):
                    kind = event.get("event")
                    if kind == "auto":
                        controller.set_enabled(bool(event.get("on")), monotonic())
                    elif kind in ("connected", "lost"):
                        log_event({"kind": f"motor_server_{kind}", "address": address})
                    else:
                        controller.handle_event(event, monotonic())
                        manual.handle_event(event, monotonic())
                controller.observe(observation.stable_card_pose.value, observation.card_detected,
                                   observation.card_axis_angle_deg, read_time,
                                   frame_pose=observation.card_pose.value if observation.card_pose else None,
                                   card_quad=observation.card_quad)
                pipeline.card_hint = controller.card_hint
                manual.observe(observation.card_detected, observation.card_axis_angle_deg, read_time,
                               observation.card_pose.value if observation.card_pose else None)
                motors.watching()
            read_total_ms += wait_ms
            if observation is not None:
                vision_total_ms += observation.processing_ms
            count += 1
            if args.benchmark:
                if observation is not None:
                    pose_counts[observation.stable_card_pose.value] += 1
                    pose_reasons[observation.pose_reason] += 1
                continue
            if encoder is None:
                frame_height, frame_width = frame.shape[:2]
                encoder = subprocess.Popen(encoder_command(ffmpeg, frame_width, frame_height, source.fps,
                                                           live=args.source is None),
                                           stdin=subprocess.PIPE)
                writer = PreviewWriter(encoder, drop_late=args.source is None)
            control_text = None
            if controller is not None:
                control_text = manual.status_text or controller.status_text
            writer.put(lambda frame=frame, observation=observation, capture_clock=capture_clock,
                       wait_ms=wait_ms, control_text=control_text:
                       annotate(frame, observation, capture_clock, wait_ms, control_text,
                                gripper_axis).tobytes())
        if count == 0:
            raise OSError("Could not read a camera frame")
        if args.benchmark:
            report = {"frames": count, "loop_fps": round(count / (monotonic() - started), 2),
                      "mean_read_wait_ms": round(read_total_ms / count, 2),
                      "mean_vision_ms": round(vision_total_ms / count, 2) if pipeline is not None else None}
            if pipeline is not None:
                report.update(stable_poses=pose_counts, pose_reasons=pose_reasons)
            print(json.dumps(report))
        if encoder is not None:
            writer.close()
            encoder.stdin.close()
            if encoder.wait(timeout=4):
                raise OSError("FFmpeg could not encode the camera stream")
    finally:
        if controller is not None and controller.move is not None:
            motors.stop(controller.move["id"])
        if manual is not None:
            for turn_id in list(manual.turns):
                motors.stop(turn_id)
        if motors is not None:
            motors.close()
        if encoder is not None and encoder.poll() is None:
            encoder.terminate()
            try:
                encoder.wait(timeout=2)
            except subprocess.TimeoutExpired:
                encoder.kill()
                encoder.wait()
            encoder.stdin.close()
        source.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--picamera", action="store_true")
    inputs.add_argument("--camera", type=int)
    inputs.add_argument("--source", type=Path, help="Video file for local testing")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config_turntable.yaml"))
    parser.add_argument("--chip-model", type=Path, help="Use a trained turntable contact model as a second detector")
    parser.add_argument("--background-image", type=Path, help="Empty turntable captured with the same camera framing")
    parser.add_argument("--capture-empty", type=Path, help="Save an empty turntable reference and exit")
    parser.add_argument("--gripper-axis", type=float, metavar="DEG",
                        help="Calibrated gripper direction in the processed camera image; with motors, align only")
    parser.add_argument("--table-image-sign", type=int, choices=(-1, 1),
                        help="Sign of image angle change when the table motor is sent +1")
    parser.add_argument("--without-vision", action="store_true", help="Use the same capture and encoder for comparison")
    parser.add_argument("--benchmark", action="store_true", help="Measure capture and vision without the encoder or network")
    parser.add_argument("--max-frames", type=int, default=0, help="0 = continuous stream or 150 frames for a benchmark")
    parser.add_argument("--motors", nargs="?", const="default", metavar="HOST:PORT",
                        help="Join motor_server.py for vision auto mode (turn it on with: motorctl.py auto on)")
    args = parser.parse_args()
    if args.max_frames < 0:
        parser.error("--max-frames must be nonnegative")
    if args.gripper_axis is not None and not math.isfinite(args.gripper_axis):
        parser.error("--gripper-axis must be finite")
    if args.source is not None and args.motors:
        parser.error("Recorded video cannot control motors")
    if args.capture_empty is not None and (args.motors or args.benchmark or args.background_image):
        parser.error("--capture-empty is a separate capture mode")
    if args.benchmark and not args.max_frames and not args.motors:
        args.max_frames = 150  # with --motors, 0 keeps controlling without a video stream

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        run(args)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, ImportError, RuntimeError, TimeoutError, cv2.error, subprocess.TimeoutExpired) as error:
        print(f"Camera preview: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
