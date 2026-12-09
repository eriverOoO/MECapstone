"""MECapstone rig console: one window for the Raspberry Pi, the Arduino, the camera, vision and the motors.

One SSH session starts card_vision/rig_link.py on the Pi. The Pi encodes each camera frame right
after capture and sends it straight to this PC over a direct TCP socket (falls back to the SSH
pipe), so the picture is never held back by vision. Vision results arrive as small overlays that
are drawn here on top of the same picture. Motor commands use the same session.

"시뮬레이션" runs everything on this PC: a synthetic camera and a simulated Arduino.
"""

import json
import math
import os
from pathlib import Path
import queue
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

from connection import APP_DATA, DEFAULT_PROJECT_DIR, Target, load_settings, write_json
from motor_panel import (ACCENT, BACKGROUND, ERROR, INK, MUTED, NEW_CONSOLE, NO_WINDOW, SURFACE, Panel,
                         remote_project, sync_archive, sync_command)

ROOT = Path(__file__).resolve().parents[1]
CARD_VISION = ROOT / "card_vision"
VIEW_W, VIEW_H = 854, 480  # fits a 1080p screen with the motor panel below
VIDEO_ACK = b"K"            # rig_link.py accepted the direct video socket
MAX_MESSAGE = 8 * 1024 * 1024  # a bigger length field means the stream is corrupt
FROZEN_S = 2.0              # no new frame this long: tell the operator the picture is old
OK, WARN, BAD, OFF = "#1a8f4c", "#c98a00", ERROR, "#8a9aa5"
POSE_TEXT = {"FRONT_DOWN": "앞면 · 칩 아래 (목표)", "FRONT_UP": "앞면 · 칩 위", "FRONT_LEFT": "앞면 · 칩 왼쪽",
             "FRONT_RIGHT": "앞면 · 칩 오른쪽", "BACK_VERTICAL": "뒷면 · 세로", "BACK_HORIZONTAL": "뒷면 · 가로",
             "UNKNOWN": "판별 중"}
HINT_TEXT = {"Card outline missing": "카드 윤곽 없음", "Multiple outlines": "윤곽이 여러 개",
             "Check focus / glare": "초점·반사 확인", "Hold card still": "카드가 움직이는 중",
             "Chip detail too weak": "칩이 흐릿함", "Multiple chip candidates": "칩 후보 여러 개",
             "Align card horizontally or vertically": "카드를 가로/세로로 맞추는 중",
             "Chip position uncertain": "칩 위치 불확실", "Candidate outside confirmed chip zone": "칩 영역 밖 후보",
             "Chip not confirmed": "칩 미확인", "Waiting for consistent frames": "연속 프레임 확인 중"}


# ----- programs on this PC --------------------------------------------------------------------
def ffmpeg_path() -> str:
    found = shutil.which("ffmpeg.exe") or shutil.which("ffmpeg")
    if found:
        return found
    local = Path(r"C:\msys64\ucrt64\bin\ffmpeg.exe")
    if local.is_file():
        return str(local)
    raise OSError("ffmpeg.exe를 찾을 수 없습니다 (영상 디코딩에 필요).")


def project_python() -> tuple[str, dict]:
    """The interpreter card_vision/python.ps1 would use (OpenCV etc.), with its environment."""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"  # pipes in UTF-8 like the Pi, not the Windows code page (Korean messages)
    venv = CARD_VISION / ".venv" / "Scripts" / "python.exe"
    if venv.is_file():
        return str(venv), env
    bundled = Path.home() / ".cache" / "codex-runtimes" / "codex-primary-runtime" / "dependencies" / "python" / "python.exe"
    deps, opencv = ROOT / ".deps", ROOT / ".deps-opencv4"
    if bundled.is_file() and deps.is_dir():
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in (opencv, deps) if p.is_dir())
        return str(bundled), env
    return shutil.which("python") or sys.executable, env


def decoder_command(width: int, height: int) -> list[str]:
    """H.264 -> RGB frames at the view size, with every decoder buffer turned off."""
    return [ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-threads", "1",
            "-flags", "low_delay", "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0",
            "-f", "h264", "-i", "pipe:0", "-vf", f"scale={width}:{height}:flags=fast_bilinear",
            "-pix_fmt", "rgb24", "-fps_mode", "passthrough", "-flush_packets", "1", "-f", "rawvideo", "pipe:1"]


