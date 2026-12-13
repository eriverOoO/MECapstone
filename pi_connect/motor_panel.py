"""Windows button panel for testing the three servos and switching vision auto mode.

Connects either to a simulated Arduino on this PC, or over SSH to the Raspberry Pi
(address and account from Pi Connect). Both run card_vision/motorctl.py --shell,
which starts motor_server.py when none is running. The panel can also copy the
card_vision code to the Pi, restart the motor server, and save speed calibration.
"""

import io
import json
from pathlib import Path
import queue
import shlex
import subprocess
import sys
import tarfile
import threading
import tkinter as tk
from tkinter import font, simpledialog, ttk

from connection import Target, load_settings

ROOT = Path(__file__).resolve().parents[1]
CARD_VISION = ROOT / "card_vision"
ANGLES = (90, 180, 360)
POSITION_TEXT = {"hold": "잡기", "home": "올리기(home)"}
ARM_UNKNOWN_TEXT = "정렬 팔 위치를 모릅니다 (시작·재시작·킬 후). 정렬 팔 '올리기(home)'를 먼저 누르세요."
FAIL_TEXT = {"arduino_not_held": "정렬 팔이 카드를 잡고 있어야 뒤집을 수 있습니다 (먼저 '잡기')",
             "arduino_not_released": "정렬 팔을 올려야 회전판이 돕니다 (먼저 '올리기')",
             "arduino_arm_busy": "회전판·뒤집기가 멈춘 뒤에 정렬 팔을 움직일 수 있습니다",
             "arduino_estop": "킬스위치(비상정지)가 걸려 있습니다",
             "arduino_busy": "그 모터가 아직 동작 중입니다"}
BACKGROUND, SURFACE, INK, MUTED, ACCENT, ERROR = "#edf2f5", "#ffffff", "#182935", "#405967", "#00665a", "#9b322e"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
# What the Pi needs to run the vision and motor programs (not data, outputs, or tests).
SYNC_PATTERNS = ("*.py", "*.yaml", "motors.json", "requirements.txt", "cardvision/**/*.py",
                 "tools/*.py", "models/*")


UNPLUGGED_TEXT = "아두이노 USB 연결 끊김: 선을 다시 꽂으면 저절로 다시 연결됩니다"


def console_python() -> str:
    python = Path(sys.executable)
    if python.stem.lower() == "pythonw":
        python = python.with_name("python.exe")
    return str(python)


def remote_project(project_dir: str) -> str:
    project = project_dir.strip()
    return project[2:] if project.startswith("~/") else project  # SSH starts in the home directory


def remote_command(project_dir: str, serial_port: str) -> str:
    return (f"cd {shlex.quote(remote_project(project_dir))} && exec python3 motorctl.py --shell --ensure-server "
            f"--serial {shlex.quote(serial_port.strip() or 'auto')}")


def sync_archive(source: Path = CARD_VISION) -> tuple[bytes, int]:
    """tar of the files the Pi needs, with forward-slash paths relative to card_vision."""
    files = sorted({path for pattern in SYNC_PATTERNS for path in source.glob(pattern)
                    if path.is_file() and "__pycache__" not in path.parts})
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path in files:
            archive.add(path, arcname=path.relative_to(source).as_posix())
    return buffer.getvalue(), len(files)


# Runs on the Pi: new motors.json layout from the PC, with the Pi's measured ms_per_rev kept.
MERGE_CALIBRATION = (
    "import json,sys\n"
    "new=json.load(open(sys.argv[1],encoding='utf-8'))\n"
    "old=json.load(open(sys.argv[2],encoding='utf-8'))\n"
    "for name,motor in new['motors'].items():\n"
    "    was=old.get('motors',{}).get(name,{})\n"
    "    if motor.get('type','continuous')=='continuous' and was.get('type','continuous')=='continuous' "
    "and 'ms_per_rev' in was:\n"
    "        motor['ms_per_rev']=was['ms_per_rev']\n"
    "json.dump(new,open(sys.argv[1],'w',encoding='utf-8'),ensure_ascii=False,indent=2)\n")


def sync_command(project_dir: str) -> str:
    """Unpack stdin into the Pi project; keep the Pi's own calibration (ms_per_rev) in motors.json."""
    dest = shlex.quote(remote_project(project_dir))
    return ("set -e; tmp=$(mktemp -d); tar -xf - -C \"$tmp\"; "
            f"mkdir -p {dest}; if [ -f {dest}/motors.json ]; then "
            f"python3 -c {shlex.quote(MERGE_CALIBRATION)} \"$tmp/motors.json\" {dest}/motors.json; fi; "
            f"cp -R \"$tmp\"/. {dest}/; rm -rf \"$tmp\"; cd {dest}; "
            "echo shutdown | python3 motorctl.py --shell >/dev/null 2>&1 || true; echo SYNC_OK")


