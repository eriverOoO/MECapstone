"""Measure the camera's tilt from one photo of a card lying flat, and write input.stage_homography.

A camera that looks at the stage at an angle shortens the stage's far-near direction. A card
lying that way then looks less elongated than one lying across, and can be missed or read as
the other orientation. This tool finds the card, maps its four corners onto a true 85.6 x 54 mm
rectangle (same centre, same long-side length) and stores that perspective correction in the
config, so the pipeline sees the stage as if from straight above.

    python3 tools/calibrate_stage.py --picamera                   # Pi: grab a frame now
    python3 tools/calibrate_stage.py --image stage_with_card.jpg  # any saved frame
    add --dry-run to only print the result, --clear to remove the correction

Place one card flat near the middle of the stage, roughly along an image axis.
"""
import argparse
import copy
from pathlib import Path
import re
import sys

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cardvision.config import load_config  # noqa: E402
from cardvision.vision.card_detector import CardDetector  # noqa: E402
from cardvision.vision.geometry import order_quad  # noqa: E402
from cardvision.vision.pipeline import VisionPipeline  # noqa: E402

CARD_ASPECT = 85.6 / 54.0


def find_card(cfg: dict, frame: np.ndarray) -> np.ndarray:
    """Card corners in the prepared frame, with the aspect check relaxed (the tilt distorts it)."""
    card_cfg = copy.deepcopy(cfg["card"])
    card_cfg["aspect_tolerance"] = 0.8
    card_cfg["max_area_fraction"] = max(card_cfg["max_area_fraction"], 0.3)
    result = CardDetector(card_cfg).detect(frame)
    if result.quad is None:
        raise ValueError("no card found: put one card flat on the stage, fully visible")
    return order_quad(np.asarray(result.quad, np.float32))


def homography_for(quad: np.ndarray) -> np.ndarray:
    quad = order_quad(quad)
    long_side = max(np.linalg.norm(quad[1] - quad[0]), np.linalg.norm(quad[2] - quad[3]))
    axis = (quad[1] - quad[0]) + (quad[2] - quad[3])
    angle = np.arctan2(axis[1], axis[0])
    u = np.array([np.cos(angle), np.sin(angle)])
    v = np.array([-u[1], u[0]])
    half_l, half_s = long_side / 2, long_side / CARD_ASPECT / 2
    center = quad.mean(axis=0)
    target = np.float32([center - u * half_l - v * half_s, center + u * half_l - v * half_s,
                         center + u * half_l + v * half_s, center - u * half_l + v * half_s])
    # match corner order: quad[0]->quad[1] is a long side; the target's first edge is too
    if np.dot(quad[3] - quad[0], v) < 0:
        target = target[[3, 2, 1, 0]]
    return cv2.getPerspectiveTransform(np.float32(quad), target)


def write_config(path: Path, matrix) -> None:
    text = path.read_text(encoding="utf-8")
    value = "null" if matrix is None else "[" + ", ".join(
        "[" + ", ".join(f"{v:.9g}" for v in row) + "]" for row in np.asarray(matrix)) + "]"
    new, count = re.subn(r"(?m)^(\s*stage_homography:)[^#\n]*", lambda m: f"{m.group(1)} {value}  ", text)
    if count != 1:
        raise ValueError(f"{path}: needs exactly one 'stage_homography:' line under input")
    path.write_text(new, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--image", type=Path)
    source.add_argument("--picamera", action="store_true")
    source.add_argument("--clear", action="store_true", help="remove the correction")
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parents[1] / "config_turntable.yaml")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.clear:
        write_config(args.config, None)
        print("stage_homography cleared")
        return 0
    cfg = load_config(args.config)
    cfg["input"]["stage_homography"] = None  # measure on the raw (prepared) view
    if args.picamera:
        from cardvision.sources import PiCameraSource
        source = PiCameraSource(cfg["input"]["width"], cfg["input"].get("height"))
        try:
            for _ in range(10):  # let exposure settle
                ok, raw, _, _ = source.read()
        finally:
            source.close()
    else:
        raw = cv2.imread(str(args.image))
        if raw is None:
            raise SystemExit(f"cannot read {args.image}")
    frame = VisionPipeline(cfg).prepare(raw)
    try:
        quad = find_card(cfg, frame)
    except ValueError as error:
        print(f"calibrate_stage: {error}", file=sys.stderr)
        return 1
    sides = [np.linalg.norm(quad[(i + 1) % 4] - quad[i]) for i in range(4)]
    seen = (sides[0] + sides[2]) / (sides[1] + sides[3])
    matrix = homography_for(quad)
    print(f"card corners {np.round(quad, 1).tolist()}")
    print(f"apparent aspect {seen:.3f} (true {CARD_ASPECT:.3f}); far/near edge ratio "
          f"{min(sides[0], sides[2]) / max(sides[0], sides[2]):.3f}")
    if args.dry_run:
        print(np.round(matrix, 6).tolist())
        return 0
    write_config(args.config, matrix.tolist())
    print(f"stage_homography written to {args.config}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