# ----- one session with rig_link.py -----------------------------------------------------------
class Session:
    """Runs rig_link.py (over SSH or locally) and splits what it sends into video, overlays and lines."""

    def __init__(self, command: list[str], *, env=None, creationflags=0, video_host: str, events: queue.Queue):
        self.events = events
        self.video_host = video_host
        self.lock = threading.Lock()
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, env=env, creationflags=creationflags, bufsize=0)
        self.decoder = None
        self.frame = None           # newest decoded RGB frame (bytes) and when it arrived
        self.frame_size = None      # source width, height
        self.overlay = None         # newest vision overlay and when it arrived
        self.frames_shown = 0
        self.video_bytes = 0
        self.ping_sent: dict[str, float] = {}
        self.rtt_ms = None
        self.closed = False
        self.video_sock = None
        threading.Thread(target=self._read_lines, daemon=True).start()

    # lines on stderr: @S status, @M motor server, @E auto events, anything else diagnostics
    def _read_lines(self) -> None:
        for raw in self.process.stderr:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("@M "):
                self.events.put(("motor", line[3:]))
            elif line.startswith(("@S ", "@E ")):
                try:
                    message = json.loads(line[3:])
                except ValueError:
                    self.events.put(("log", line))
                    continue
                if line.startswith("@E "):
                    self.events.put(("auto", message))
                    continue
                if "pong" in message:
                    sent = self.ping_sent.pop(message["pong"], None)
                    if sent is not None:  # measured here, not in the 50 ms UI pump
                        self.rtt_ms = (time.monotonic() - sent) * 1000
                    continue
                if "video_offer" in message:
                    threading.Thread(target=self._open_video, args=(message["video_offer"],), daemon=True).start()
                self.events.put(("status", message))
            elif line.strip():
                self.events.put(("log", line))
        self.process.wait()
        self.events.put(("ended", self))

    def _open_video(self, offer) -> None:
        stream = None
        if offer:
            try:
                sock = socket.create_connection((self.video_host, offer["port"]), timeout=3)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
                sock.sendall(offer["token"].encode("ascii") + b"\n")
                # The Pi acknowledges an accepted socket; a rejected one (wrong address seen by the
                # Pi, proxy in between) is closed without it, and the video must go over SSH instead.
                if sock.recv(1) != VIDEO_ACK:
                    sock.close()
                    raise OSError("the Pi did not accept the direct connection")
                sock.settimeout(None)
                self.video_sock = sock
                stream = sock.makefile("rb", buffering=0)
                self.events.put(("status", {"video_path": "직접 연결 (TCP)"}))
            except OSError as error:
                self.events.put(("log", f"직접 영상 연결 실패 ({error}) · SSH로 받습니다"))
        if stream is None:
            self.send("#video stdout")
            stream = self.process.stdout
            self.events.put(("status", {"video_path": "SSH 경유 (직접 연결 불가)"}))
        self._read_video(stream)

    def _read_exact(self, stream, size: int) -> bytes | None:
        data = bytearray()
        while len(data) < size:
            chunk = stream.read(size - len(data))
            if not chunk:
                return None
            data += chunk
        return bytes(data)

    def _read_video(self, stream) -> None:
        try:
            self._read_messages(stream)
        except (OSError, ValueError) as error:
            self.events.put(("log", f"영상 수신 오류: {error}"))
        self.events.put(("status", {"video_path": "끊김"}))

    def _read_messages(self, stream) -> None:
        while not self.closed:
            head = self._read_exact(stream, 5)
            if head is None:
                break
            kind, size = head[:1], struct.unpack(">I", head[1:])[0]
            if kind not in (b"V", b"O", b"H") or size > MAX_MESSAGE:
                raise ValueError(f"corrupt video stream (kind {kind!r}, {size} bytes)")
            payload = self._read_exact(stream, size)
            if payload is None:
                break
            if kind == b"V":
                self.video_bytes += size
                if self.decoder is not None:
                    try:
                        self.decoder.stdin.write(payload)
                    except OSError:
                        break
            elif kind == b"O":
                try:
                    self.overlay = (json.loads(payload), time.monotonic())
                except ValueError:
                    continue  # one bad overlay: keep the video
            elif kind == b"H":
                header = json.loads(payload)
                self.frame_size = (header["width"], header["height"])
                if self.decoder is not None and self.decoder.poll() is None:
                    self.decoder.kill()  # a new stream: never leave the old decoder running
                self._start_decoder()

    def _start_decoder(self) -> None:
        try:
            self.decoder = subprocess.Popen(decoder_command(VIEW_W, VIEW_H), stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                            creationflags=NO_WINDOW, bufsize=0)
        except OSError as error:
            self.events.put(("log", str(error)))
            return
        threading.Thread(target=self._read_frames, args=(self.decoder,), daemon=True).start()

    def _read_frames(self, decoder) -> None:
        size = VIEW_W * VIEW_H * 3
        while True:
            frame = self._read_exact(decoder.stdout, size)
            if frame is None:
                return
            self.frame = (frame, time.monotonic())

    def ping(self) -> None:
        now = time.monotonic()
        self.ping_sent = {k: v for k, v in self.ping_sent.items() if now - v < 10}
        stamp = f"{now:.6f}"
        self.ping_sent[stamp] = now
        self.send(f"#ping {stamp}")

    def send(self, line: str) -> None:
        with self.lock:
            try:
                self.process.stdin.write((line + "\n").encode("utf-8"))
                self.process.stdin.flush()
            except (OSError, ValueError):
                pass

    def alive(self) -> bool:
        return self.process.poll() is None

    def close(self) -> None:
        self.closed = True
        try:
            self.process.stdin.close()  # rig_link stops its motors and exits on EOF
        except OSError:
            pass
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.terminate()
        if self.decoder is not None and self.decoder.poll() is None:
            self.decoder.kill()
        if self.video_sock is not None:
            try:
                self.video_sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.video_sock.close()


