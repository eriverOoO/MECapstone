"""Digital-twin video of the vision auto mode for several card landings (no hardware).

The real control code runs unchanged: AutoController (decisions, camera stop) -> MotorBus
(the motor_server's protocol layer) -> FakeArduino (CardMotors.ino v8 timing, interlocks and
kill switch). Only the camera is simulated: a small world model of the card on the gimbal
(table yaw inside the flip roll) produces what the camera would report each frame -- pose,
long-axis angle, or nothing while the card is edge-on.

Deliberate imperfections, so the video shows what the control can and cannot correct:
  - the table really turns 6% faster than motors.json says (the camera stop absorbs it),
  - the flip turns 2% fast forward and 1% slow back (time-based: the error stays visible),
  - 0.5 deg noise on the measured card angle.

    python tools/simulate_auto.py --output auto_simulation.mp4
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import random
import shutil
import subprocess
import sys

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cardvision.auto import AutoController  # noqa: E402
from cardvision.config import load_config  # noqa: E402
from cardvision.motors import CommandError, FakeArduino, MotorBus, load_motor_config  # noqa: E402

W, H = 1280, 720
SIM_HZ, VIDEO_FPS = 15, 30           # 2x real time
CARD_L, CARD_W = 220.0, 220.0 / 1.586
CHIP = np.array([0.29 * CARD_L, -0.12 * CARD_W])   # chip centre on the front, card frame (x = long axis)
CHIP_SIZE = np.array([0.15 * CARD_L, 0.20 * CARD_W])
PLATE_R = 300
CENTER = np.array([360.0, 380.0])
TABLE_TRUE, FLIP_TRUE = 1.06, (1.02, 0.99)
FONT_PATHS = [Path("C:/Windows/Fonts/malgun.ttf"), Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf")]
DIR_TEXT = {"FRONT_DOWN": "아래", "FRONT_UP": "위", "FRONT_LEFT": "왼쪽", "FRONT_RIGHT": "오른쪽"}
POSE_TEXT = {"FRONT_DOWN": "앞면·칩 아래", "FRONT_UP": "앞면·칩 위", "FRONT_LEFT": "앞면·칩 왼쪽",
             "FRONT_RIGHT": "앞면·칩 오른쪽", "BACK_VERTICAL": "뒷면·세로", "BACK_HORIZONTAL": "뒷면·가로",
             "UNKNOWN": "판정 보류", None: "-"}

SCENARIOS = [  # (title, front up?, chip direction yaw deg in image coordinates (0 right, 90 down), kill at s)
    ("앞면 · 칩이 이미 아래", True, 93, None),
    ("앞면 · 칩 오른쪽 → +90°", True, 6, None),
    ("앞면 · 칩 왼쪽 → −90°", True, 184, None),
    ("앞면 · 칩 위 → 180°", True, 272, None),
    ("뒷면(세로) · 숨은 칩 아래 → 확인만", False, 88, None),
    ("뒷면(가로) · 숨은 칩 오른쪽 → 확인 후 +90°", False, 3, None),
    ("뒷면(세로) · 숨은 칩 위 → 확인 후 180°", False, 268, None),
    ("킬스위치: 회전 중에 누름", True, 272, 12.0),
]


def font(size: int, bold: bool = False):
    for path in FONT_PATHS:
        candidate = path.with_name("malgunbd.ttf") if bold and path.name == "malgun.ttf" else path
        if candidate.exists():
            return ImageFont.truetype(str(candidate), size)
    return ImageFont.load_default()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class BusMotors:
    """AutoController's Motors interface straight onto MotorBus (what motor_server does over TCP)."""

    def __init__(self, bus: MotorBus):
        self.bus = bus

    def turn(self, motor, direction, degrees, limit_factor):
        return self.bus.turn(motor, direction, degrees=degrees, limit_factor=limit_factor, source="auto",
                             stop="vision" if limit_factor > 1 else "time")

    def move(self, motor, position):
        return self.bus.move(motor, position, source="auto")

    def stop(self, turn_id):
        try:
            self.bus.stop(turn_id)
        except CommandError:
            pass