class Panel:
    def __init__(self, root: tk.Tk, parent: tk.Misc | None = None):
        """parent: build inside this frame (embedded in the rig console) instead of the whole window."""
        self.root = root
        self.parent = parent if parent is not None else root
        self.embedded = parent is not None
        self.process: subprocess.Popen | None = None
        self.messages: queue.Queue = queue.Queue()
        self.rows: dict[str, dict] = {}
        self.pin_values: dict[str, tk.StringVar] = {}  # motor -> servo signal pin entry
        self.pins_sent = False  # a pin change awaits its reply
        self.auto = False
        self.simulated = True
        self.connected = False
        self.restart_pending = False
        self.syncing = False
        mode, profiles, _preview, project_dir = load_settings()
        self.pi_fields, self.project_dir = profiles[mode], project_dir
        self.target_kind = tk.StringVar(root, value="sim")
        self.serial_port = tk.StringVar(root, value="auto")
        self.ms_value = tk.StringVar(root, value="10000")
        self.estop = False
        self.arduino_ok = True  # False while the Arduino USB cable is out
        self.after_done: dict[str, str] = {}  # motor -> command to send when its move is done
        self.camera_stop = tk.BooleanVar(root, value=True)
        self.vision_motors: list[str] = []  # motors the camera process can stop (live_preview --motors)
        self.camera_text = tk.StringVar(root, value="카메라 정지: 카메라 미리보기(자동 모드) 꺼짐")
        self.status = tk.StringVar(root, value="연결 대기 중")

        if not self.embedded:
            root.title("MECapstone | 모터 테스트")
            root.configure(background=BACKGROUND)
            root.minsize(700, 540)
            root.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        root.after(100, self.pump)

    # ----- layout ---------------------------------------------------------------
    def build(self) -> None:
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            font.nametofont(name).configure(family="Malgun Gothic", size=10)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background=BACKGROUND)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("TLabel", background=BACKGROUND, foreground=INK)
        style.configure("Card.TLabel", background=SURFACE, foreground=INK)
        style.configure("Muted.TLabel", background=SURFACE, foreground=MUTED)
        style.configure("TRadiobutton", background=BACKGROUND, foreground=INK)
        style.configure("Stop.TButton", foreground="#ffffff", background=ERROR, padding=(14, 8))
        style.map("Stop.TButton", background=[("active", "#7d2724")])
        style.configure("Accent.TButton", foreground="#ffffff", background=ACCENT, padding=(12, 6))
        style.configure("Kill.TButton", foreground="#ffffff", background="#c4161c", padding=(18, 10),
                        font=("Malgun Gothic", 12, "bold"))
        style.map("Kill.TButton", background=[("active", "#8c0f14")])
        style.configure("KillState.TLabel", background=BACKGROUND, foreground=ERROR,
                        font=("Malgun Gothic", 11, "bold"))
        style.map("Accent.TButton", background=[("active", "#004d44")])

        top = ttk.Frame(self.parent, padding=(16, 14, 16, 6))
        if not self.embedded:  # the rig console has its own connection bar
            top.pack(fill="x")
        host = self.pi_fields.get("host") or "(Pi Connect에서 주소 설정)"
        ttk.Radiobutton(top, text="이 PC에서 시뮬레이션 (하드웨어 없음)", value="sim",
                        variable=self.target_kind).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(top, text=f"Raspberry Pi · {self.pi_fields.get('user') or '?'}@{host}", value="pi",
                        variable=self.target_kind).grid(row=1, column=0, sticky="w")
        ttk.Label(top, text="아두이노 포트").grid(row=1, column=1, padx=(16, 4))
        ttk.Entry(top, textvariable=self.serial_port, width=14).grid(row=1, column=2)
        self.sync_button = ttk.Button(top, text="Pi로 코드 복사", command=self.sync_to_pi)
        self.sync_button.grid(row=0, column=1, columnspan=2, sticky="e")
        self.connect_button = ttk.Button(top, text="연결", style="Accent.TButton", command=self.toggle_connection)
        self.connect_button.grid(row=0, column=3, rowspan=2, padx=(16, 0))
        top.columnconfigure(0, weight=1)
        ttk.Label(self.parent, textvariable=self.status, padding=(16, 0)).pack(fill="x")

        kill = ttk.Frame(self.parent, padding=(16, 2 if self.embedded else 8, 16, 0))
        kill.pack(fill="x")
        self.kill_button = ttk.Button(kill, text="비상정지 (킬)", style="Kill.TButton",
                                      command=lambda: self.send("estop"))
        self.kill_button.pack(side="left")
        self.reset_button = ttk.Button(kill, text="킬 해제", command=lambda: self.send("reset"))
        self.reset_button.pack(side="left", padx=8)
        # After an interrupted flip the Arduino keeps the table locked until someone has looked.
        self.level_button = ttk.Button(kill, text="뒤집기판 스위치 확인", command=lambda: self.send("switches"))
        self.level_button.pack(side="left", padx=8)
        self.kill_label = ttk.Label(kill, text="", style="KillState.TLabel")
        self.kill_label.pack(side="left", padx=8)

        # Servo signal pins: the Arduino keeps them (EEPROM), so rewiring needs no new sketch.
        self.pin_frame = ttk.Frame(kill)
        self.pin_frame.pack(side="right")
        self.pin_button = ttk.Button(self.pin_frame, text="핀 적용", command=self.apply_pins)

        self.motor_frame = ttk.Frame(self.parent, style="Card.TFrame", padding=12)
        self.motor_frame.pack(fill="x", padx=16, pady=4 if self.embedded else 10)
        ttk.Label(self.motor_frame, text="연결하면 모터 목록이 나타납니다.", style="Muted.TLabel").grid(row=0, column=0)

        bottom = ttk.Frame(self.parent, padding=(16, 0))
        bottom.pack(fill="x")
        ttk.Label(bottom, text="ms 직접 회전(속도 측정용)").pack(side="left")
        ttk.Entry(bottom, textvariable=self.ms_value, width=8).pack(side="left", padx=6)
        self.stop_all = ttk.Button(bottom, text="전체 정지", style="Stop.TButton", command=lambda: self.send("stop"))
        self.stop_all.pack(side="right")
        self.auto_button = ttk.Button(bottom, text="자동 모드 켜기", command=self.toggle_auto)
        self.auto_button.pack(side="right", padx=8)
        self.restart_button = ttk.Button(bottom, text="서버 재시작", command=self.restart_server)
        self.restart_button.pack(side="right")

        camera = ttk.Frame(self.parent, padding=(16, 6, 16, 0))
        camera.pack(fill="x")
        self.camera_check = ttk.Checkbutton(camera, text="각도 버튼: 목표 방향까지 돌리기 (카메라)", variable=self.camera_stop,
                                            command=self.refresh_buttons)
        self.camera_check.pack(side="left")
        ttk.Label(camera, textvariable=self.camera_text).pack(side="left", padx=10)

        self.log = tk.Text(self.parent, height=4 if self.embedded else 12, wrap="none", background=SURFACE,
                           foreground=INK,
                           relief="flat", font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, padx=16, pady=(4, 8) if self.embedded else (10, 16))
        self.set_connected(False)

    def build_pins(self, motors: list[dict]) -> None:
        for child in self.pin_frame.winfo_children():
            if child is not self.pin_button:
                child.destroy()
        self.pin_button.pack_forget()
        self.pin_values.clear()
        ttk.Label(self.pin_frame, text="서보 핀 (3~19, A0=14 · 2·13번 제외)").pack(side="left")
        for motor in motors:
            value = tk.StringVar(self.root, value="" if motor.get("pin") is None else str(motor["pin"]))
            self.pin_values[motor["name"]] = value
            ttk.Label(self.pin_frame, text=motor["label"]).pack(side="left", padx=(10, 3))
            ttk.Entry(self.pin_frame, textvariable=value, width=4).pack(side="left")
        self.pin_button.pack(side="left", padx=(8, 0))

    def show_pins(self, pins: dict | None) -> None:
        for name, pin in (pins or {}).items():
            if name in self.pin_values:
                self.pin_values[name].set(str(pin))

    def apply_pins(self) -> None:
        pins = {name: value.get().strip() for name, value in self.pin_values.items()}
        if not all(pin.isdigit() for pin in pins.values()):
            self.status.set("핀 번호를 모두 숫자로 입력하세요")
            return
        self.pins_sent = True
        self.send(json.dumps({"cmd": "pins", "pins": {name: int(pin) for name, pin in pins.items()}}))

    def build_rows(self, motors: list[dict]) -> None:
        self.build_pins(motors)
        for child in self.motor_frame.winfo_children():
            child.destroy()
        previous = {name: row.get("last_run") for name, row in self.rows.items()}
        self.rows.clear()
        for row, motor in enumerate(motors):
            name = motor["name"]
            ttk.Label(self.motor_frame, text=f"{motor['label']} ({name}, #{motor['index']})",
                      style="Card.TLabel", width=20).grid(row=row, column=0, sticky="w", pady=4)
            state = ttk.Label(self.motor_frame, text="", style="Muted.TLabel", width=14)
            state.grid(row=row, column=1, sticky="w")
            buttons = []
            column = 2
            if motor.get("type") == "positional":
                self.build_arm_row(row, motor, state, buttons)
                continue
            for angle in ANGLES:
                for sign in ("+", "-"):
                    button = ttk.Button(self.motor_frame, text=f"{sign}{angle}°", width=6,
                                        command=lambda n=name, a=angle, s=sign: self.turn_angle(n, a, s))
                    button.grid(row=row, column=column, padx=1)
                    buttons.append(button)
                    column += 1
            for sign in ("+", "-"):
                button = ttk.Button(self.motor_frame, text=f"{sign}ms", width=5,
                                    command=lambda n=name, s=sign: self.run_ms(n, s))
                button.grid(row=row, column=column, padx=(6 if sign == "+" else 1, 1))
                buttons.append(button)
                column += 1
            calibrate = ttk.Button(self.motor_frame, text="보정", width=5, command=lambda n=name: self.calibrate(n))
            calibrate.grid(row=row, column=column, padx=(6, 1))
            buttons.append(calibrate)
            stop = ttk.Button(self.motor_frame, text="정지", width=5, command=lambda n=name: self.stop_motor(n))
            stop.grid(row=row, column=column + 1, padx=(6, 0))
            rev = ttk.Label(self.motor_frame, text="", style="Muted.TLabel")
            rev.grid(row=row, column=column + 2, sticky="w", padx=(10, 0))
            self.rows[name] = {"label": motor["label"], "state": state, "buttons": buttons, "rev": rev,
                               "turn_id": None, "last_run": previous.get(name)}
            self.show_rev(name, motor["ms_per_rev"])
            self.show_motor(name, motor.get("turn_id"), motor.get("last"))
        self.refresh_buttons()
        if not self.embedded:
            self.root.geometry("")  # grow to fit every button

    def build_arm_row(self, row: int, motor: dict, state, buttons: list) -> None:
        name, column = motor["name"], 2
        for position, angle in motor["positions"].items():
            button = ttk.Button(self.motor_frame, text=f"{POSITION_TEXT.get(position, position)} {angle}°",
                                width=13, command=lambda n=name, p=position: self.send(f"move {n} {p}"))
            button.grid(row=row, column=column, columnspan=2, padx=1, sticky="ew")
            buttons.append(button)
            column += 2
        if {"hold", "home"} <= set(motor["positions"]):
            sweep = ttk.Button(self.motor_frame, text="정렬 (잡고→올림)", width=13,
                               command=lambda n=name: self.align_sweep(n))
            sweep.grid(row=row, column=column, columnspan=2, padx=1, sticky="ew")
            buttons.append(sweep)
        stop = ttk.Button(self.motor_frame, text="정지", width=5, command=lambda n=name: self.stop_motor(n))
        stop.grid(row=row, column=11, padx=(6, 0))
        info = ttk.Label(self.motor_frame, text="", style="Muted.TLabel")
        info.grid(row=row, column=12, sticky="w", padx=(10, 0))
        self.rows[name] = {"label": motor["label"], "state": state, "buttons": buttons, "rev": info,
                           "turn_id": None, "last_run": None, "positional": True}
        self.show_angle(name, motor.get("angle"))
        self.show_motor(name, motor.get("turn_id"), motor.get("last"))

    def show_angle(self, name: str, angle) -> None:
        row = self.rows.get(name)
        if row is not None and row.get("positional"):
            row["rev"].configure(text=f"현재 {angle}°" if angle is not None else "현재 위치 모름 (처음엔 180°로 이동)")

    def arm_names(self) -> list[str]:
        return [name for name, row in self.rows.items() if row.get("positional")]

    def home_arms(self, names: list[str]) -> None:
        """Send arms whose position is unknown (after connect / Arduino restart) home, so the table may turn."""
        if self.estop or not self.arduino_ok:
            return  # the move would be refused; the button still works once the kill is released
        for name in names:
            self.write_log(f"{name} 위치 모름 → 자동으로 home(올리기)")
            self.send(f"move {name} home")

    def align_sweep(self, motor: str) -> None:
        self.after_done[motor] = f"move {motor} home"
        self.send(f"move {motor} hold")

    # ----- connection ----------------------------------------------------------------
    def toggle_connection(self) -> None:
        if self.process is not None:
            self.disconnect()
            return
        if self.syncing:
            self.status.set("코드 복사가 끝난 뒤 연결하세요.")
            return
        self.simulated = self.target_kind.get() == "sim"
        try:
            if self.simulated:
                command = [console_python(), "motorctl.py", "--shell", "--ensure-server", "--fake"]
                options = {"cwd": CARD_VISION, "creationflags": NO_WINDOW}
            else:
                target = Target.from_fields(self.pi_fields)
                command = [*target.ssh_args(), "-T", target.host,
                           remote_command(self.project_dir, self.serial_port.get())]
                options = {"creationflags": NEW_CONSOLE}  # SSH asks for a password there
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            encoding="utf-8", errors="replace", bufsize=1, **options)
        except (OSError, ValueError) as error:
            self.status.set(f"연결 실패: {error}")
            return
        threading.Thread(target=self.read_output, args=(self.process,), daemon=True).start()
        self.status.set("연결 중… (Pi는 새 터미널 창에서 로그인을 요청할 수 있습니다)")
        self.connect_button.configure(text="끊기")

    def read_output(self, process: subprocess.Popen) -> None:
        for line in process.stdout:
            self.messages.put(line)
        process.wait()
        self.messages.put(("ended", process))

    def disconnect(self, *, shutdown: bool | None = None) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        try:
            process.stdin.write("stop\n")
            if self.simulated if shutdown is None else shutdown:
                process.stdin.write("shutdown\n")
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.terminate()
        self.set_connected(False)
        self.status.set("연결을 끊었습니다.")

    def restart_server(self) -> None:
        """Stop every motor and end motor_server.py; reconnecting starts it with the current motors.json."""
        if self.process is None:
            return
        self.restart_pending = True
        self.send("stop")
        self.send("shutdown")
        self.status.set("서버 재시작 중…")

    def set_connected(self, connected: bool) -> None:
        self.connected = connected
        if not connected:
            self.after_done.clear()  # a follow-up move from the old session must never fire later
            self.connect_button.configure(text="연결")
            for row in self.rows.values():
                row["state"].configure(text="연결 끊김")
                row["turn_id"] = None
            self.set_vision([])
            self.estop = False
            self.kill_label.configure(text="")
            return
        self.refresh_buttons()

    # ----- copy code to the Pi ------------------------------------------------------------
    def sync_to_pi(self) -> None:
        if self.target_kind.get() != "pi":
            self.status.set("코드 복사는 Raspberry Pi를 선택했을 때만 씁니다.")
            return
        if self.syncing:
            return
        try:
            target = Target.from_fields(self.pi_fields)
            data, count = sync_archive()
            command = [*target.ssh_args(), "-T", target.host, sync_command(self.project_dir)]
        except (OSError, ValueError) as error:
            self.status.set(f"코드 복사 실패: {error}")
            return
        if self.process is not None:
            self.disconnect(shutdown=False)  # the copy restarts the server itself
        self.syncing = True
        self.refresh_buttons()
        self.status.set(f"Pi로 {count}개 파일 복사 중… (새 터미널 창에서 로그인을 요청할 수 있습니다)")
        self.write_log(f"> 코드 복사: card_vision {count}개 파일 → {self.project_dir} (Pi의 motors.json은 유지)")
        threading.Thread(target=self.run_sync, args=(command, data), daemon=True).start()

    def run_sync(self, command: list[str], data: bytes) -> None:
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       creationflags=NEW_CONSOLE)
            output, _ = process.communicate(data, timeout=180)
            ok = process.returncode == 0 and b"SYNC_OK" in output
            self.messages.put(("synced", ok, f"종료 코드 {process.returncode}"))
        except (OSError, subprocess.TimeoutExpired) as error:
            self.messages.put(("synced", False, str(error)))

    # ----- commands ----------------------------------------------------------------------
    def send(self, command: str) -> None:
        if self.process is None or self.process.poll() is not None:
            self.status.set("연결되어 있지 않습니다.")
            return
        try:
            self.process.stdin.write(command + "\n")
            self.process.stdin.flush()
        except OSError as error:
            self.status.set(f"명령 전송 실패: {error}")
            return
        self.write_log(f"> {command}")

    def uses_camera(self, motor: str) -> bool:
        return self.camera_stop.get() and motor in self.vision_motors

    def turn_angle(self, motor: str, angle: int, sign: str) -> None:
        if self.uses_camera(motor):
            # camera stop: turn this way until the card is at the target direction (no lap limit; 60 s safety cap)
            self.send(f"vturn {motor} 3600 {sign}")
        else:
            self.send(f"turn {motor} {angle} {sign}")

    def set_vision(self, motors: list[str], name: str | None = None) -> None:
        self.vision_motors = list(motors)
        if self.vision_motors:
            labels = ", ".join(self.rows.get(m, {}).get("label", m) for m in self.vision_motors)
            who = "시뮬레이션 카메라" if name == "simulated camera" else "카메라"
            self.camera_text.set(f"{who}로 정지 가능: {labels} (다른 모터는 시간 정지)")
        else:
            self.camera_text.set("카메라 정지: 카메라 미리보기(자동 모드) 꺼짐 · 시간으로 정지")
        self.refresh_buttons()

    def run_ms(self, motor: str, sign: str) -> None:
        try:
            ms = int(self.ms_value.get())
        except ValueError:
            self.status.set("ms 칸에 숫자를 입력하세요.")
            return
        self.send(f"run {motor} {ms} {sign}")

    def calibrate(self, motor: str) -> None:
        row = self.rows[motor]
        if not row.get("last_run"):
            self.status.set(f"{row['label']}: 먼저 ms 직접 회전(+ms 또는 -ms)을 실행하세요.")
            return
        direction, run_ms = row["last_run"]
        sign = "+" if direction > 0 else "-"
        degrees = simpledialog.askfloat(
            "속도 보정", f"{row['label']} {sign} 방향으로 {run_ms} ms 돌았습니다.\n실제로 몇 도 돌았나요?",
            parent=self.root, minvalue=1.0, maxvalue=36000.0)
        if degrees:
            self.send(f"calibrate {motor} {sign} {run_ms * 360.0 / degrees:.0f}")

    def stop_motor(self, motor: str) -> None:
        turn_id = self.rows.get(motor, {}).get("turn_id")
        if turn_id is not None:
            self.send(f"stop {turn_id}")

    def toggle_auto(self) -> None:
        self.send(f"auto {'off' if self.auto else 'on'}")

    # ----- incoming -------------------------------------------------------------------------
    def pump(self) -> None:
        try:
            while True:
                item = self.messages.get_nowait()
                if isinstance(item, tuple):
                    self.handle_signal(item)
                else:
                    self.handle_line(item.strip())
        except queue.Empty:
            pass
        self.root.after(100, self.pump)

    def handle_signal(self, item: tuple) -> None:
        if item[0] == "ended":
            if item[1] is not self.process:
                return  # a connection we already closed
            self.process = None
            self.set_connected(False)
            if self.restart_pending:
                self.restart_pending = False
                self.write_log("서버 종료 · 다시 연결합니다")
                self.root.after(700, self.toggle_connection)
            else:
                self.status.set("서버와의 연결이 끊겼습니다. 로그와 터미널 창을 확인하세요.")
        elif item[0] == "synced":
            self.syncing = False
            ok, detail = item[1], item[2]
            self.write_log("코드 복사 완료 · 모터 서버는 다음 연결 때 새 코드로 시작합니다" if ok
                           else f"코드 복사 실패 ({detail})")
            self.status.set("코드 복사 완료. 연결을 누르세요." if ok else f"코드 복사 실패 ({detail}) · 터미널 창 확인")
            self.refresh_buttons()

    def handle_line(self, line: str) -> None:
        if not line:
            return
        try:
            message = json.loads(line)
        except ValueError:
            self.write_log(line)  # e.g. motorctl errors
            return
        event = message.get("event")
        if event == "connected":
            self.arduino_ok = True  # the status reply below tells the truth about the USB link
            self.set_connected(True)
            self.send("status")
        elif message.get("reply"):
            if self.pins_sent:
                self.pins_sent = False
                if not message.get("ok"):
                    self.send("pins")  # put the pins the Arduino really uses back in the boxes
            if not message.get("ok"):
                self.after_done.clear()
                error = message.get("error") or ""
                if error.startswith("the align arm position is unknown"):  # motors.ARM_UNKNOWN
                    error = ARM_UNKNOWN_TEXT
                self.write_log(f"거절: {error}")
                self.status.set(f"거절: {error}")
            elif "motors" in message and "link" in message:
                self.auto = bool(message.get("auto"))
                self.arduino_ok = message.get("arduino_connected", True)
                self.set_estop(bool(message.get("estop")))
                self.build_rows(message["motors"])
                self.set_vision(message.get("vision") or [], message.get("vision_name"))
                self.status.set(f"연결됨 · {message.get('link')}" if self.arduino_ok else UNPLUGGED_TEXT)
                self.home_arms([m["name"] for m in message["motors"]
                                if "home" in (m.get("positions") or {}) and m.get("angle") is None])
            elif "auto" in message:
                self.auto = bool(message["auto"])
                self.refresh_buttons()
        elif event == "turn":
            self.show_motor(message["motor"], message["id"], None)
            amount = (f"→ {message['angle']}°" if "angle" in message else
                      f"{message['deg']:g}°" if message.get("deg") else f"{message.get('nominal_ms')} ms")
            how = "카메라 정지" if message.get("stop") == "vision" else "시간 정지"
            if "angle" in message:
                self.write_log(f"시작 #{message['id']} {message['motor']} {amount} ({message.get('source')})")
            else:
                self.write_log(f"시작 #{message['id']} {message['motor']} {amount} dir {message['dir']:+d}"
                               f" ({message.get('source')}, {how}, 상한 {message.get('limit_ms')} ms)")
        elif event in ("done", "failed"):
            last = {"result": message.get("outcome", "failed").lower(), "run_ms": message.get("run_ms"),
                    "reason": message.get("reason")}
            self.show_motor(message["motor"], None, last)
            row = self.rows.get(message["motor"])
            if event == "done" and row is not None and message.get("source") == "manual" \
                    and message.get("run_ms", 0) > 0 and "dir" in message:
                row["last_run"] = (message["dir"], message["run_ms"])
            if "angle" in message:
                self.show_angle(message["motor"], message["angle"])
            if event == "done":
                detail = f"{message.get('run_ms')} ms" + (f", {message['angle']}°" if "angle" in message else "")
            else:
                detail = FAIL_TEXT.get(message.get("reason"), message.get("detail") or message.get("reason"))
                self.status.set(f"실패 {message['motor']}: {detail}")
            self.write_log(f"{'완료' if event == 'done' else '실패'} #{message['id']} {message['motor']} "
                           f"{message.get('outcome', '')} {detail}")
            follow = self.after_done.pop(message["motor"], None)
            if follow and event == "done" and message.get("outcome") == "REACHED":
                self.send(follow)
        elif event == "calibrated":
            row = self.rows.get(message["motor"])
            if row is not None:
                current = dict(row.get("ms_per_rev", {}))
                current["forward" if message["dir"] > 0 else "reverse"] = message["ms_per_rev"]
                self.show_rev(message["motor"], current)
            where = "motors.json에 저장" if message.get("saved") else "시뮬레이션이라 저장 안 함"
            text = (f"보정 {message['motor']} {'+' if message['dir'] > 0 else '-'} "
                    f"1회전 {message['ms_per_rev']} ms ({where})")
            self.write_log(text)
            self.status.set(text)
        elif event == "estop":
            self.set_estop(bool(message["on"]))
            self.write_log("비상정지 걸림: 모든 모터 정지" if self.estop else "킬 해제됨")
        elif event == "arduino":
            self.arduino_ok = bool(message.get("connected"))
            if self.arduino_ok:
                self.status.set("아두이노 다시 연결됨 (재시작됨)")
                self.write_log("아두이노 USB 다시 연결됨: 진행 중이던 동작 취소, 팔 위치 모름")
                self.home_arms(self.arm_names())
            else:
                self.after_done.clear()
                self.auto = False
                self.status.set(UNPLUGGED_TEXT)
                self.write_log("아두이노 USB 연결 끊김: 모든 동작 취소, 자동 모드 꺼짐")
            self.refresh_buttons()
        elif event == "reboot":
            self.set_estop(bool(message.get("estop")))
            self.status.set("아두이노가 재시작됐습니다.")
            self.write_log("아두이노 재시작: 진행 중이던 동작 취소, 팔 위치 모름")
            self.home_arms(self.arm_names())
        elif event == "level":
            if message.get("on"):
                self.write_log("뒤집기판 수평 스위치 눌림: 회전판을 돌릴 수 있습니다")
            else:
                self.write_log("뒤집기판 수평 스위치 안 눌림: 팔로 잡고 뒤집기를 역방향(-)으로 돌리면 스위치에서 멈춥니다")
        elif event == "switches":
            def state(on):
                return "눌림" if on else "안 눌림"
            text = (f"스위치: 원위치(22번) {state(message.get('flat'))}, "
                    f"뒤집힘(24번) {state(message.get('flipped'))}")
            if message.get("flat") and message.get("flipped"):
                text += " -> 둘 다 눌림: 배선 확인(빠진 선, NO 단자, GND)"
            self.status.set(text)
            self.write_log(text)
        elif event == "pins":
            self.show_pins(message.get("pins"))
            self.write_log("서보 핀: " + ", ".join(f"{name} {pin}" for name, pin in (message.get("pins") or {}).items()))
        elif event == "pins_refused":
            why = "모터가 동작 중" if message.get("reason") == "BUSY" else "잘못된 핀 번호"
            self.status.set(f"핀 변경 거절: {why}")
            self.write_log(f"핀 변경 거절: {why}")
        elif event == "vision_stalled":
            self.write_log("카메라 처리가 멈춰 카메라 정지 회전을 멈췄습니다")
        elif event == "reset_refused":
            self.status.set("킬스위치가 눌려 있습니다. 스위치를 먼저 풀고 '킬 해제'를 누르세요.")
            self.write_log("킬 해제 거절: 스위치가 아직 눌려 있음")
        elif event == "vision":
            self.set_vision(message.get("motors") or [], message.get("name"))
            self.write_log("카메라 연결됨" if self.vision_motors else
                           f"카메라 연결 끊김 ({message.get('reason', '')})")
        elif event == "measured":
            reason = {"vision_target": "카메라 정지", "open_loop_nominal_time": "카드 놓쳐 시간 정지",
                      "time_limit": "시간 상한 도달"}.get(message.get("stop_reason"), message.get("stop_reason"))
            text = (f"카메라 측정 #{message.get('id')} {message.get('motor')}: 목표 {message.get('target_deg'):g}° → "
                    f"실제 {message.get('rotated_deg')}° ({reason})")
            self.write_log(text)
            self.status.set(text)
            row = self.rows.get(message.get("motor"))
            if row is not None and row["turn_id"] is None:
                row["state"].configure(text=f"측정 {message.get('rotated_deg')}°")
        elif event == "auto":
            self.auto = bool(message["on"])
            self.write_log(f"자동 모드 {'켜짐' if self.auto else '꺼짐'}")
            self.refresh_buttons()
        elif event == "disconnected":
            # the motor server is gone: nothing a motor button sends can work now
            self.arduino_ok = False
            self.after_done.clear()
            self.status.set("모터 서버 연결 끊김: '서버 재시작'을 누르세요")
            self.write_log("서버 연결 종료")
            self.refresh_buttons()
        elif event != "ack":
            self.write_log(line)

    def show_rev(self, name: str, ms_per_rev: dict) -> None:
        row = self.rows.get(name)
        if row is not None:
            row["ms_per_rev"] = ms_per_rev
            row["rev"].configure(text=f"1회전 +{ms_per_rev['forward']} / -{ms_per_rev['reverse']} ms")

    def show_motor(self, name: str, turn_id, last) -> None:
        row = self.rows.get(name)
        if row is None:
            return
        row["turn_id"] = turn_id
        if turn_id is not None:
            text = f"회전 중 #{turn_id}"
        elif last:
            text = {"timeout": "완료(시간)", "stopped": "완료(정지)", "reached": "완료(도착)",
                    "estop": "비상정지"}.get(last.get("result"), "실패")
        else:
            text = "대기"
        row["state"].configure(text=text)
        self.refresh_buttons()

    def set_estop(self, on: bool) -> None:
        self.estop = on
        if on:
            self.after_done.clear()
            for name in self.rows:
                self.show_angle(name, None)
        self.kill_label.configure(text="● 비상정지 상태: 스위치를 풀고 '킬 해제'" if on else "")
        self.refresh_buttons()

    def refresh_buttons(self) -> None:
        manual = self.connected and not self.auto and not self.estop and self.arduino_ok
        for row in self.rows.values():
            busy = row["turn_id"] is not None
            for button in row["buttons"]:
                button.state(["!disabled"] if manual and not busy else ["disabled"])
        self.auto_button.configure(text="자동 모드 끄기" if self.auto else "자동 모드 켜기")
        for button in (self.auto_button, self.stop_all, self.restart_button, self.kill_button, self.reset_button,
                       self.level_button):
            button.state(["!disabled"] if self.connected else ["disabled"])
        self.pin_button.state(["!disabled"] if manual and not any(
            row["turn_id"] is not None for row in self.rows.values()) else ["disabled"])
        if self.estop or not self.arduino_ok:
            self.auto_button.state(["disabled"])
        self.sync_button.state(["disabled"] if self.syncing else ["!disabled"])
        self.camera_check.state(["!disabled"] if self.connected and self.vision_motors else ["disabled"])

    def write_log(self, text: str) -> None:
        self.log.insert("end", text + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 500:
            self.log.delete("1.0", "100.0")
        self.log.see("end")

    def close(self) -> None:
        self.disconnect()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    Panel(root)
    root.mainloop()


if __name__ == "__main__":
    main()
