import cv2
import numpy as np
from ..models import CardPose, Status

INLET = {"right": (1., 0.), "left": (-1., 0.), "up": (0., -1.), "down": (0., 1.)}


def order_quad(points: np.ndarray) -> np.ndarray:
    """Cyclic quad with the first edge along the long side (no 180° claim)."""
    points = np.asarray(points, np.float32).reshape(4, 2)
    center = points.mean(axis=0)
    points = points[np.argsort(np.arctan2(points[:, 1]-center[1], points[:, 0]-center[0]))]
    points = np.roll(points, -int(np.argmin(points.sum(axis=1))), axis=0)
    lengths = np.linalg.norm(np.roll(points, -1, axis=0) - points, axis=1)
    if lengths[0] + lengths[2] < lengths[1] + lengths[3]:
        points = np.roll(points, -1, axis=0)
    return points


def project(points: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    points = np.asarray(points, np.float64).reshape(-1, 2)
    homogeneous = np.column_stack((points, np.ones(len(points)))) @ np.asarray(matrix).T
    if np.any(np.abs(homogeneous[:, 2]) < 1e-8):
        raise ValueError("Point maps to infinity in stage homography")
    result = homogeneous[:, :2] / homogeneous[:, 2:]
    if not np.all(np.isfinite(result)):
        raise ValueError("Nonfinite stage coordinates")
    return result


def classify(quad: np.ndarray, chip_center: tuple[float, float], cfg: dict) -> tuple[Status, str]:
    """Classify in stage coordinates, independent of warp corner polarity."""
    try:
        points = project(np.vstack((quad, chip_center)), np.asarray(cfg["image_to_stage"]))
    except ValueError:
        return Status.UNKNOWN, "invalid_stage_projection"
    card, chip = points[:4], points[4]
    axis = ((card[1]-card[0]) + (card[2]-card[3])) / 2
    length = np.linalg.norm(axis)
    if length < 1e-6:
        return Status.UNKNOWN, "degenerate_card"
    inlet = np.array(INLET[cfg["inlet"]])
    alignment = abs(float(np.dot(axis / length, inlet)))
    if alignment < np.cos(np.radians(cfg["max_axis_angle_deg"])):
        return Status.UNKNOWN, "unexpected_card_axis"
    side = float(np.dot(chip-card.mean(axis=0), inlet)) / (length / 2)
    if abs(side) < cfg["center_dead_zone"]:
        return Status.UNKNOWN, "chip_near_center"
    return (Status.CORRECT, "chip_toward_inlet") if side > 0 else (Status.REVERSED, "chip_away_from_inlet")


def classify_pose(quad: np.ndarray, chip_center, chip_presence: str, cfg: dict) -> tuple[CardPose, str]:
    """Classify the long axis and chip polarity in the supplied coordinate system."""
    axis = ((quad[1] - quad[0]) + (quad[2] - quad[3])) / 2
    length = np.linalg.norm(axis)
    if length < 1e-6:
        return CardPose.UNKNOWN, "degenerate_card"
    unit = axis / length
    dimension = int(np.argmax(np.abs(unit)))
    if abs(unit[dimension]) < np.cos(np.radians(cfg["max_axis_angle_deg"])):
        return CardPose.UNKNOWN, "card_off_axis"
    if chip_presence == "NOT_DETECTED":
        pose = CardPose.BACK_HORIZONTAL if dimension == 0 else CardPose.BACK_VERTICAL
        return pose, "no_chip_candidate"
    if chip_presence != "PRESENT" or chip_center is None:
        return CardPose.UNKNOWN, "chip_unconfirmed"
    polarity = float(np.dot(np.asarray(chip_center) - quad.mean(axis=0), unit)) / (length / 2)
    if abs(polarity) < cfg["center_dead_zone"]:
        return CardPose.UNKNOWN, "chip_near_center"
    towards_positive = polarity * unit[dimension] > 0
    if dimension == 0:
        pose = CardPose.FRONT_RIGHT if towards_positive else CardPose.FRONT_LEFT
    else:
        pose = CardPose.FRONT_DOWN if towards_positive else CardPose.FRONT_UP
    return pose, "chip_confirmed"
