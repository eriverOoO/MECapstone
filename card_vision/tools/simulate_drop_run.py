"""Continuous digital-twin run: random card drops -> vision -> alignment -> eject (no hardware).

One rig runs the whole batch, like the real machine: the same AutoController, MotorBus and
FakeArduino (so table/flip errors carry over from card to card). For each card:
  1. it drops in from the inlet (right) with a random face, chip direction, skew and offset,
  2. the real control code sees it (simulated camera = simulate_auto.World) and aligns it,
  3. once ALIGNED (or ERROR), it is pushed out the opposite side (left),
  4. the controller notices the empty stage and waits for the next card.

ASSUMED (not in the hardware or the control code yet -- shown so they can be checked):
  - eject: nothing in motors.json pushes the card out; the sim slides it left by itself,
  - the align arm's press centres the card and squares it to the nearest 90 deg
    (residual skew ~N(0, 4 deg)); --no-guide keeps the raw landing instead,
  - table_positive_image_sign = +1 (true for this sim's geometry; null in the rig config,
    which turns off skew correction). --rig-config keeps the config value.

    python tools/simulate_drop_run.py --cards 10 --seed 1 --output outputs/drop_run.mp4
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import random
import shutil
import subprocess
import sys

import cv2
import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from cardvision.auto import AutoController  # noqa: E402
from cardvision.config import load_config  # noqa: E402
from cardvision.motors import FakeArduino, MotorBus, load_motor_config  # noqa: E402
from simulate_auto import (CENTER, FLIP_TRUE, H, SIM_HZ, TABLE_TRUE, VIDEO_FPS, W, BusMotors, Clock,  # noqa: E402
                           Renderer, World, describe, font)

DIR_NAMES = {0: "오른", 90: "아래", 180: "왼", 270: "위"}
DROP_S, EJECT_DELAY_S, EJECT_S, GAP_S, CARD_TIMEOUT_S = 0.8, 1.0, 1.2, 0.8, 60.0
INLET, OUTLET = np.array([520.0, -60.0]), np.array([-620.0, 0.0])


def ease(u: float) -> float:
    u = min(1.0, max(0.0, u))
    return u * u * (3 - 2 * u)


class DropWorld(World):
    """World with an off-centre card, a slide (drop/eject, image frame) and a guide that squares it."""

    def __init__(self, arduino: FakeArduino, rng: random.Random):
        super().__init__(arduino, True, 0.0, rng)
        self.offset = np.zeros(2)          # card centre on the plate, plate frame (turns with the table)
        self.slide = np.array([2000.0, 0])  # image-frame displacement; far away = no card
        self.height = 0.0                  # 0 on the plate, 1 at the inlet (drawn bigger)
        self.on_stage = False
        self.guide_yaw: float | None = None

    def place(self, front_up: bool, chip_dir: float, offset: np.ndarray, residual: float):
        table = self.angles()[0]
        self.front_up, self.yaw0, self.offset = front_up, chip_dir - table, offset
        self.guide_yaw = round(chip_dir / 90.0) * 90.0 + residual

    def project(self, points):
        table, flip, _ = self.angles()
        yaw, t = math.radians(self.yaw0 + table), math.radians(table)
        rot = lambda a: np.array([[math.cos(a), math.sin(a)], [-math.sin(a), math.cos(a)]])  # noqa: E731
        plate = points @ rot(yaw) + self.offset @ rot(t)
        c = math.cos(math.radians(flip))
        return CENTER + plate * np.array([1.0, c]) * (1 + 0.35 * self.height) + self.slide, c

    def observe(self):
        if not self.on_stage:
            return None, False, None
        return super().observe()

    def press(self, dt: float, guide: bool):
        """Arm pressing the card: pull it to the centre and, with the guide, square it."""
        k = 1 - math.exp(-dt / 0.25)
        self.offset = self.offset * (1 - k)
        if guide and self.guide_yaw is not None:
            table = self.angles()[0]
            error = (self.guide_yaw - (self.yaw0 + table) + 180) % 360 - 180
            self.yaw0 += error * k


class DropRenderer(Renderer):
    def frame(self, world, *args, tally: str = "", **kwargs):
        image = super().frame(world, *args, **kwargs)
        cv2.rectangle(image, (0, 70), (19, 700), (34, 30, 27), -1)  # cards slide past the panel edge
        cv2.rectangle(image, (701, 70), (719, 700), (34, 30, 27), -1)
        cv2.arrowedLine(image, (695, 250), (650, 250), (80, 200, 120), 4, tipLength=0.4)
        cv2.arrowedLine(image, (70, 250), (25, 250), (80, 160, 240), 4, tipLength=0.4)
        pil = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
        d = ImageDraw.Draw(pil)
        d.text((610, 215), "투입", font=self.small, fill=(120, 230, 150))
        d.text((30, 215), "배출", font=self.small, fill=(240, 190, 110))
        d.text((732, 40), tally, font=self.small, fill=(255, 230, 150))
        return cv2.cvtColor(np.asarray(pil), cv2.COLOR_RGB2BGR)


def landing_text(front_up: bool, chip_dir: float) -> str:
    nearest = int(round(chip_dir / 90.0) * 90) % 360
    skew = (chip_dir - nearest + 180) % 360 - 180
    face = "앞면" if front_up else "뒷면"
    return f"{face} · 칩 {DIR_NAMES[nearest]}쪽 · 기울기 {skew:+.0f}°"


def run(args) -> list[dict]:
    auto_cfg = dict(load_config(ROOT / "config_turntable.yaml")["auto"])
    if not args.rig_config:
        auto_cfg["table_positive_image_sign"] = 1
    motor_cfg = load_motor_config()
    rng = random.Random(args.seed)
    clock = Clock()
    table_speed = 360000 / motor_cfg["motors"]["table"]["ms_per_rev"]["forward"] * TABLE_TRUE
    flip_rev = motor_cfg["motors"]["flip"]["ms_per_rev"]
    arduino = FakeArduino(3, clock, speeds={0: (table_speed, table_speed),
                                            1: (360000 / flip_rev["forward"] * FLIP_TRUE[0],
                                                360000 / flip_rev["reverse"] * FLIP_TRUE[1])})
    bus = MotorBus(arduino, motor_cfg, clock)
    world = DropWorld(arduino, rng)
    log: list[str] = []
    ctrl = AutoController(auto_cfg, BusMotors(bus), world.reset,
                          lambda e: (t := describe(e)) and log.append(f"{clock.t:6.1f}s  {t}"))
    ctrl.set_enabled(True, 0.0)
    renderer, emit, close = DropRenderer(), *open_video(args.output)

    results: list[dict] = []
    dt = 1 / SIM_HZ
    for n in range(1, args.cards + 1):
        front_up = rng.random() < 0.5
        chip_dir = rng.uniform(0, 360)
        offset = np.array([rng.uniform(-35, 35), rng.uniform(-25, 25)])
        residual = max(-10.0, min(10.0, rng.gauss(0, 4)))
        world.place(front_up, chip_dir, offset, residual)
        title = f"카드 · {landing_text(front_up, chip_dir)}"
        log.append(f"{clock.t:6.1f}s  ── 카드 {n} 투입")
        phase, phase_t, result, record = "drop", clock.t, None, None
        while True:
            clock.t += dt
            u = (clock.t - phase_t)
            if phase == "drop":
                p = ease(u / DROP_S)
                world.slide, world.height = INLET * (1 - p), 1 - p
                if u >= DROP_S:
                    world.slide, world.height, world.on_stage = np.zeros(2), 0.0, True
                    phase, phase_t, landed_t = "on", clock.t, clock.t
            elif phase == "eject":
                if u >= EJECT_DELAY_S:
                    world.on_stage = False
                    world.slide = OUTLET * ease((u - EJECT_DELAY_S) / EJECT_S)
                if u >= EJECT_DELAY_S + EJECT_S:
                    world.slide = np.array([2000.0, 0])
                    phase, phase_t = "gap", clock.t
            for event in bus.poll():
                ctrl.handle_event(event, clock.t)
            if world.on_stage and world.angles()[2] < 30:
                world.press(dt, not args.no_guide)
            obs = world.observe()
            ctrl.observe(world.stabilize(obs[0]), obs[1], obs[2], clock.t, frame_pose=obs[0])
            if phase == "on" and (ctrl.state in ("ALIGNED", "ERROR") or clock.t - landed_t > CARD_TIMEOUT_S):
                record = measure(n, front_up, chip_dir, world, ctrl, clock.t - landed_t)
                results.append(record)
                result = record["banner"]
                log.append(f"{clock.t:6.1f}s  배출 ←")
                phase, phase_t = "eject", clock.t
            done = len(results)
            ok = sum(r["ok"] for r in results)
            tally = f"처리 {done}/{args.cards}   정렬 성공 {ok}   실패 {done - ok}"
            emit(renderer.frame(world, title, n, args.cards, ctrl, log, obs, False, result, tally=tally))
            if phase == "gap" and u >= GAP_S and ctrl.state == "WAIT_POSE" and ctrl.phase == "start":
                break
            if clock.t > 60 * 60:
                raise RuntimeError("simulation did not finish")
        print(f"{n:2d}. {record['landing']:<28} -> {record['banner']}", flush=True)
    close()
    return results


def measure(n, front_up, chip_dir, world, ctrl, seconds) -> dict:
    table, flip, _ = world.angles()
    error = (world.chip_direction() - 90 + 180) % 360 - 180
    flip_left = (flip + 180) % 360 - 180
    ok = ctrl.state == "ALIGNED" and abs(error) <= 10.0
    if ctrl.state == "ALIGNED":
        banner = f"{'정렬 완료' if ok else '정렬 판정됐지만 오차 큼'} · 칩 오차 {error:+.1f}° · {seconds:.0f}s"
    else:
        banner = f"오류: {ctrl.reason if ctrl.state == 'ERROR' else 'timeout'} · 그대로 배출"
    return {"card": n, "landing": landing_text(front_up, chip_dir), "front_up": front_up,
            "chip_dir_deg": round(chip_dir, 1), "state": ctrl.state, "reason": ctrl.reason,
            "chip_error_deg": round(error, 1), "flip_residual_deg": round(flip_left, 1),
            "moves": ctrl.moves, "seconds": round(seconds, 1), "ok": ok, "banner": banner}


def open_video(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        enc = subprocess.Popen([ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
                                "-s", f"{W}x{H}", "-r", str(VIDEO_FPS), "-i", "-", "-c:v", "libx264",
                                "-pix_fmt", "yuv420p", "-crf", "23", "-preset", "veryfast",
                                "-movflags", "+faststart", str(path)], stdin=subprocess.PIPE)
        return (lambda f: enc.stdin.write(f.tobytes())), (lambda: (enc.stdin.close(), enc.wait()))
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), VIDEO_FPS, (W, H))
    return writer.write, writer.release


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cards", type=int, default=10)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs" / "drop_run.mp4")
    parser.add_argument("--no-guide", action="store_true", help="the arm press does not square the card")
    parser.add_argument("--rig-config", action="store_true",
                        help="keep table_positive_image_sign from the config (null = no skew correction)")
    args = parser.parse_args()
    results = run(args)
    ok = sum(r["ok"] for r in results)
    summary = args.output.with_suffix(".json")
    summary.write_text(json.dumps({"seed": args.seed, "guide": not args.no_guide, "rig_config": args.rig_config,
                                   "aligned_ok": ok, "cards": len(results), "results": results},
                                  ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"aligned {ok}/{len(results)}  video: {args.output}  summary: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
