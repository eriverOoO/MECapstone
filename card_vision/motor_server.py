"""Own the Arduino serial port and serve motor commands on a local TCP socket.

    python3 motor_server.py                    # Pi: first /dev/ttyACM* or /dev/ttyUSB*
    python3 motor_server.py --serial COM5      # any PC with the Arduino attached
    python3 motor_server.py --fake             # no hardware: simulated CardMotors and a simulated
                                               # camera that can stop table turns (vturn)

Clients: motorctl.py, the PC motor panel, and live_preview.py --motors (auto mode).
"""
import argparse
import json
from pathlib import Path
import random
import signal
import sys
import threading
import time

from cardvision.motors import (DEFAULT_CONFIG, CommandServer, FakeArduino, MotorBus, SerialLink,
                               find_serial_port, listen_address, load_motor_config, split_address)


def simulated_camera(device: FakeArduino, address: str, table: str, index: int, stop: threading.Event,
                     fps: float = 15.0) -> None:
    """Stands in for live_preview.py --motors: sees the simulated table angle like a camera would
    (modulo 180, 0.5 deg noise, a frame late) and stops camera-stopped turns."""
    from cardvision.auto import DEFAULTS, ManualVisionTurns, ServerMotors

    motors = ServerMotors(address, retry_seconds=0.5, vision_motors=[table], vision_name="simulated camera",
                          expect_fake=True)
    manual = ManualVisionTurns(dict(DEFAULTS), motors)
    seen, rng = 20.0, random.Random(1)
    while not stop.wait(1 / fps):
        now = time.monotonic()
        for event in motors.events(now):
            manual.handle_event(event, now)
        manual.observe(True, seen, now)
        seen = (20.0 + device.angle_now(index) + rng.gauss(0, 0.5)) % 180.0  # shown next frame
    motors.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    link = parser.add_mutually_exclusive_group()
    link.add_argument("--serial", metavar="PORT", default="auto", help="serial port, or 'auto' (Linux)")
    link.add_argument("--fake", action="store_true", help="simulate the Arduino")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--listen", help="HOST:PORT (default from motors.json)")
    parser.add_argument("--quiet", action="store_true", help="do not print events")
    parser.add_argument("--no-fake-camera", action="store_true", help="with --fake: no simulated camera")
    args = parser.parse_args(argv)

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        cfg = load_motor_config(args.config)
        count = max(motor["index"] for motor in cfg["motors"].values()) + 1
        if args.fake:
            device = FakeArduino(count)
        else:
            port = find_serial_port() if args.serial == "auto" else args.serial
            # "auto": after a USB replug the board may come back on another ttyACM name
            device = SerialLink(port, cfg.get("baud", 115200),
                                find=find_serial_port if args.serial == "auto" else None)
        host, port_number = split_address(args.listen or listen_address(cfg, args.fake))
        log = None if args.quiet else (lambda event: print(json.dumps(event), flush=True))
        # Simulation keeps calibration in memory so the repository's motors.json is not changed.
        server = CommandServer(MotorBus(device, cfg), host, port_number, log,
                               config_path=None if args.fake else args.config)
    except (OSError, ValueError, ImportError) as error:
        print(f"motor_server: {error}", file=sys.stderr, flush=True)
        return 1
    print(f"motor_server: {device.describe()} on {host}:{server.port}", flush=True)
    camera_stop = threading.Event()
    if args.fake and not args.no_fake_camera and "table" in cfg["motors"]:
        threading.Thread(target=simulated_camera, daemon=True,
                         args=(device, f"127.0.0.1:{server.port}", "table", cfg["motors"]["table"]["index"],
                               camera_stop)).start()
    status = 0
    try:
        while not server.shutdown_requested:
            server.poll(0.005)
    except KeyboardInterrupt:
        pass
    except OSError as error:  # serial fault (an unplugged cable is handled by SerialLink itself)
        print(f"motor_server: stopped by an error: {error}", file=sys.stderr, flush=True)
        status = 1
    finally:
        camera_stop.set()
        server.close()
        try:
            device.close()  # real link sends STOP before closing
        except OSError:
            pass
    return status


if __name__ == "__main__":
    sys.exit(main())