class World:
    """Card on the gimbal: table yaw (motor 0) inside the flip roll about the image x axis (motor 1)."""

    def __init__(self, arduino: FakeArduino, front_up: bool, chip_yaw: float, rng: random.Random):
        self.arduino, self.front_up, self.rng = arduino, front_up, rng
        self.yaw0 = chip_yaw              # card long axis (+x toward the chip) in the plate frame
        self.stable_pose, self.count, self.last_pose = None, 0, None

    def angles(self):
        return self.arduino.angle_now(0), self.arduino.angle_now(1), self.arduino.angle_now(2)

    def project(self, points: np.ndarray) -> tuple[np.ndarray, float]:
        """Card-frame points -> image (top view); also returns cos(flip)."""
        table, flip, _ = self.angles()
        yaw = math.radians(self.yaw0 + table)
        plate = points @ np.array([[math.cos(yaw), math.sin(yaw)], [-math.sin(yaw), math.cos(yaw)]])
        c = math.cos(math.radians(flip))
        return CENTER + plate * np.array([1.0, c]), c

    def chip_points(self) -> np.ndarray:
        # A card lying back up is turned over about its long axis: the chip sits at mirrored y.
        mirror = 1.0 if self.front_up else -1.0
        c = CHIP * np.array([1, mirror])
        half = CHIP_SIZE / 2
        return np.array([c + [-half[0], -half[1]], c + [half[0], -half[1]], c + half, c + [-half[0], half[1]]])

    def card_points(self) -> np.ndarray:
        return np.array([[-CARD_L / 2, -CARD_W / 2], [CARD_L / 2, -CARD_W / 2],
                         [CARD_L / 2, CARD_W / 2], [-CARD_L / 2, CARD_W / 2]])

    def front_visible(self) -> bool:
        _, c = self.project(np.zeros((1, 2)))
        return (c > 0) == self.front_up

    def observe(self):
        """What the camera reports: (frame pose, detected, axis angle)."""
        quad, c = self.project(self.card_points())
        if abs(c) < 0.45:
            return None, False, None  # nearly edge-on: no card outline
        axis = (quad[1] - quad[0]) + (quad[2] - quad[3])
        angle = (math.degrees(math.atan2(axis[1], axis[0])) + self.rng.gauss(0, 0.5)) % 180
        unit = axis / np.linalg.norm(axis)
        dim = int(np.argmax(np.abs(unit)))
        if abs(unit[dim]) < math.cos(math.radians(25)):
            return "UNKNOWN", True, angle
        if not self.front_visible():
            return ("BACK_HORIZONTAL" if dim == 0 else "BACK_VERTICAL"), True, angle
        chip, _ = self.project(self.chip_points().mean(axis=0, keepdims=True))
        delta = chip[0] - quad.mean(axis=0)
        if dim == 0:
            return ("FRONT_RIGHT" if delta[0] > 0 else "FRONT_LEFT"), True, angle
        return ("FRONT_DOWN" if delta[1] > 0 else "FRONT_UP"), True, angle

    def stabilize(self, pose):
        """Five identical frames, like the pipeline's pose stabilizer."""
        self.count = self.count + 1 if pose == self.last_pose else 1
        self.last_pose = pose
        self.stable_pose = pose if pose is not None and self.count >= 5 else None
        return self.stable_pose

    def reset(self):
        self.count, self.last_pose, self.stable_pose = 0, None, None

    def chip_direction(self) -> float:
        """Image direction of the chip (deg, 0 right / 90 down), hidden or not, with flip at 0."""
        table, _, _ = self.angles()
        return (self.yaw0 + table) % 360


