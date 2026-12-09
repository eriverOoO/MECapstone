"""OpenSSH and camera playback for the MECapstone Windows launcher."""

import base64
from dataclasses import dataclass
from io import TextIOWrapper
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from threading import Event, Thread
from time import sleep


DIRECTORY = Path(__file__).resolve().parent
APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MECapstone" / "PiConnect"
PREVIEWS = {"vision": "영상 + 카드 판별", "auto": "영상 + 판별 + 모터 자동 모드",
            "camera": "영상만 · 비교 측정", "raw": "기본 카메라 스트림"}
DEFAULT_PROJECT_DIR = "MECapstone/card_vision"
PROFILES = {
    "wifi": {"host": "raspberrypi.local", "user": "", "port": "22", "source": ""},
    "usb": {"host": "10.12.194.1", "user": "", "port": "22", "source": ""},
    "ethernet": {"host": "", "user": "", "port": "22", "source": ""},
}


def load_settings():
    try:
        saved = json.loads((APP_DATA / "connections.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    stored_profiles = saved.get("profiles")
    if not isinstance(stored_profiles, dict):
        stored_profiles = {}
    profiles = {name: defaults.copy() for name, defaults in PROFILES.items()}
    for name, profile in profiles.items():
        values = stored_profiles.get(name)
        if isinstance(values, dict):
            profile.update({key: values[key] for key in profile if isinstance(values.get(key), str)})
    mode = saved.get("mode")
    preview = saved.get("preview")
    project_dir = saved.get("project_dir")
    return ((mode if isinstance(mode, str) and mode in profiles else "wifi"), profiles,
            (preview if isinstance(preview, str) and preview in PREVIEWS else "vision"),
            (project_dir if isinstance(project_dir, str) and project_dir.strip() else DEFAULT_PROJECT_DIR))


def write_json(path, data):
    # Keep partially written files out of the GUI's polling loop.
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                sleep(0.025)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class Target:
    host: str
    user: str
    port: str
    source: str

    @classmethod
    def from_fields(cls, fields):
        host = fields["host"].strip()
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            ipaddress.ip_address(host)
            # Python accepts any text as an IPv6 scope ("fe80::1%<anything>"); the host goes into
            # ssh and cmd.exe command lines, so only an interface name or number may follow '%'.
            if "%" in host and not re.fullmatch(r"[^%]+%[A-Za-z0-9_.-]{1,32}", host):
                raise ValueError("라즈베리파이의 IP 주소 또는 호스트 이름을 입력하세요.")
        except ValueError:
            labels = host.removesuffix(".").split(".")
            valid_label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
            if len(host) > 253 or not all(re.fullmatch(valid_label, label) for label in labels):
                raise ValueError("라즈베리파이의 IP 주소 또는 호스트 이름을 입력하세요.") from None

        user = fields["user"].strip()
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
            raise ValueError("라즈베리파이의 SSH 계정 이름을 확인하세요.")

        port = fields["port"].strip()
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError("SSH 포트는 1에서 65535 사이여야 합니다.")

        source = fields["source"].strip()
        if source:
            try:
                ipaddress.ip_address(source)
            except ValueError:
                raise ValueError("이 PC의 연결 IP를 입력하거나 칸을 비워 두세요.") from None
        if any(ch.isspace() for ch in host + source):
            raise ValueError("IP 주소에서 공백을 지워 주세요.")
        return cls(host, user, str(int(port)), source)

    def ssh_args(self):
        ssh = shutil.which("ssh.exe")
        if not ssh:
            raise OSError("Windows OpenSSH 클라이언트(ssh.exe)를 찾을 수 없습니다.")
        args = [
            ssh, "-p", self.port, "-l", self.user,
            "-o", "StrictHostKeyChecking=ask", "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
        ]
        if self.source:
            args.extend(["-b", self.source])
        return args


def player_path():
    player = shutil.which("ffplay.exe")
    if player:
        return player
    local_player = Path(r"C:\msys64\ucrt64\bin\ffplay.exe")
    if local_player.is_file():
        return str(local_player)
    raise OSError("ffplay.exe를 찾을 수 없습니다. FFmpeg가 설치된 위치를 확인하세요.")


def camera_command(preview, project_dir):
    if preview not in PREVIEWS:
        raise ValueError("미리보기 모드를 확인하세요.")
    if preview != "raw" and (not project_dir.strip() or any(ord(char) < 32 for char in project_dir)):
        raise ValueError("라즈베리파이의 card_vision 폴더 경로를 입력하세요.")
    script = (DIRECTORY / "capture.sh").read_text(encoding="utf-8")
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return f'exec sh -c "$(printf %s {encoded} | base64 -d)" mecapstone {shlex.join((preview, project_dir))}'


def relay_video(source, destination, chunk):
    try:
        with destination:
            while chunk:
                destination.write(chunk)
                destination.flush()
                chunk = source.read1(65536)
    except BrokenPipeError:
        pass


def run_camera(session):
    request = json.loads((session / "request.json").read_text(encoding="utf-8"))
    target = Target.from_fields(request)
    preview = request.get("preview", "raw")
    finished = Event()
    ssh = player = None

    def status(state, message):
        write_json(session / "status.json", {"state": state, "message": message})

    def stop_requested():
        return (session / "stop").exists()

    def stop_process(process):
        if process is not None and process.poll() is None:
            process.terminate()

    def end_ssh():
        if ssh is None or ssh.poll() is not None:
            return
        ssh.stdin.close()
        try:
            ssh.wait(timeout=2)
        except subprocess.TimeoutExpired:
            stop_process(ssh)

    def watch_stop():
        while not finished.wait(0.2):
            if stop_requested():
                stop_process(player)
                end_ssh()
                return

    def play(stream, first_chunk):
        nonlocal player
        status("loading", "카메라 영상이 도착했습니다. 재생 창을 여는 중…")
        if stop_requested():
            return False
        player = subprocess.Popen(
            [player_path(), "-hide_banner", "-loglevel", "info", "-stats", "-autoexit", "-framedrop", "-an",
             "-fflags", "nobuffer", "-flags", "low_delay", "-probesize", "32768", "-analyzeduration", "100000",
             "-x", "960", "-y", "540", "-window_title", "MECapstone | Raspberry Pi Camera",
             "-f", "mpegts", "-i", "pipe:0"],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if stop_requested():
            stop_process(player)
        relay = Thread(target=relay_video, args=(stream, player.stdin, first_chunk), daemon=True)
        relay.start()
        opened = False
        with TextIOWrapper(player.stderr, encoding="utf-8", errors="replace") as diagnostics:
            for line in diagnostics:
                line = line.strip()
                if not line or ("aq=" in line and "vq=" in line):
                    continue
                print(line, flush=True)
                if not opened and "Stream #" in line and "Video:" in line:
                    opened = True
                    status("live", f"{PREVIEWS[preview]} · 실시간 재생 중")
        player.wait()
        return opened

    def stream_camera():
        nonlocal ssh
        ssh = subprocess.Popen(
            [*target.ssh_args(), "-T", target.host, camera_command(preview, request.get("project_dir", DEFAULT_PROJECT_DIR))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        watcher = Thread(target=watch_stop, daemon=True)
        watcher.start()
        with ssh.stdout as stream:
            first_chunk = stream.read1(65536)
            opened = bool(first_chunk) and play(stream, first_chunk)
            if first_chunk:
                end_ssh()
        if stop_requested():
            return "closed", "카메라를 닫았습니다."
        if opened:
            return "closed", "카메라 재생이 종료됐습니다."
        if first_chunk:
            return "error", "영상을 디코딩하지 못했습니다. 터미널의 메시지를 확인하세요."
        messages = {
            2: "Pi에 연결된 USB 카메라를 찾았습니다. Pi에 FFmpeg가 필요합니다.",
            3: "Pi에서 카메라가 감지되지 않았습니다. 보드 쪽 카메라 연결을 확인하세요.",
            4: "Pi 카메라를 다른 프로그램이 사용 중입니다. 열려 있는 카메라 미리보기나 비전 프로그램을 확인하세요.",
            5: "SSH는 연결됐지만 Pi가 카메라 영상을 시작하지 못했습니다. 터미널의 카메라 메시지를 확인하세요.",
            6: "Pi가 카메라를 찾았지만 프레임을 받지 못했습니다. Pi 전원을 끈 뒤 카메라 리본 연결을 확인하세요.",
            7: "Pi에서 live_preview.py를 찾지 못했습니다. card_vision 폴더 경로와 Pi에 복사한 버전을 확인하세요.",
            8: "Pi의 모터 서버를 시작하지 못했습니다. 아두이노 USB 연결과 python3-serial 설치를 확인하세요.",
            255: "SSH 연결에 실패했습니다. 터미널에서 주소·로그인·호스트 키 메시지를 확인하세요.",
        }
        return "error", messages.get(ssh.wait(), "Pi에서 영상을 시작하지 못했습니다. 터미널을 확인하세요.")

    print(f"Raspberry Pi 카메라 · {target.user}@{target.host}", flush=True)
    print("SSH에서 요청하면 이 창에 라즈베리파이 비밀번호를 입력하세요.\n", flush=True)
    status("connecting", "SSH 접속 중 · 로그인 요청이 나오면 터미널에 비밀번호를 입력하세요.")
    try:
        result = stream_camera()
    except (OSError, ValueError) as error:
        print(error, flush=True)
        result = "error", str(error)
    finally:
        finished.set()
        stop_process(player)
        end_ssh()
        for process in (player, ssh):
            if process is not None:
                process.wait()
    status(*result)
    return result
