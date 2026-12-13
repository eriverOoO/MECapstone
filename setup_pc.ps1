# One-time setup of a Windows PC after `git clone` (run "Setup PC.cmd").
# - card_vision\.venv with the project's Python packages (the launchers and consoles use it)
# - checks for ffmpeg/ffplay (rig video) and the Windows OpenSSH client (Pi connection)
# Nothing outside this folder changes unless you agree to install FFmpeg with winget.
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$cardVision = Join-Path $root 'card_vision'
$venvPython = Join-Path $cardVision '.venv\Scripts\python.exe'

function Write-Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }

Write-Step 'Python 3.10+ (with Tkinter)'
if (-not (Test-Path -LiteralPath $venvPython)) {
    $base = $null
    $candidates = @(@{ Exe = 'py'; Args = @('-3') }, @{ Exe = 'python'; Args = @() })
    foreach ($candidate in $candidates) {
        try {
            $args0 = $candidate.Args
            $version = & $candidate.Exe @args0 -c 'import sys, tkinter; print(sys.version_info >= (3, 10))' 2>$null
            if ($LASTEXITCODE -eq 0 -and $version -eq 'True') { $base = $candidate; break }
        } catch { }
    }
    if ($null -eq $base) {
        Write-Host 'Python 3.10 or newer with Tkinter was not found.'
        Write-Host 'Install it from https://www.python.org/downloads/ (tick "tcl/tk" and "py launcher"), then run this again.'
        exit 1
    }
    $baseArgs = $base.Args
    & $base.Exe @baseArgs -m venv (Join-Path $cardVision '.venv')
}
& $venvPython -m pip install --upgrade pip | Out-Null
& $venvPython -m pip install -r (Join-Path $cardVision 'requirements.txt')
& $venvPython -c 'import cv2, numpy, yaml, serial, tkinter; print("packages OK")'

Write-Step 'FFmpeg (ffmpeg.exe and ffplay.exe for the rig video)'
$ffmpeg = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
$ffplay = Get-Command ffplay.exe -ErrorAction SilentlyContinue
if ($ffmpeg -and $ffplay) {
    Write-Host "found: $($ffmpeg.Source)"
} elseif (Test-Path 'C:\msys64\ucrt64\bin\ffmpeg.exe') {
    Write-Host 'found in C:\msys64\ucrt64\bin'
} else {
    $answer = Read-Host 'FFmpeg is missing. Install it now with winget (Gyan.FFmpeg)? [y/N]'
    if ($answer -match '^[yY]') {
        winget install --id Gyan.FFmpeg -e --accept-source-agreements
        Write-Host 'Open a new window afterwards so the PATH change applies.'
    } else {
        Write-Host 'Skipped: install FFmpeg later and make sure ffmpeg.exe and ffplay.exe are on PATH.'
    }
}

Write-Step 'OpenSSH client (ssh.exe)'
if (Get-Command ssh.exe -ErrorAction SilentlyContinue) {
    Write-Host 'found'
} else {
    Write-Host 'Missing: Settings > System > Optional features > add "OpenSSH Client".'
}

Write-Step 'Done'
Write-Host 'Next: join the same hotspot as the Pi, open "Launch Rig Console.cmd", choose Raspberry Pi.'
Write-Host 'Host Raspberry5.local is preset; enter the Pi user name once (it is remembered on this PC).'
Write-Host 'The first connection asks for the Pi password once and registers this PC''s SSH key.'
