"""Send one command to motor_server.py, or bridge stdin/stdout to it (--shell).

    python3 motorctl.py status
    python3 motorctl.py turn table 180 +      # degrees, + or - direction; waits for DONE
    python3 motorctl.py vturn table 180 +     # stopped by the camera (live_preview.py --motors running)
    python3 motorctl.py run flip 5000 -       # milliseconds (for calibration)
    python3 motorctl.py stop                  # stop every motor and turn auto mode off
    python3 motorctl.py auto on|off
    python3 motorctl.py calibrate flip + 9500  # save ms per 360 deg (forward)
    python3 motorctl.py shutdown              # stop motor_server.py (restarts with --ensure-server)

--ensure-server starts motor_server.py in the background when none is running
(with --fake or --serial PORT passed through). --shell prints one JSON line per
reply or event; the PC motor panel uses it over SSH.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

from cardvision.motors import (DEFAULT_CONFIG, CommandError, MotorClient, load_motor_config,
                               parse_text_command, split_address)

HERE = Path(__file__).resolve().parent


def server_address(args) -> str:
    return args.server or load_motor_config(args.config)["listen"]


def check_server_kind(link: str, fake: bool, address: str) -> None:
    """Refuse to drive a real board while the operator believes this is a simulation (or vice versa)."""
    simulated = link == "simulation"
    if fake and not simulated:
        raise OSError(f"a motor server driving real hardware ({link}) is already running on {address}; "
                      "stop it before starting a simulation")
    if not fake and simulated:
        raise OSError(f"a simulated motor server is already running on {address}; "
                      "stop it before connecting the real Arduino")


def ensure_server(args, address: str) -> None:
    try:
        client = MotorClient(address, timeout=1.0)
    except OSError:
        client = None
    if client is not None:
        try:
            status = client.request({"cmd": "status"})
        finally:
            client.close()
        check_server_kind(str(status.get("link", "")), bool(getattr(args, "fake", False)), address)
        return
    log_path = Path(tempfile.gettempdir()) / "mecapstone-motor-server.log"
    command = [sys.executable, str(HERE / "motor_server.py"), "--config", str(args.config), "--listen", address]
    command += ["--fake"] if args.fake else ["--serial", args.serial]
    options = {"start_new_session": True} if os.name == "posix" else {
        "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    with open(log_path, "w", encoding="utf-8") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                   cwd=HERE, **options)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise OSError(f"motor_server exited: {log_path.read_text(encoding='utf-8', errors='replace').strip()}")
        try:
            MotorClient(address, timeout=1.0).close()
            return
        except OSError:
            time.sleep(0.2)
    raise OSError(f"motor_server did not start; see {log_path}")


def shell(address: str) -> int:
    sock = socket.create_connection(split_address(address))
    out_lock = threading.Lock()

    def emit(message: dict) -> None:
        with out_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

    def forward_stdin() -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line) if line.startswith("{") else parse_text_command(line)
            except (CommandError, ValueError) as error:
                emit({"reply": True, "ok": False, "error": str(error)})
                continue
            try:
                sock.sendall((json.dumps(message) + "\n").encode("utf-8"))
            except OSError:
                break
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    emit({"event": "connected", "server": address})
    threading.Thread(target=forward_stdin, daemon=True).start()
    buffer = ""
    with sock:
        while True:
            try:
                data = sock.recv(65536)
            except OSError:
                break
            if not data:
                break
            buffer += data.decode("utf-8", errors="replace")
            *lines, buffer = buffer.split("\n")
            with out_lock:
                for line in lines:
                    if line.strip():
                        sys.stdout.write(line + "\n")
                sys.stdout.flush()
    emit({"event": "disconnected"})
    return 0


def one_shot(address: str, words: list[str], wait: bool) -> int:
    message = parse_text_command(" ".join(words))
    client = MotorClient(address)
    try:
        reply = client.request(message)
        print(json.dumps(reply), flush=True)
        if not reply.get("ok") or "turn" not in reply or not wait:
            return 0 if reply.get("ok") else 1
        turn = reply["turn"]
        deadline = time.monotonic() + turn["limit_ms"] / 1000 + 5
        try:
            while time.monotonic() < deadline:
                for event in client.events(0.2):
                    kind = event.get("event")
                    if event.get("id") != turn["id"] or kind not in ("done", "failed", "measured"):
                        continue
                    print(json.dumps(event), flush=True)
                    if kind == "done" and turn.get("stop") == "vision":
                        deadline = time.monotonic() + 3  # the camera result follows after settling
                        continue
                    return 1 if kind == "failed" else 0
        except KeyboardInterrupt:
            client.request({"cmd": "stop", "id": turn["id"]})
            print("stopped", flush=True)
            return 1
        if turn.get("stop") == "vision":
            print("no camera measurement (is the camera preview still running?)", file=sys.stderr)
            return 0
        print("no DONE before the deadline", file=sys.stderr)
        return 1
    finally:
        client.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("words", nargs="*", help="command, e.g. turn table 180 +")
    parser.add_argument("--shell", action="store_true")
    parser.add_argument("--server", help="HOST:PORT (default from motors.json)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--ensure-server", action="store_true")
    parser.add_argument("--fake", action="store_true", help="with --ensure-server: simulated Arduino")
    parser.add_argument("--serial", default="auto", help="with --ensure-server: serial port")
    parser.add_argument("--no-wait", action="store_true", help="do not wait for DONE after a turn")
    args = parser.parse_args(argv)
    if not args.shell and not args.words:
        parser.error("give a command or --shell")
    try:
        address = server_address(args)
        if args.ensure_server:
            ensure_server(args, address)
        if args.shell:
            return shell(address)
        return one_shot(address, args.words, not args.no_wait)
    except CommandError as error:
        print(f"motorctl: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError, TimeoutError) as error:
        print(f"motorctl: {error} (is motor_server.py running?)", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