class Renderer:
    def __init__(self):
        self.big, self.mid, self.small, self.tiny = font(30, True), font(22, True), font(18), font(15)

    def frame(self, world: World, scenario: str, index: int, total: int, ctrl: AutoController, log: list[str],
              obs, kill_on: bool, result: str | None) -> np.ndarray:
        image = np.full((H, W, 3), (34, 30, 27), np.uint8)
        table, flip, arm = world.angles()
        # ----- camera view (left)
        cv2.rectangle(image, (20, 70), (700, 700), (22, 20, 18), -1)
        c = math.cos(math.radians(flip))
        axes = (PLATE_R, max(2, int(PLATE_R * abs(c))))  # the plate tilts away while flipping
        cv2.ellipse(image, tuple(CENTER.astype(int)), axes, 0, 0, 360, (70, 66, 60), -1, cv2.LINE_AA)
        cv2.ellipse(image, tuple(CENTER.astype(int)), axes, 0, 0, 360, (110, 104, 96), 2, cv2.LINE_AA)
        yaw = math.radians(table)
        tick = CENTER + np.array([math.cos(yaw), math.sin(yaw) * c]) * (PLATE_R - 14)
        cv2.circle(image, tuple(tick.astype(int)), 9, (60, 180, 255), -1)  # table marker
        quad, c = world.project(world.card_points())
        visible_front = world.front_visible()
        face = (236, 236, 230) if visible_front else (150, 118, 92)
        cv2.fillPoly(image, [np.rint(quad).astype(np.int32)], face, cv2.LINE_AA)
        cv2.polylines(image, [np.rint(quad).astype(np.int32)], True, (40, 40, 40), 2, cv2.LINE_AA)
        chip, _ = world.project(world.chip_points())
        if visible_front:
            cv2.fillPoly(image, [np.rint(chip).astype(np.int32)], (60, 170, 215), cv2.LINE_AA)
        else:
            cv2.polylines(image, [np.rint(chip).astype(np.int32)], True, (90, 200, 240), 1, cv2.LINE_AA)
        pose, detected, angle = obs
        if detected:
            cv2.polylines(image, [np.rint(quad).astype(np.int32)], True, (255, 190, 65), 2, cv2.LINE_AA)
        # arm shadow over the card when it holds
        if arm < 30:
            cv2.line(image, tuple((CENTER + [-CARD_L * 0.6, CARD_W * 0.05 * c]).astype(int)),
                     tuple((CENTER + [CARD_L * 0.6, CARD_W * 0.05 * c]).astype(int)), (90, 90, 200), 10, cv2.LINE_AA)
        # ----- side view (right top)
        ox, oy = 990, 300
        cv2.rectangle(image, (720, 70), (1260, 430), (22, 20, 18), -1)
        phi = math.radians(flip)
        half = 150
        # plate seen from the side, rotating about the axis (perpendicular to the screen)
        dx, dy = half * math.cos(phi), half * math.sin(phi)
        cv2.line(image, (int(ox - dx), int(oy - dy)), (int(ox + dx), int(oy + dy)), (130, 124, 116), 9, cv2.LINE_AA)
        nx, ny = -math.sin(phi), math.cos(phi)  # plate normal (front of the plate) in side view, up = -y
        cx, cy = ox - 10 * nx, oy - 10 * ny  # the card lies on the plate's upper surface
        cv2.line(image, (int(cx - dx * 0.55), int(cy - dy * 0.55)), (int(cx + dx * 0.55), int(cy + dy * 0.55)),
                 face, 5, cv2.LINE_AA)
        cv2.circle(image, (ox, oy), 8, (200, 200, 200), -1)
        # arm: pivot above the plate end, 180 = up, 0 = pressing the card
        pivot = (int(ox - dx * 0.95 - 30 * nx), int(oy - dy * 0.95 - 30 * ny))
        arm_angle = math.radians(arm * 0.5)
        reach = 110
        ax = pivot[0] + reach * (math.cos(phi - arm_angle))
        ay = pivot[1] + reach * (math.sin(phi - arm_angle))
        cv2.line(image, pivot, (int(ax), int(ay)), (90, 90, 220), 7, cv2.LINE_AA)
        cv2.circle(image, pivot, 7, (90, 90, 220), -1)
        # ----- status (right bottom)
        cv2.rectangle(image, (720, 440), (1260, 700), (22, 20, 18), -1)
        if kill_on:
            cv2.rectangle(image, (20, 70), (700, 700), (40, 40, 230), 8)
        pil = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
        d = ImageDraw.Draw(pil)
        d.text((24, 16), f"{index}/{total}  {scenario}", font=self.big, fill=(255, 255, 255))
        d.text((32, 80), "카메라 화면 (위에서 봄)", font=self.small, fill=(200, 200, 200))
        d.text((32, 660), f"판별: {POSE_TEXT.get(pose, pose) if detected else '카드 안 보임(옆면)'}"
                          f"   안정: {POSE_TEXT.get(world.stable_pose)}", font=self.small, fill=(255, 210, 120))
        if detected and angle is not None:
            d.text((470, 80), f"카드 축 {angle:5.1f}°", font=self.small, fill=(200, 200, 200))
        d.text((732, 80), "옆에서 본 뒤집기 판과 정렬 팔", font=self.small, fill=(200, 200, 200))
        d.text((732, 360), f"회전판 {table:+7.1f}°   뒤집기 {flip:6.1f}°   정렬 팔 {arm:5.0f}°",
                font=self.small, fill=(255, 255, 255))
        d.text((732, 392), "팔 180° = 올림, 0° = 카드 잡음 · 뒤집기는 잡았을 때만", font=self.tiny, fill=(170, 170, 170))
        state = f"{ctrl.state} · {ctrl.phase}" + (f" · 기억한 칩: {DIR_TEXT.get(ctrl.remembered, ctrl.remembered)}"
                                                    if ctrl.remembered else "")
        d.text((732, 448), f"제어: {state}", font=self.mid, fill=(120, 220, 255))
        d.text((732, 478), ctrl.status_text[:52], font=self.tiny, fill=(200, 200, 200))
        for i, line in enumerate(log[-7:]):
            d.text((732, 506 + i * 26), line[:46], font=self.small, fill=(230, 230, 230))
        if kill_on:
            d.text((40, 110), "■ 비상정지: 모든 모터 정지 · 명령 거부", font=self.mid, fill=(255, 90, 90))
        if result:
            d.rectangle((20, 600, 700, 650), fill=(20, 70, 40))
            d.text((32, 610), result, font=self.mid, fill=(170, 255, 190))
        return cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)


