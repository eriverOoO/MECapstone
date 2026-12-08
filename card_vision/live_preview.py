"""Stream annotated camera frames as MPEG-TS on stdout, or measure the Pi locally."""

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from time import monotonic, perf_counter

import cv2
import numpy as np

from cardvision.config import load_config
from cardvision.sources import CameraSource, PiCameraSource, VideoSource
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


def annotate(frame, observation, capture_clock, wait_ms):
    image = frame.copy()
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
    else:
        heading = "Camera preview"
        detail = f"Pi {capture_clock}   Read wait {wait_ms:.0f} ms"
    cv2.rectangle(image, (0, 0), (image.shape[1], 74), (20, 36, 43), -1)
    cv2.putText(image, heading, (14, 28), cv2.FONT_HERSHEY_SIMPLEX, .72, (225, 255, 250), 2, cv2.LINE_AA)
    cv2.putText(image, detail, (14, 56), cv2.FONT_HERSHEY_SIMPLEX, .55, (220, 225, 225), 1, cv2.LINE_AA)
    return image


def run(args):
    config = load_config(args.config)
    width = config["input"]["width"]
    height = config["input"].get("height")
    pipeline = None if args.without_vision else VisionPipeline(config)
    if pipeline is not None and pipeline.pose_stabilizer is None:
        raise ValueError("Live preview requires a card pose profile, such as config_turntable.yaml")
    ffmpeg = None if args.benchmark else shutil.which("ffmpeg")
    if not args.benchmark and not ffmpeg:
        raise OSError("FFmpeg is required on the Pi (sudo apt install ffmpeg)")
    if args.picamera:
        source = PiCameraSource(width, height, low_latency=True, autofocus=True)
    elif args.camera is not None:
        source = CameraSource(args.camera, width, height=height, low_latency=True)
    else:
        source = VideoSource(args.source)

    encoder = None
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
            wait_ms = (perf_counter() - read_start) * 1000
            if not ok:
                break
            capture_clock = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            frame, observation = pipeline.process(raw, index, timestamp) if pipeline is not None else (raw, None)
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
            encoder.stdin.write(annotate(frame, observation, capture_clock, wait_ms).tobytes())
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
            encoder.stdin.close()
            if encoder.wait(timeout=4):
                raise OSError("FFmpeg could not encode the camera stream")
    finally:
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
    parser.add_argument("--without-vision", action="store_true", help="Use the same capture and encoder for comparison")
    parser.add_argument("--benchmark", action="store_true", help="Measure capture and vision without the encoder or network")
    parser.add_argument("--max-frames", type=int, default=0, help="0 = continuous stream or 150 frames for a benchmark")
    args = parser.parse_args()
    if args.max_frames < 0:
        parser.error("--max-frames must be nonnegative")
    if args.benchmark and not args.max_frames:
        args.max_frames = 150

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        run(args)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, ImportError, RuntimeError, cv2.error, subprocess.TimeoutExpired) as error:
        print(f"Camera preview: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