class MotorPort:
    """What Panel expects from its motorctl process: stdin.write/flush and poll()."""

    def __init__(self, session: Session):
        self.session = session
        self.stdin = self
        self.pending = ""

    def write(self, text: str) -> None:
        self.pending += text

    def flush(self) -> None:
        *lines, self.pending = self.pending.split("\n")
        for line in lines:
            if line.strip():
                self.session.send(line)

    def poll(self):
        return None if self.session.alive() else 0


class RigPanel(Panel):
    """The motor panel, driven through the console's session instead of its own SSH."""

    def __init__(self, root, parent, console):
        self.console = console
        super().__init__(root, parent)

    def toggle_connection(self) -> None:
        self.console.toggle()

    def disconnect(self, *, shutdown=None) -> None:
        self.console.disconnect()

    def restart_server(self) -> None:
        if self.process is None:
            return
        self.send("stop")
        self.send("shutdown")
        self.status.set("모터 서버 재시작 중…")
        self.root.after(1500, lambda: self.console.session and self.console.session.send("#motors retry"))

    def sync_to_pi(self) -> None:
        self.console.sync()

    def handle_signal(self, item: tuple) -> None:
        if item[0] == "ended":
            self.process = None
            self.set_connected(False)
        else:
            super().handle_signal(item)

    def handle_line(self, line: str) -> None:
        super().handle_line(line)
        try:
            message = json.loads(line)
        except ValueError:
            return
        if message.get("reply") and "link" in message:
            self.console.set_light("arduino", OK if not message.get("estop") else WARN,
                                   f"{message['link']}" + (" · 비상정지" if message.get("estop") else ""))
        elif message.get("event") == "estop":
            self.console.set_light("arduino", WARN if message["on"] else OK,
                                   "비상정지 걸림" if message["on"] else "킬 해제됨")
        elif message.get("event") == "reboot":
            self.console.set_light("arduino", WARN, "아두이노 재시작: 팔을 home으로 보낸 뒤 회전")
        elif message.get("event") == "disconnected":
            self.console.set_light("arduino", BAD, "모터 서버 연결 끊김")


