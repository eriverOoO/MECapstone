#!/bin/sh
# Keep the SSH input available to detect a disconnected viewer.
exec 8<&0

preview=${1:-raw}
project=${2:-MECapstone/card_vision}
case "$preview" in
    vision|camera|auto)
        case "$project" in
            /*) ;;
            '~/'*) project="$HOME/${project#\~/}" ;;
            *) project="$HOME/$project" ;;
        esac
        if [ ! -f "$project/live_preview.py" ]; then
            printf 'Vision preview is missing: %s\n' "$project/live_preview.py" >&2
            exit 7
        fi
        if [ "$preview" = auto ]; then
            # The motor server owns the Arduino; start it if needed. Auto mode stays OFF
            # until the motor panel (or motorctl.py auto on) turns it on.
            python3 "$project/motorctl.py" --ensure-server status >/dev/null || exit 8
        fi
        ;;
    raw) ;;
    *) exit 5 ;;
esac

capture_pid=
peer_pid=
health_pid=
capture_log=
cleanup() {
    for pid in "$peer_pid" "$health_pid" "$capture_pid"; do
        [ -z "$pid" ] || kill "$pid" 2>/dev/null || true
    done
    if [ -n "$capture_pid" ]; then
        wait "$capture_pid" 2>/dev/null || true
    fi
    if [ -n "$capture_log" ]; then
        rm -f "$capture_log"
    fi
}
trap cleanup 0
trap 'exit 5' HUP INT TERM

if command -v flock >/dev/null; then
    lock_dir=${XDG_RUNTIME_DIR:-"$HOME/.cache"}
    mkdir -p "$lock_dir" || exit 5
    exec 9>"$lock_dir/mecapstone-camera.lock"
    if ! flock -n 9; then
        printf '%s\n' 'A MECapstone camera session is already running.' >&2
        exit 4
    fi
fi

watch_peer() {
    # OpenSSH delivers EOF when the viewer closes its SSH input pipe.
    while IFS= read -r unused; do :; done
    kill "$capture_pid" 2>/dev/null || true
}

watch_sensor() {
    while kill -0 "$capture_pid" 2>/dev/null; do
        count=$(grep -c 'Camera frontend has timed out' "$capture_log")
        if [ "$count" -ge 3 ]; then
            kill "$capture_pid" 2>/dev/null || true
            return
        fi
        sleep 1
    done
}

run_capture() {
    capture_log=$(mktemp) || return 5
    "$@" </dev/null 2>"$capture_log" &
    capture_pid=$!
    watch_peer <&8 9>&- >/dev/null 2>&1 &
    peer_pid=$!
    watch_sensor 8<&- 9>&- >/dev/null 2>&1 &
    health_pid=$!
    wait "$capture_pid"
    result=$?
    capture_pid=
    cat "$capture_log" >&2
    if [ "$(grep -c 'Camera frontend has timed out' "$capture_log")" -ge 3 ]; then
        return 6
    fi
    [ "$result" -ne 0 ] || return 0
    if grep -Eqi 'device or resource busy|pipeline handler in use' "$capture_log"; then
        return 4
    fi
    if grep -q 'Camera frontend has timed out' "$capture_log"; then
        return 6
    fi
    return 5
}

run_preview() {
    if [ "$preview" = camera ]; then
        set -- "$@" --without-vision
    elif [ "$preview" = auto ]; then
        set -- "$@" --motors
    fi
    run_capture python3 "$project/live_preview.py" "$@"
}

for prefix in rpicam libcamera; do
    command -v "$prefix-vid" >/dev/null || continue
    cameras=$("$prefix-hello" --list-cameras 2>&1)
    if ! printf '%s\n' "$cameras" | grep -Eq '^[[:space:]]*[0-9]+[[:space:]]*:'; then
        continue
    fi
    if [ "$preview" != raw ]; then
        run_preview --picamera
        exit "$?"
    fi
    if printf '%s\n' "$cameras" | grep -Eq '^[[:space:]]*0[[:space:]]*:[[:space:]]*imx708'; then
        set -- --width 960 --height 540 --mode 2304:1296:10:P
    else
        set -- --width 1280 --height 720
    fi
    run_capture "$prefix-vid" -t 0 -n "$@" --framerate 25 --bitrate 2000000 --intra 15 \
        --codec libav --libav-format mpegts -o -
    exit "$?"
done

for node in /sys/class/video4linux/video*; do
    case "$(readlink -f "$node/device")" in
        */usb[0-9]*/*) ;;
        *) continue ;;
    esac
    [ "$(cat "$node/index" 2>/dev/null)" = 0 ] || continue
    if [ "$preview" != raw ]; then
        run_preview --camera "${node##*video}"
        exit "$?"
    fi
    if ! command -v ffmpeg >/dev/null; then
        printf '%s\n' 'USB camera found. Install FFmpeg on the Raspberry Pi.' >&2
        exit 2
    fi
    run_capture ffmpeg -nostdin -hide_banner -loglevel warning \
        -f v4l2 -i "/dev/${node##*/}" -an -c:v libx264 -preset ultrafast \
        -tune zerolatency -pix_fmt yuv420p -b:v 2M -g 15 -flush_packets 1 -muxdelay 0 -f mpegts -
    exit "$?"
done

printf '%s\n' 'No CSI or USB camera detected on the Raspberry Pi.' >&2
exit 3
