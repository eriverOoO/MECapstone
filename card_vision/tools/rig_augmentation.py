"""Synthetic camera effects for a turntable covered with clear tape."""
from dataclasses import dataclass

import cv2
import numpy as np


SCENES = ("clean", "taped_floor", "through_tape", "glare", "mixed")
SIZE = (960, 540)
CORNERS = np.float32([[0, 0], [383, 0], [383, 241], [0, 241]])
YY, XX = np.ogrid[:SIZE[1], :SIZE[0]]


@dataclass
class RigScene:
    frame: np.ndarray
    reference: np.ndarray
    transform: np.ndarray
    empty_frame: np.ndarray | None


def light_patch(rng, x, y, strong=False):
    angle = rng.uniform(-np.pi, np.pi)
    dx, dy = XX - x, YY - y
    u = dx * np.cos(angle) + dy * np.sin(angle)
    v = -dx * np.sin(angle) + dy * np.cos(angle)
    width = rng.uniform(14, 57) if strong else rng.uniform(27, 83)
    height = rng.uniform(5, 25) if strong else rng.uniform(7, 34)
    return np.exp(-.5 * ((u / width) ** 2 + (v / height) ** 2)).astype(np.float32)


def tape_surface(image, rng, stage=None, strips=1):
    result = image.copy()
    for _ in range(strips):
        x = int(rng.integers(294, 645))
        slant = int(rng.integers(-112, 124))
        width = int(rng.integers(22, 102))
        left, right = min(x, x + slant) - 4, max(x, x + slant) + width + 5
        area = np.s_[107:478, left:right]
        corners = np.int32([[x, 111], [x + width, 111], [x + width + slant, 472], [x + slant, 472]]) - [left, 107]
        corners = corners.astype(np.int32)
        mask = np.zeros(result[area].shape[:2], np.uint8)
        cv2.fillConvexPoly(mask, corners, 255, cv2.LINE_AA)
        border = np.zeros_like(mask)
        cv2.polylines(border, [corners], True, 255, int(rng.integers(1, 4)), cv2.LINE_AA)
        if stage is not None:
            mask = cv2.bitwise_and(mask, stage[area])
            border = cv2.bitwise_and(border, stage[area])
        fog = mask.astype(np.float32) / 255 * rng.uniform(.05, .23)
        edge = border.astype(np.float32) / 255 * rng.uniform(.08, .48)
        alpha = np.maximum(fog, edge)[..., None]
        result[area] = np.uint8(np.clip(result[area] * (1 - alpha) + (232, 241, 245) * alpha, 0, 255))
    return result


def render_scene(card, rng, angle, scenario, chip_center=None, *, include_empty=False):
    width, height = SIZE
    center = (480, 294)
    floor = int(rng.integers(113, 181))
    background = np.full((height, width, 3), floor, np.uint8)
    cv2.rectangle(background, (252, 112), (708, 472), (floor + 11,) * 3, -1)
    rim = int(rng.integers(151, 177))
    cv2.circle(background, center, rim, (93, 98, 100), 3, cv2.LINE_AA)
    stage = np.zeros((height, width), np.uint8)
    cv2.circle(stage, center, rim - 5, 255, -1, cv2.LINE_AA)
    level = int(np.clip(floor + rng.integers(-21, 25), 72, 206))
    background[stage > 0] = (level - 2, level, level + 1)
    if scenario != "clean":
        background = tape_surface(background, rng, stage, strips=int(rng.integers(2, 6)))
        highlight = light_patch(rng, *center) * (stage.astype(np.float32) / 255) * rng.uniform(17, 88)
        background = np.uint8(np.clip(background.astype(np.float32) + highlight[..., None], 0, 255))

    theta = np.radians(angle)
    rotation = np.array([[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]])
    corners = (CORNERS - [191.5, 120.5]) @ rotation.T * rng.uniform(.43, .69)
    corners[:, 1] *= rng.uniform(.80, 1.05)
    corners += rng.uniform(-7, 7, (4, 2)) + center + rng.uniform(-24, 24, 2)
    matrix = cv2.getPerspectiveTransform(CORNERS, corners.astype(np.float32))
    frame = background.copy()
    if scenario in ("glare", "mixed"):
        shadow = np.zeros(stage.shape, np.uint8)
        cv2.fillConvexPoly(shadow, np.round(corners + [4, 6]).astype(np.int32), 110)
        shade = cv2.GaussianBlur(shadow, (13, 13), 0).astype(np.float32) / 255
        frame = np.uint8(frame * (1 - shade[..., None]))
    cv2.warpPerspective(card, matrix, SIZE, frame, borderMode=cv2.BORDER_TRANSPARENT)

    if scenario in ("through_tape", "mixed"):
        # Foreground film stays in the same place in the scene and the empty reference.
        state = rng.bit_generator.state
        frame = tape_surface(frame, rng, strips=2)
        rng.bit_generator.state = state
        background = tape_surface(background, rng, strips=2)

    empty = background.copy() if include_empty else None
    if scenario in ("glare", "mixed"):
        where = np.array(center, dtype=np.float32) + rng.uniform(-90, 90, 2)
        if chip_center is not None and rng.random() < .45:
            where = cv2.perspectiveTransform(np.float32([[chip_center]]), matrix)[0, 0] + rng.uniform(-22, 22, 2)
        glare = light_patch(rng, *where, strong=True) * rng.uniform(55, 255)
        frame = np.uint8(np.clip(frame.astype(np.float32) + glare[..., None], 0, 255))
        if empty is not None:
            empty = np.uint8(np.clip(empty.astype(np.float32) + glare[..., None], 0, 255))
        background = np.uint8(np.clip(background.astype(np.float32) + (glare * .52)[..., None], 0, 255))

    offset = rng.uniform(-24, 32)
    gain = rng.uniform(.72, 1.23)
    photo = np.uint8(np.clip(np.arange(256) * gain + offset, 0, 255))
    reference_photo = np.uint8(np.clip(np.arange(256) * gain + offset + rng.uniform(-17, 17), 0, 255))
    frame, background = cv2.LUT(frame, photo), cv2.LUT(background, reference_photo)
    if empty is not None:
        empty = cv2.LUT(empty, photo)
    if scenario == "mixed" or rng.random() < .55:
        radius = 5 if scenario == "mixed" else 3
        sigma = rng.uniform(.55, 1.55)
        frame = cv2.GaussianBlur(frame, (radius, radius), sigma)
        background = cv2.GaussianBlur(background, (radius, radius), rng.uniform(.55, 1.35))
        if empty is not None:
            empty = cv2.GaussianBlur(empty, (radius, radius), sigma)
    if scenario == "mixed":
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(rng.integers(35, 81))])
        if ok:
            frame = cv2.imdecode(encoded, cv2.IMREAD_COLOR)
    return RigScene(frame, background, matrix, empty)
