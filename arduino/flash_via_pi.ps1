# Compile arduino/CardMotors on this PC and flash it to the Mega plugged into the Pi (run "Flash Arduino.cmd").
# - arduino-cli is downloaded once from downloads.arduino.cc into .tools\ (not tracked by git)
# - the Pi needs avrdude (sudo apt install avrdude); the rig link and motor server on the Pi are
#   stopped first because they hold the serial port: reconnect the rig console afterwards
# Pi address and user: the Raspberry Pi profile saved by the rig console / Pi Connect, or -PiHost/-User.
param([string]$PiHost = '', [string]$User = '', [string]$Port = '')
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$tools = Join-Path $root '.tools'
$cli = Join-Path $tools 'arduino-cli\arduino-cli.exe'
$build = Join-Path $tools 'build'

$saved = Join-Path $env:LOCALAPPDATA 'MECapstone\PiConnect\connections.json'
if (Test-Path -LiteralPath $saved) {
    $profiles = (Get-Content -Raw -Encoding UTF8 $saved | ConvertFrom-Json).profiles
    if (-not $PiHost) { $PiHost = $profiles.wifi.host }
    if (-not $User) { $User = $profiles.wifi.user }
    if (-not $Port) { $Port = $profiles.wifi.port }
}
if (-not $PiHost) { $PiHost = 'Raspberry5.local' }
if (-not $Port) { $Port = '22' }
if (-not $User) { $User = Read-Host 'Pi user name' }

if (-not (Test-Path -LiteralPath $cli)) {
    Write-Host 'Downloading arduino-cli (official build) into .tools ...'
    New-Item -ItemType Directory -Force (Split-Path $cli) | Out-Null
    $zip = Join-Path $tools 'arduino-cli.zip'
    $ProgressPreference = 'SilentlyContinue'
    Invoke-WebRequest -Uri 'https://downloads.arduino.cc/arduino-cli/arduino-cli_latest_Windows_64bit.zip' -OutFile $zip
    Expand-Archive -Force $zip (Split-Path $cli)
    Remove-Item $zip
}
& $cli core update-index | Out-Null
& $cli core install arduino:avr
& $cli lib install Servo
& $cli compile --fqbn arduino:avr:mega --output-dir $build (Join-Path $root 'arduino\CardMotors')
if ($LASTEXITCODE -ne 0) { throw 'compile failed' }
$hex = Join-Path $build 'CardMotors.ino.hex'

$target = "$User@$PiHost"
& scp -P $Port $hex "${target}:/tmp/CardMotors.hex"
if ($LASTEXITCODE -ne 0) { throw "could not copy to $target" }

# Runs on the Pi. The [x]yz patterns keep pkill from matching this ssh session's own command line.
$remote = @'
set -u
command -v avrdude >/dev/null || { echo "avrdude missing on the Pi: sudo apt install avrdude"; exit 1; }
port=$(ls /dev/ttyUSB* /dev/ttyACM* 2>/dev/null | head -1)
[ -n "$port" ] || { echo "no Arduino serial port on the Pi: is the Mega plugged in?"; exit 1; }
pkill -f '[r]ig_link\.py' || true
pkill -f '[m]otor_server\.py' || true
sleep 1.5
avrdude -q -p atmega2560 -c wiring -P "$port" -b 115200 -D -U flash:w:/tmp/CardMotors.hex:i || exit 1
python3 - "$port" <<'PY'
import serial, sys, time
s = serial.Serial(sys.argv[1], 115200, timeout=0.3)
time.sleep(2.5)
s.read(s.in_waiting or 1)
for command in ("PING", "SW"):
    s.write((command + "\n").encode()); time.sleep(0.4)
    print(command, "->", s.read(s.in_waiting or 1).decode(errors="replace").strip())
PY
'@
$remote -replace "`r", '' | & ssh -p $Port $target 'bash -s'
if ($LASTEXITCODE -ne 0) { throw 'flashing on the Pi failed' }
Write-Host 'Flashed. Reconnect the rig console (its Pi link was stopped for the upload).'