def describe(event: dict) -> str | None:
    kind = event.get("kind")
    if kind == "move_start":
        if event.get("move_kind") == "position":
            return f"정렬 팔 → {'잡기 0°' if event['pos'] == 'hold' else '올리기 180°'}"
        name = {"table": "회전판", "flip": "뒤집기"}.get(event["motor"], event["motor"])
        how = "카메라 정지" if event.get("move_kind") == "vision" else "시간 정지"
        return f"{name} {event['dir'] * event['deg']:+.0f}° 시작 ({how})"
    if kind == "stop_sent":
        return f"정지 명령: 카메라 측정 {event['rotated_deg']}°" if event.get("rotated_deg") is not None else None
    if kind == "move_done" and event.get("rotated_deg") is not None:
        return f"회전 끝: 측정 {event['rotated_deg']}° / 목표 {event['target_deg']:.0f}°"
    if kind == "chip_found":
        return f"뒤집어 보니 칩 {DIR_TEXT[event['seen']]} → 원래 {DIR_TEXT[event['remembered']]}"
    if kind == "aligned":
        return "정렬 완료"
    if kind == "error":
        return f"오류: {event['reason']}"[:46]
    return None


def run_scenario(spec, index, total, auto_cfg, motor_cfg, renderer, emit, seed):
    title, front_up, chip_yaw, kill_at = spec
    clock = Clock()
    table_speed = 360000 / motor_cfg["motors"]["table"]["ms_per_rev"]["forward"] * TABLE_TRUE
    flip_rev = motor_cfg["motors"]["flip"]["ms_per_rev"]
    arduino = FakeArduino(3, clock, speeds={0: (table_speed, table_speed),
                                            1: (360000 / flip_rev["forward"] * FLIP_TRUE[0],
                                                360000 / flip_rev["reverse"] * FLIP_TRUE[1])})
    bus = MotorBus(arduino, motor_cfg, clock)
    rng = random.Random(seed)
    world = World(arduino, front_up, chip_yaw, rng)
    log: list[str] = []

    def on_event(event):
        text = describe(event)
        if text:
            log.append(f"{clock.t:5.1f}s  {text}")

    ctrl = AutoController(auto_cfg, BusMotors(bus), world.reset, on_event)
    ctrl.set_enabled(True, 0.0)
    kill_on, result, end_at, step = False, None, None, 0
    while clock.t < 90:
        clock.t += 1 / SIM_HZ
        step += 1
        if kill_at is not None and not kill_on and clock.t >= kill_at:
            arduino.press_kill(True)
            log.append(f"{clock.t:5.1f}s  킬스위치 눌림")
        for event in bus.poll():
            if event.get("event") == "estop" and event["on"]:
                kill_on = True
                ctrl.set_enabled(False, clock.t)  # motor_server turns auto mode off
                log.append(f"{clock.t:5.1f}s  펌웨어: ESTOP 1 (래치)")
            elif event.get("event") == "done" and event.get("outcome") == "ESTOP":
                log.append(f"{clock.t:5.1f}s  펌웨어: 동작 중단 (ESTOP)")
            ctrl.handle_event(event, clock.t)
        obs = world.observe()
        ctrl.observe(world.stabilize(obs[0]), obs[1], obs[2], clock.t)
        if result is None and ctrl.state in ("ALIGNED", "ERROR") or (kill_on and result is None
                                                                       and clock.t > kill_at + 3):
            table, flip, _ = world.angles()
            error = (world.chip_direction() - 90 + 180) % 360 - 180
            if kill_on:
                try:
                    bus.turn("table", 1, degrees=90)
                    refused = "명령이 받아들여짐(오류!)"
                except CommandError:
                    refused = "새 명령 거부됨"
                result = f"비상정지 유지 · {refused} · 해제: 스위치 풀고 리셋"
            elif ctrl.state == "ALIGNED":
                flip_left = (flip + 180) % 360 - 180
                result = (f"정렬 완료 · 칩 방향 오차 {error:+.1f}° · 동작 {ctrl.moves}회"
                          + (f" · 뒤집기 잔여 {flip_left:+.1f}°" if not front_up else ""))
            else:
                result = f"오류: {ctrl.reason}"
            end_at = clock.t + 2.5
        if True:
            emit(renderer.frame(world, title, index, total, ctrl, log, obs, kill_on, result))
        if end_at is not None and clock.t >= end_at:
            break
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, default=Path("auto_simulation.mp4"))
    parser.add_argument("--only", type=int, nargs="*", help="scenario numbers (1-based)")
    args = parser.parse_args()
    auto_cfg = load_config(ROOT / "config_turntable.yaml")["auto"]
    motor_cfg = load_motor_config()
    renderer = Renderer()
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        encoder = subprocess.Popen([ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
                                    "-s", f"{W}x{H}", "-r", str(VIDEO_FPS), "-i", "-", "-c:v", "libx264",
                                    "-pix_fmt", "yuv420p", "-crf", "23", "-preset", "veryfast",
                                    "-movflags", "+faststart", str(args.output)], stdin=subprocess.PIPE)
        emit = lambda frame: encoder.stdin.write(frame.tobytes())  # noqa: E731
    else:
        writer = cv2.VideoWriter(str(args.output), cv2.VideoWriter_fourcc(*"mp4v"), VIDEO_FPS, (W, H))
        emit = writer.write
    chosen = [i for i in range(1, len(SCENARIOS) + 1) if not args.only or i in args.only]
    results = []
    for n, index in enumerate(chosen, 1):
        result = run_scenario(SCENARIOS[index - 1], n, len(chosen), auto_cfg, motor_cfg, renderer, emit, seed=index)
        results.append((SCENARIOS[index - 1][0], result))
        print(f"{index}. {SCENARIOS[index - 1][0]}: {result}", flush=True)
    if ffmpeg:
        encoder.stdin.close()
        encoder.wait()
    else:
        writer.release()
    print(f"video: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