# ----- the window -----------------------------------------------------------------------------
class Console:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.session: Session | None = None
        self.events: queue.Queue = queue.Queue()
        self.mode, self.profiles, self.preview, project_dir = load_settings()  # preview: kept for Pi Connect
        profile = self.profiles[self.mode]
        self.target_kind = tk.StringVar(root, value="pi" if profile.get("host") and profile.get("user") else "sim")
        self.host = tk.StringVar(root, value=profile.get("host", ""))
        self.user = tk.StringVar(root, value=profile.get("user", ""))
        self.port = tk.StringVar(root, value=profile.get("port", "22") or "22")
        self.project_dir = tk.StringVar(root, value=project_dir or DEFAULT_PROJECT_DIR)
        self.vision_on = tk.BooleanVar(root, value=True)       # Pi runs vision
        self.show_overlay = tk.BooleanVar(root, value=True)    # draw its result on the picture
        self.status = tk.StringVar(root, value="연결을 누르세요.")
        self.video_path = "-"
        self.last_frame_shown = 0.0
        self.frozen_reported = False
        self.shown_times = []
        self.retry_console = False
        self.lights = {}

        root.title("MECapstone | 리그 콘솔 (Pi · 아두이노 · 카메라 · 비전 · 모터)")
        root.configure(background=BACKGROUND)
        root.minsize(1200, 600)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.photo = tk.PhotoImage(width=VIEW_W, height=VIEW_H)
        self.build()
        self.fit_to_screen()
        self.panel.target_kind.set(self.target_kind.get())
        root.after(15, self.tick)
        root.after(100, self.pump)
        root.after(2000, self.ping)

    # ----- layout ------------------------------------------------------------------------
    def build(self) -> None:
        bar = ttk.Frame(self.root, padding=(12, 6, 12, 2))
        bar.pack(fill="x")
        ttk.Radiobutton(bar, text="시뮬레이션 (이 PC)", value="sim", variable=self.target_kind).grid(row=0, column=0)
        ttk.Radiobutton(bar, text="Raspberry Pi", value="pi", variable=self.target_kind).grid(row=0, column=1,
                                                                                              padx=(10, 6))
        for column, (label, var, width) in enumerate((("주소", self.host, 16), ("계정", self.user, 10),
                                                      ("포트", self.port, 5), ("Pi 폴더", self.project_dir, 24)),
                                                     start=1):
            ttk.Label(bar, text=label).grid(row=0, column=2 * column, padx=(8, 3))
            ttk.Entry(bar, textvariable=var, width=width).grid(row=0, column=2 * column + 1)
        self.connect_button = ttk.Button(bar, text="연결", style="Accent.TButton", command=self.toggle)
        self.connect_button.grid(row=0, column=10, padx=(12, 4))
        ttk.Button(bar, text="Pi로 코드 복사", command=self.sync).grid(row=0, column=11, padx=4)
        ttk.Button(bar, text="SSH 키 등록", command=self.register_key).grid(row=0, column=12, padx=4)

        middle = ttk.Frame(self.root, padding=(12, 4, 12, 0))
        middle.pack(fill="x")
        video = ttk.Frame(middle)
        video.pack(side="left")
        head = ttk.Frame(video)
        head.pack(fill="x")
        ttk.Label(head, text="카메라 + 비전 판별", font=("Malgun Gothic", 10, "bold")).pack(side="left")
        ttk.Checkbutton(head, text="비전 처리 (Pi)", variable=self.vision_on,
                        command=self.toggle_vision).pack(side="right")
        ttk.Checkbutton(head, text="판별 표시", variable=self.show_overlay).pack(side="right", padx=10)
        canvas = tk.Canvas(video, width=VIEW_W, height=VIEW_H, background="#101418", highlightthickness=0)
        canvas.pack()
        canvas.create_image(0, 0, image=self.photo, anchor="nw")
        canvas.create_text(VIEW_W / 2, VIEW_H / 2, text="영상 없음", fill="#8a9aa5", tags="idle",
                           font=("Malgun Gothic", 14))
        self.canvases = [canvas]

        side = ttk.Frame(middle, padding=(10, 24, 0, 0))
        side.pack(side="left", fill="both", expand=True)
        for key, title in (("pi", "라즈베리파이"), ("arduino", "아두이노"), ("camera", "카메라"), ("vision", "비전")):
            box = tk.Frame(side, background=SURFACE, padx=10, pady=5)
            box.pack(fill="x", pady=(0, 5))
            top = tk.Frame(box, background=SURFACE)
            top.pack(fill="x")
            dot = tk.Label(top, text="●", foreground=OFF, background=SURFACE, font=("Malgun Gothic", 13))
            dot.pack(side="left")
            tk.Label(top, text=title, background=SURFACE, foreground=INK,
                     font=("Malgun Gothic", 11, "bold")).pack(side="left", padx=(4, 0))
            detail = tk.Label(box, text="-", background=SURFACE, foreground=MUTED, anchor="w", justify="left",
                              wraplength=330)
            detail.pack(fill="x")
            self.lights[key] = (dot, detail)
        self.pose_label = tk.Label(side, text="", background=BACKGROUND, foreground=INK, anchor="w",
                                   justify="left", wraplength=340, font=("Malgun Gothic", 11, "bold"))
        self.pose_label.pack(fill="x", pady=(6, 0))
        self.latency = tk.Label(side, text="", background=BACKGROUND, foreground=MUTED, anchor="w",
                                justify="left", wraplength=340, font=("Malgun Gothic", 9))
        self.latency.pack(fill="x", pady=(6, 0))
        ttk.Label(self.root, textvariable=self.status, padding=(16, 2)).pack(fill="x")

        controls = ttk.Frame(self.root)
        controls.pack(fill="both", expand=True)
        self.panel = RigPanel(self.root, controls, self)

    def fit_to_screen(self) -> None:
        """Shrink the video (16:9) so the whole window, motor buttons included, fits on this screen."""
        global VIEW_W, VIEW_H
        self.root.update_idletasks()
        spare = self.root.winfo_screenheight() - 140 - self.root.winfo_reqheight()  # title bar, taskbar, a few log lines
        if spare >= 0:
            return
        VIEW_H = max(270, VIEW_H + spare) // 2 * 2
        VIEW_W = VIEW_H * 16 // 9 // 2 * 2
        self.photo.configure(width=VIEW_W, height=VIEW_H)
        canvas = self.canvases[0]
        canvas.configure(width=VIEW_W, height=VIEW_H)
        canvas.coords("idle", VIEW_W / 2, VIEW_H / 2)
        self.root.minsize(min(1300, self.root.winfo_screenwidth() - 20), 0)

    def set_light(self, key: str, color: str, text: str) -> None:
        dot, detail = self.lights[key]
        dot.configure(foreground=color)
        detail.configure(text=text)

    # ----- connection --------------------------------------------------------------------
    def fields(self) -> dict:
        return {"host": self.host.get(), "user": self.user.get(), "port": self.port.get(), "source": ""}

    def save_settings(self) -> None:
        # connections.json is shared with Pi Connect: change only what this window edits, and keep
        # Pi Connect's bind address ("source") and preview choice.
        edited = {key: value for key, value in self.fields().items() if key != "source"}
        self.profiles[self.mode] = {**self.profiles.get(self.mode, {}), **edited}
        APP_DATA.mkdir(parents=True, exist_ok=True)
        write_json(APP_DATA / "connections.json", {"mode": self.mode, "profiles": self.profiles, "preview": self.preview,
                                                   "project_dir": self.project_dir.get().strip()})

    def toggle(self) -> None:
        if self.session is not None:
            self.disconnect()
        else:
            self.connect()

    def connect(self, *, console_login: bool = False) -> None:
        simulated = self.target_kind.get() == "sim"
        self.panel.target_kind.set(self.target_kind.get())
        try:
            if simulated:
                python, env = project_python()
                command = [python, "-u", str(CARD_VISION / "rig_link.py"), "--camera", "demo", "--fake", "--no-auto"]
                session = Session(command, env=env, creationflags=NO_WINDOW, video_host="127.0.0.1",
                                  events=self.events)
            else:
                target = Target.from_fields(self.fields())
                self.save_settings()
                key_login = not console_login and any((Path.home() / ".ssh" / name).is_file()
                                                      for name in ("id_ed25519", "id_ecdsa", "id_rsa"))
                remote = (f"cd {shlex.quote(remote_project(self.project_dir.get()))} && "
                          f"exec python3 -u rig_link.py --serial {shlex.quote(self.panel.serial_port.get().strip() or 'auto')}")
                options = ["-o", "IPQoS=lowdelay"] + (["-o", "BatchMode=yes"] if key_login else [])
                command = [*target.ssh_args(), *options, "-T", target.host, remote]
                self.retry_console = key_login  # if the key is refused, ask for the password once
                session = Session(command, creationflags=NO_WINDOW if key_login else NEW_CONSOLE,
                                  video_host=target.host, events=self.events)
        except (OSError, ValueError) as error:
            self.status.set(f"연결 실패: {error}")
            return
        self.session = session
        self.session_started = time.monotonic()
        self.panel.process = MotorPort(session)
        self.connect_button.configure(text="끊기")
        self.panel.connect_button.configure(text="끊기")
        for key in self.lights:
            self.set_light(key, OFF, "확인 중…")
        self.set_light("pi", WARN, "시뮬레이션 시작 중…" if simulated else
                       "SSH 접속 중… (비밀번호 창이 뜨면 입력)" if not self.retry_console else "SSH 키로 접속 중…")
        self.status.set("연결 중…")

    def disconnect(self) -> None:
        session, self.session = self.session, None
        if session is not None:
            session.send("stop")
            threading.Thread(target=session.close, daemon=True).start()
        self.panel.process = None
        self.panel.set_connected(False)
        self.connect_button.configure(text="연결")
        for key in self.lights:
            self.set_light(key, OFF, "-")
        for canvas in self.canvases:
            canvas.itemconfigure("idle", state="normal")
        self.status.set("연결을 끊었습니다.")

    def toggle_vision(self) -> None:
        if self.session is not None:
            self.session.send("#vision on" if self.vision_on.get() else "#vision off")

    def ping(self) -> None:
        if self.session is not None and self.session.alive():
            self.session.ping()
        self.root.after(2000, self.ping)

    # ----- tools -------------------------------------------------------------------------
    def sync(self) -> None:
        if self.target_kind.get() != "pi":
            self.status.set("코드 복사는 Raspberry Pi를 선택했을 때 씁니다.")
            return
        try:
            target = Target.from_fields(self.fields())
            data, count = sync_archive()
            command = [*target.ssh_args(), "-T", target.host, sync_command(self.project_dir.get())]
        except (OSError, ValueError) as error:
            self.status.set(f"코드 복사 실패: {error}")
            return
        if self.session is not None:
            self.disconnect()
        self.save_settings()
        self.status.set(f"Pi로 {count}개 파일 복사 중… (새 창에서 로그인을 요청할 수 있습니다)")

        def run() -> None:
            try:
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           creationflags=NEW_CONSOLE)
                output, _ = process.communicate(data, timeout=180)
                ok = process.returncode == 0 and b"SYNC_OK" in output
                self.events.put(("log", "코드 복사 완료 · 연결을 누르세요" if ok else
                                 f"코드 복사 실패 (종료 코드 {process.returncode})"))
            except (OSError, subprocess.TimeoutExpired) as error:
                self.events.put(("log", f"코드 복사 실패: {error}"))

        threading.Thread(target=run, daemon=True).start()

    def register_key(self) -> None:
        """Open a console that creates an SSH key (if none) and adds it to the Pi: no password afterwards."""
        try:
            target = Target.from_fields(self.fields())
        except ValueError as error:
            self.status.set(str(error))
            return
        key = Path.home() / ".ssh" / "id_ed25519"
        steps = []
        if not key.is_file():
            steps.append(f'ssh-keygen -t ed25519 -N "" -f "{key}"')
        install = "umask 077; mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && echo KEY_INSTALLED"
        steps.append(f'type "{key}.pub" | ssh -p {target.port} {target.user}@{target.host} "{install}"')
        script = " && ".join(steps) + " && echo. && echo 완료: 이 창을 닫고 연결을 누르세요."
        subprocess.Popen(["cmd.exe", "/k", script], creationflags=NEW_CONSOLE)
        self.status.set("새 창에서 라즈베리파이 비밀번호를 한 번 입력하면 이후로는 묻지 않습니다.")

    # ----- incoming ----------------------------------------------------------------------
    def pump(self) -> None:
        try:
            self._pump()
        except Exception as error:  # noqa: BLE001 - one bad message must not stop all later updates
            self.panel.write_log(f"콘솔 오류: {type(error).__name__}: {error}")
        finally:
            self.root.after(50, self.pump)

    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "motor":
                    self.panel.messages.put(payload)
                elif kind == "status":
                    self.on_status(payload)
                elif kind == "auto":
                    self.panel.write_log(f"자동: {json.dumps(payload, ensure_ascii=False)[:160]}")
                elif kind == "log":
                    self.panel.write_log(payload)
                elif kind == "ended":
                    self.on_ended(payload)
        except queue.Empty:
            pass

    def on_ended(self, session: Session) -> None:
        if session is not self.session:
            return
        quick = time.monotonic() - self.session_started < 15
        if self.retry_console and quick and session.process.returncode == 255:
            self.panel.write_log("SSH 키 로그인이 거절됐습니다 · 비밀번호 창으로 다시 접속합니다")
            self.session = None
            self.connect(console_login=True)
            return
        self.panel.messages.put(("ended", self.panel.process))
        self.disconnect()
        code = session.process.returncode
        self.status.set("세션이 끝났습니다." if code == 0 else
                        f"세션이 끝났습니다 (종료 코드 {code}). 로그를 확인하세요: SSH 주소·계정, Pi 폴더, 'Pi로 코드 복사'")
        if code == 255:
            self.set_light("pi", BAD, "SSH 접속 실패")

    def on_status(self, message: dict) -> None:
        if "pi" in message:
            pi = message["pi"]
            parts = [pi.get("host", "")] if pi.get("host") else []
            if "cpu_temp_c" in pi:
                parts.append(f"{pi['cpu_temp_c']}°C")
            if "load" in pi:
                parts.append(f"부하 {pi['load']}")
            throttled = pi.get("throttled")
            if throttled and throttled != "0x0":
                parts.append(f"전원/발열 경고 {throttled}")
            hot = pi.get("cpu_temp_c", 0) >= 80 or (throttled and throttled != "0x0")
            self.set_light("pi", WARN if hot else OK, " · ".join(parts) or "연결됨")
        if "arduino" in message:
            info = message["arduino"]
            if info.get("ok"):
                self.set_light("arduino", OK, "연결됨 (펌웨어 확인 중)")
            else:
                self.set_light("arduino", BAD, f"연결 안 됨: {info.get('error', '')[-90:]}")
        if message.get("video") or message.get("arduino", {}).get("ok"):
            self.status.set("연결됨")
        if "camera" in message:
            info = message["camera"]
            self.set_light("camera", OK if info.get("ok") else BAD,
                           info.get("name", "") if info.get("ok") else f"없음: {info.get('error', '')[-90:]}")
        if "video_path" in message:
            self.video_path = message["video_path"]
        if message.get("camera_fps") is not None:
            self.set_light("camera", OK, f"{message['camera_fps']:.0f} fps · {self.video_path}"
                           + (f" · 늦은 프레임 {message['encoder_dropped']}개 버림" if message.get("encoder_dropped") else ""))
        if "vision_enabled" in message:
            if not message["vision_enabled"]:
                self.set_light("vision", OFF, "꺼짐 (비전 처리 체크)")
            elif message.get("vision_fps") is not None:
                self.set_light("vision", OK, f"{message['vision_fps']:.0f} fps · {message.get('vision_ms', 0):.0f} ms/프레임")
        if "fatal" in message:
            self.status.set(f"Pi 오류: {message['fatal']}")
            self.panel.write_log(f"rig_link 오류: {message['fatal']}")

    # ----- video -------------------------------------------------------------------------
    def tick(self) -> None:
        try:
            self._tick()
        except Exception as error:  # noqa: BLE001 - keep drawing later frames
            self.panel.write_log(f"화면 오류: {type(error).__name__}: {error}")
        finally:
            self.root.after(8, self.tick)

    def _tick(self) -> None:
        session = self.session
        if session is not None and session.frame is not None and session.frame[1] > self.last_frame_shown:
            frame, arrived = session.frame
            self.last_frame_shown = arrived
            self.photo.configure(data=b"P6 %d %d 255 " % (VIEW_W, VIEW_H) + frame, format="PPM")
            for canvas in self.canvases:
                canvas.itemconfigure("idle", state="hidden")
            now = time.monotonic()
            self.shown_times = [t for t in self.shown_times if now - t < 2] + [now]
            self.draw_overlay(session)
            self.show_latency(session)
            self.frozen_reported = False
        elif (session is not None and session.frame is not None and not self.frozen_reported
              and time.monotonic() - session.frame[1] > FROZEN_S):
            self.frozen_reported = True  # the picture on screen is old: say so instead of looking live
            self.panel.write_log(f"영상이 {FROZEN_S:.0f}초 넘게 멈췄습니다 (네트워크 또는 Pi 확인)")

    def draw_overlay(self, session: Session) -> None:
        canvas = self.canvases[0]
        canvas.delete("overlay")
        if not self.show_overlay.get():
            self.pose_label.configure(text="")
            return
        cx, cy, r = VIEW_W / 2, VIEW_H / 2, 0.4 * VIEW_H
        canvas.create_line(cx - r, cy, cx + r, cy, fill="#cdd0d3", tags="overlay")
        canvas.create_line(cx, cy - r, cx, cy + r, fill="#cdd0d3", tags="overlay")
        if session.overlay is None or session.frame_size is None or not self.vision_on.get():
            self.pose_label.configure(text="비전 처리 꺼짐" if not self.vision_on.get() else "")
            return
        data, arrived = session.overlay
        stale = time.monotonic() - arrived > 0.6
        sx, sy = VIEW_W / session.frame_size[0], VIEW_H / session.frame_size[1]

        def flat(points):
            return [v for x, y in points for v in (x * sx, y * sy)]

        held = bool(data.get("held"))
        if data.get("card"):
            canvas.create_polygon(*flat(data["card"]), outline="#888" if stale else "#41beff", fill="",
                                  width=2, dash=(6, 4) if held else None, tags="overlay")
            quad = data["card"]
            a = ((quad[0][0] + quad[3][0]) / 2 * sx, (quad[0][1] + quad[3][1]) / 2 * sy)
            b = ((quad[1][0] + quad[2][0]) / 2 * sx, (quad[1][1] + quad[2][1]) / 2 * sy)
            canvas.create_line(*a, *b, fill="#3ce4ff", width=2, tags="overlay")
        if data.get("gripper_axis_deg") is not None:
            theta = math.radians(data["gripper_axis_deg"] % 180)
            dx, dy = r * math.cos(theta), r * math.sin(theta)
            canvas.create_line(cx - dx, cy - dy, cx + dx, cy + dy, fill="#ffc832", width=2, tags="overlay")
        if data.get("chip"):
            canvas.create_polygon(*flat(data["chip"]), fill="",
                                  outline="#55e66e" if data.get("chip_detected") else "#fab937", width=2,
                                  tags="overlay")
        pose = data.get("stable_pose", "UNKNOWN")
        text = f"판별: {POSE_TEXT.get(pose, pose)}"
        if pose == "UNKNOWN" and data.get("pose") not in (None, "UNKNOWN"):
            text += f"  (이번 프레임: {POSE_TEXT.get(data['pose'], data['pose'])})"
        elif pose == "UNKNOWN" and data.get("hint"):
            text += f"  ({HINT_TEXT.get(data['hint'], data['hint'])})"
        if data.get("axis_deg") is not None:
            text += f"   ·   카드 축 {data['axis_deg']:.1f}°"
        if data.get("chip_presence"):
            text += f"   ·   칩 {data['chip_presence']}"
        if data.get("control"):
            text += f"   ·   제어: {data['control']}"
        if held:
            text += "   ·   검출이 잠깐 끊김: 직전 결과 유지"
        if stale:
            text += "   (판별 결과 지연)"
        banner = POSE_TEXT.get(pose, pose)
        if data.get("axis_deg") is not None:
            banner += f"   축 {data['axis_deg']:.1f}°"
        if held:
            banner += "   (유지)"
        if data.get("control"):
            banner += f"   |   {data['control']}"
        canvas.create_rectangle(0, 0, VIEW_W, 30, fill="#14242b", outline="", tags="overlay")
        canvas.create_text(10, 15, anchor="w", text=banner, tags="overlay", font=("Malgun Gothic", 12, "bold"),
                           fill="#888888" if stale else "#7dffa0" if pose == "FRONT_DOWN" else "#e1fffa")
        self.pose_label.configure(text=text.replace("   ·   ", "\n"), foreground=OK if pose == "FRONT_DOWN" else INK)

    def show_latency(self, session: Session) -> None:
        fps = max(0, len(self.shown_times) - 1) / 2
        parts = [f"PC 표시 {fps:.0f} fps"]
        if session.rtt_ms is not None:
            parts.append(f"네트워크 왕복 {session.rtt_ms:.0f} ms")
        if session.overlay is not None:
            parts.append(f"비전 결과 (캡처→판별 끝) {session.overlay[0].get('age_ms', 0):.0f} ms")
        parts.append(f"영상 {session.video_bytes * 8 / max(time.monotonic() - self.session_started, 1) / 1e6:.1f} Mbps 평균")
        self.latency.configure(text="\n".join(parts) + "\n영상은 비전과 별개로 캡처 직후 인코딩·전송")

    def close(self) -> None:
        if self.session is not None:
            self.session.send("stop")
            self.session.close()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    Console(root)
    root.mainloop()


if __name__ == "__main__":
    main()
