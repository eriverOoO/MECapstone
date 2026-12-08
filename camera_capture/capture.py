"""USB camera preview and C-key capture, without ROS or vehicle control."""

import argparse
from datetime import datetime
from pathlib import Path
import sys

import cv2


WINDOW_NAME = "Camera | C: capture | Q / Esc: quit"


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def camera_index(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("camera index must be zero or greater")
    return number


def save_frame(frame, output_dir):
    """Encode first, then write using Python for Windows Unicode path support."""
    ok, encoded = cv2.imencode(".png", frame)
    if not ok:
        raise OSError("PNG encoding failed")
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"capture_{datetime.now():%Y%m%d_%H%M%S_%f}.png"
    # Exclusive creation prevents accidental overwrites of existing captures.
    with path.open("xb") as image:
        image.write(encoded.tobytes())
    return path


def run(args):
    cap = None
    try:
        # DirectShow works with many USB webcams on Windows; keep a fallback.
        backends = [cv2.CAP_DSHOW, cv2.CAP_ANY] if sys.platform == "win32" else [cv2.CAP_ANY]
        for backend in backends:
            cap = cv2.VideoCapture(args.camera, backend)
            if cap.isOpened():
                break
            cap.release()
        if not cap.isOpened():
            print(
                f"Cannot open camera {args.camera}. Try --camera 1 or --camera 2.\n"
                "Check the USB connection, camera permissions, and other camera apps.",
                file=sys.stderr,
            )
            return 1

        cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
        output_dir = args.output.expanduser().resolve()
        cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
        print(f"Camera: {args.camera} | Save folder: {output_dir}")
        print("Focus the preview window. C: save PNG | Q / Esc / close window: quit")

        while True:
            ok, frame = cap.read()
            if not ok or frame is None:
                print("Camera frame read failed. Check the connection and camera index.", file=sys.stderr)
                return 1
            cv2.imshow(WINDOW_NAME, frame)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("c"), ord("C")):
                try:
                    print(f"Saved: {save_frame(frame, output_dir)}")
                except (OSError, cv2.error) as error:
                    print(f"Capture could not be saved: {error}", file=sys.stderr)
            elif key in (ord("q"), ord("Q"), 27):
                return 0
            if cv2.getWindowProperty(WINDOW_NAME, cv2.WND_PROP_VISIBLE) < 1:
                return 0
    except KeyboardInterrupt:
        return 0
    except (OSError, cv2.error) as error:
        print(f"Camera error: {error}", file=sys.stderr)
        return 1
    finally:
        if cap is not None:
            cap.release()
        cv2.destroyAllWindows()


def main():
    parser = argparse.ArgumentParser(description="Preview a USB camera and press C to save a PNG.")
    parser.add_argument("--camera", type=camera_index, default=0, help="camera index (default: 0)")
    parser.add_argument("--width", type=positive_int, default=640, help="requested width (default: 640)")
    parser.add_argument("--height", type=positive_int, default=480, help="requested height (default: 480)")
    parser.add_argument(
        "--output", type=Path, default=Path(__file__).resolve().parent / "captures",
        help="save folder (default: camera_capture/captures)",
    )
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
