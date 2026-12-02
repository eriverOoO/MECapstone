"""Windows GUI for connecting to the Raspberry Pi and opening the live camera."""

import argparse
import ctypes
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
from tkinter import font, messagebox, ttk

from connection import APP_DATA, PREVIEWS, Target, camera_command, load_settings, player_path, run_camera, write_json


MODES = {
    "wifi": ("Wi-Fi", "PC와 라즈베리파이를 같은 Wi-Fi에 연결하세요."),
    "usb": ("USB 케이블", "Pi의 USB Gadget과 Windows의 Raspberry Pi USB 네트워크 어댑터가 필요합니다."),
    "ethernet": ("랜선", "랜선을 연결하고 라즈베리파이의 유선 IP 주소를 입력하세요."),
}
SURFACE = "#ffffff"
BACKGROUND = "#edf2f5"
INK = "#182935"
MUTED = "#405967"
ACCENT = "#00665a"
ERROR = "#9b322e"


class App:
    def __init__(self, root):
        self.root = root
        self.mode, self.profiles, preview, project_dir = load_settings()
        self.fields = {key: tk.StringVar(root, value=value) for key, value in self.profiles[self.mode].items()}
        self.preview = tk.StringVar(root, value=PREVIEWS[preview])
        self.project_dir = tk.StringVar(root, value=project_dir)
        self.session = None
        self.worker = None
        self.retired = []
        self.closing = False
        self.status_text = tk.StringVar(root, value="연결 대기 중")

        root.title("MECapstone | Raspberry Pi 연결")
        root.configure(background=BACKGROUND)
        root.minsize(570, 500)
        root.geometry("690x555")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        self.select_mode(self.mode)
        root.after(250, self.poll_camera)

    def build(self):
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            font.nametofont(name).configure(family="Malgun Gothic", size=10)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TEntry", padding=8, foreground=INK, fieldbackground=SURFACE,
                        bordercolor="#b9c9d1", lightcolor=SURFACE, darkcolor=SURFACE)
        style.map("TEntry", bordercolor=[("focus", ACCENT)])
        for name, background, color, hover in (
            ("Mode", "#edf2f5", INK, "#dfe9ee"),
            ("Selected", "#d9eee9", "#07584e", "#c7e4dc"),
            ("Secondary", "#e6eef2", INK, "#d6e5ec"),
            ("Primary", ACCENT, SURFACE, "#005148"),
        ):
            style.configure(f"{name}.TButton", background=background, foreground=color,
                            padding=(12, 9), borderwidth=0, focusthickness=2, focuscolor="#7fb1ab")
            style.map(f"{name}.TButton", background=[("disabled", "#e0e7ea"), ("active", hover)],
                      foreground=[("disabled", "#4e626d")])

        header = tk.Frame(self.root, background="#172e3d", padx=24, pady=16)
        header.pack(fill="x")
        tk.Label(header, text="Raspberry Pi 연결", background="#172e3d", foreground=SURFACE,
                 font=("Malgun Gothic", 19, "bold"), anchor="w").pack(fill="x")

        card = tk.Frame(self.root, background=SURFACE, padx=20, pady=15)
        card.pack(fill="both", expand=True, padx=20, pady=(15, 10))
        tk.Label(card, text="연결 방식", background=SURFACE, foreground=INK,
                 font=("Malgun Gothic", 10, "bold"), anchor="w").pack(fill="x")
        modes = tk.Frame(card, background=SURFACE)
        modes.pack(fill="x", pady=(7, 5))
        self.mode_buttons = {}
        for mode, (label, _) in MODES.items():
            button = ttk.Button(modes, text=label, command=lambda selected=mode: self.select_mode(selected))
            button.pack(side="left", padx=(0, 7))
            self.mode_buttons[mode] = button
        self.hint = tk.Label(card, background=SURFACE, foreground=MUTED, anchor="w", justify="left")
        self.hint.pack(fill="x", pady=(0, 10))
        self.hint.bind("<Configure>", lambda event: self.hint.configure(wraplength=event.width))

        form = tk.Frame(card, background=SURFACE)
        form.pack(fill="x")
        form.columnconfigure(0, weight=3, uniform="form")
        form.columnconfigure(1, weight=2, uniform="form")
        for row, column, key, label in (
            (0, 0, "host", "라즈베리파이 주소"),
            (0, 1, "user", "SSH 계정"),
            (2, 0, "source", "이 PC의 연결 IP (선택)"),
            (2, 1, "port", "SSH 포트"),
        ):
            pad = (0, 14) if column == 0 else 0
            tk.Label(form, text=label, background=SURFACE, foreground=INK, anchor="w").grid(
                row=row, column=column, sticky="ew", padx=pad, pady=((8 if row else 0), 3),
            )
            ttk.Entry(form, textvariable=self.fields[key], width=12).grid(
                row=row + 1, column=column, sticky="ew", padx=pad,
            )
        tk.Label(form, text="Pi의 card_vision 폴더", background=SURFACE, foreground=INK, anchor="w").grid(
            row=4, column=0, sticky="ew", pady=(8, 3))
        self.project_entry = ttk.Entry(form, textvariable=self.project_dir)
        self.project_entry.grid(row=5, column=0, sticky="ew", padx=(0, 14))
        tk.Label(form, text="미리보기", background=SURFACE, foreground=INK, anchor="w").grid(
            row=4, column=1, sticky="ew", pady=(8, 3))
        self.preview_menu = ttk.Combobox(form, textvariable=self.preview, values=list(PREVIEWS.values()), state="readonly")
        self.preview_menu.grid(row=5, column=1, sticky="ew")
        self.preview_menu.bind("<<ComboboxSelected>>", self.update_project_entry)
        self.update_project_entry()

        actions = tk.Frame(card, background=SURFACE)
        actions.pack(fill="x", pady=(14, 0))
        ttk.Button(actions, text="SSH 터미널 열기", style="Secondary.TButton",
                   command=self.open_shell).pack(side="left")
        self.camera_button = ttk.Button(actions, text="카메라 보기", style="Primary.TButton",
                                        command=self.toggle_camera)
        self.camera_button.pack(side="right")

        footer = tk.Frame(self.root, background=BACKGROUND)
        footer.pack(fill="x", padx=21, pady=(0, 12))
        self.status_label = tk.Label(footer, textvariable=self.status_text, background=BACKGROUND,
                                     foreground=MUTED, anchor="w", justify="left")
        self.status_label.pack(fill="x")
        self.status_label.bind("<Configure>", lambda event: self.status_label.configure(wraplength=event.width))

    def fields_values(self):
        return {key: value.get() for key, value in self.fields.items()}

    def preview_key(self):
        return next(key for key, label in PREVIEWS.items() if label == self.preview.get())

    def update_project_entry(self, event=None):
        self.project_entry.configure(state="disabled" if self.preview_key() == "raw" else "normal")

    def select_mode(self, mode):
        self.profiles[self.mode] = self.fields_values()
        self.mode = mode
        for key, value in self.profiles[mode].items():
            self.fields[key].set(value)
        for name, button in self.mode_buttons.items():
            button.configure(style="Selected.TButton" if name == mode else "Mode.TButton")
        self.hint.configure(text=MODES[mode][1])

    def save(self):
        self.profiles[self.mode] = self.fields_values()
        APP_DATA.mkdir(parents=True, exist_ok=True)
        write_json(APP_DATA / "connections.json", {"mode": self.mode, "profiles": self.profiles,
                                                   "preview": self.preview_key(), "project_dir": self.project_dir.get().strip()})

    def set_status(self, message, state="idle"):
        self.status_text.set(message)
        self.status_label.configure(foreground={"error": ERROR, "live": ACCENT}.get(state, MUTED))

    def console(self, *args):
        python = Path(sys.executable)
        if python.stem.lower() == "pythonw":
            python = python.with_name("python.exe")
        return subprocess.Popen(
            [str(python), str(Path(__file__).resolve()), *args], creationflags=subprocess.CREATE_NEW_CONSOLE,
        )

    def open_shell(self):
        try:
            target = Target.from_fields(self.fields_values())
            target.ssh_args()
            self.save()
            self.console("--shell", json.dumps(self.fields_values()))
        except (OSError, ValueError) as error:
            self.set_status(str(error), "error")
            return
        if self.worker is None:
            self.set_status("SSH 터미널을 열었습니다. 로그인 요청은 터미널에 표시됩니다.")

    def toggle_camera(self):
        if self.worker is not None:
            self.request_stop()
            return
        session = None
        try:
            target = Target.from_fields(self.fields_values())
            target.ssh_args()
            player_path()
            preview = self.preview_key()
            project_dir = self.project_dir.get().strip()
            camera_command(preview, project_dir)
            self.save()
            session = Path(tempfile.mkdtemp(prefix="mecapstone-pi-"))
            write_json(session / "request.json", {**self.fields_values(), "preview": preview, "project_dir": project_dir})
            self.worker = self.console("--camera", str(session))
        except (OSError, ValueError) as error:
            if session is not None:
                shutil.rmtree(session, ignore_errors=True)
            self.set_status(str(error), "error")
            return
        self.session = session
        self.camera_button.configure(text="카메라 닫기")
        self.set_status("카메라용 SSH 터미널을 여는 중…")

    def request_stop(self):
        if self.session is not None:
            (self.session / "stop").touch()
            self.camera_button.state(["disabled"])
            self.set_status("카메라를 닫는 중…")

    def poll_camera(self):
        if self.worker is not None and self.session is not None:
            try:
                status = json.loads((self.session / "status.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                status = None
            ended = self.worker.poll() is not None
            if status and not (self.session / "stop").exists():
                self.set_status(status["message"], status["state"])
            if status and status["state"] == "closed":
                self.set_status(status["message"])
            if ended or (status and status["state"] in {"closed", "error"}):
                if ended and (not status or status["state"] not in {"closed", "error"}):
                    self.set_status("카메라 터미널이 종료됐습니다.")
                self.retired.append((self.worker, self.session))
                self.worker = self.session = None
                self.camera_button.configure(text="카메라 보기")
                self.camera_button.state(["!disabled"])

        for process, directory in self.retired[:]:
            if process.poll() is not None:
                shutil.rmtree(directory, ignore_errors=True)
                self.retired.remove((process, directory))
        if self.closing and self.worker is None:
            for process, directory in self.retired:
                if process.poll() is None:
                    process.terminate()
                    process.wait()
                shutil.rmtree(directory, ignore_errors=True)
            self.root.destroy()
            return
        self.root.after(250, self.poll_camera)

    def close(self):
        try:
            self.save()
        except OSError as error:
            messagebox.showwarning("연결 설정 저장", str(error), parent=self.root)
        self.closing = True
        self.request_stop()


def main():
    parser = argparse.ArgumentParser()
    workers = parser.add_mutually_exclusive_group()
    workers.add_argument("--shell")
    workers.add_argument("--camera", type=Path)
    args = parser.parse_args()
    if args.shell:
        ctypes.windll.kernel32.SetConsoleTitleW("MECapstone | Raspberry Pi SSH")
        target = Target.from_fields(json.loads(args.shell))
        print(f"Raspberry Pi SSH · {target.user}@{target.host}", flush=True)
        result = subprocess.call([*target.ssh_args(), target.host])
        if result:
            input("SSH 터미널을 닫으려면 Enter를 누르세요. ")
    elif args.camera:
        ctypes.windll.kernel32.SetConsoleTitleW("MECapstone | 카메라 SSH 로그인")
        state, message = run_camera(args.camera)
        if state == "error":
            print(message, flush=True)
            input("이 창을 닫으려면 Enter를 누르세요. ")
    else:
        root = tk.Tk()
        App(root)
        root.mainloop()


if __name__ == "__main__":
    main()
