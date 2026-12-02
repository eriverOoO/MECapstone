# MECapstone Raspberry Pi 연결

Windows에서 `Launch Pi Connect.cmd`를 더블클릭합니다. 이 PC에 있는 Python/Tkinter, Windows OpenSSH, FFmpeg의 `ffplay.exe`를 사용합니다. 별도 Python 패키지는 필요 없습니다.

1. **Wi-Fi**, **USB 케이블**, **랜선** 중 연결 방식을 선택합니다. 선택지마다 주소와 계정 설정을 기억합니다.
2. **SSH 터미널 열기**를 누르면 명령줄에 접속할 수 있습니다. **미리보기**에서 **영상 + 카드 판별**을 선택한 뒤 **카메라 보기**를 누르면 실시간 영상 창이 열립니다. 영상 위에 카드·칩 윤곽, 해당 프레임 판정, 연속 프레임으로 확정한 결과가 표시됩니다.
3. 비밀번호 요청이 나오면 열린 터미널에 입력합니다. SSH 키 인증이 설정돼 있으면 OpenSSH가 그 설정을 사용합니다. 처음 연결하는 주소의 호스트 키 확인도 터미널에 표시됩니다.

## 연결 방식

| 방식 | 주소 설정 |
|---|---|
| Wi-Fi | Pi의 IP 또는 `.local` 호스트 이름을 입력합니다. 초기값 `raspberrypi.local`은 Pi의 호스트 이름이 `raspberrypi`일 때 사용합니다. |
| USB 케이블 | 데이터 전송 케이블과 Pi의 USB Gadget 설정이 필요합니다. Pi 4/5는 보드의 USB-C 포트를 사용합니다. Windows에서 Raspberry Pi USB 네트워크 어댑터가 보이면 초기 주소 `10.12.194.1`을 시도합니다. 인터넷 연결 공유(ICS) 또는 별도 IP 설정을 쓰는 경우 Pi의 USB 쪽 IP나 호스트 이름을 입력합니다. |
| 랜선 | Pi의 유선 IP를 입력합니다. 공유기 없이 PC와 직접 연결할 때는 두 장치에 같은 서브넷의 IP가 할당돼 있어야 합니다. |

**이 PC의 연결 IP (선택)** 칸은 보통 비워 둡니다. 여러 연결이 동시에 켜져 있고 특정 회선을 지정하려면 `ipconfig`에서 해당 Windows 어댑터의 IPv4 주소를 찾아 입력합니다. 앱은 Windows 또는 Pi의 네트워크 설정을 변경하지 않습니다.

- [Raspberry Pi USB Gadget 공식 안내 및 Windows 드라이버](https://www.raspberrypi.com/news/usb-gadget-mode-in-raspberry-pi-os-ssh-over-usb/)
- [유선 연결 및 SSH 공식 안내](https://www.raspberrypi.com/documentation/computers/getting-started.html)

## 카메라

Pi에 최신 `card_vision` 폴더를 복사하고, Pi Connect에 해당 폴더의 경로를 입력하세요. 기본값 `MECapstone/card_vision`은 SSH 계정의 홈 기준입니다. Raspberry Pi OS에서 패키지가 필요한 경우 설치합니다.

```bash
sudo apt install -y python3-picamera2 python3-opencv python3-numpy python3-yaml ffmpeg
```

**영상만 · 비교 측정**은 같은 Pi 캡처·인코딩 경로에서 판별만 건너뜁니다. **기본 카메라 스트림**은 Pi에 프로젝트를 복사하기 전에도 쓸 수 있는 기존 방식입니다. 리본 케이블 카메라에는 `rpicam-vid` 또는 `libcamera-vid`, USB 웹캠에는 Pi의 FFmpeg를 사용합니다. 영상은 SSH로 전송되며, 영상 창을 닫거나 앱에서 **카메라 닫기**를 눌러 종료할 수 있습니다.

## 지연 비교

1. 카메라에 PC의 밀리초 스톱워치를 비추고, 현재 시간과 영상에 표시된 시간의 차이를 여러 번 봅니다. 같은 PC 화면에 두 값이 있으므로 Pi와 PC의 시계를 동기화할 필요가 없습니다. 이 차이는 촬영부터 PC 표시까지의 전체 지연입니다.
2. **영상 + 카드 판별**과 **영상만 · 비교 측정**을 비교합니다. 두 모드의 전송 경로는 같으며, 차이가 커지면 Pi의 비전 처리 부하가 영향을 준 것입니다. 화면의 `Vision`은 해당 프레임의 Pi 처리 시간이고, `Read wait`는 다음 프레임을 기다린 시간으로 센서의 전체 지연과는 다릅니다.
3. **영상만 · 비교 측정**을 유지하고 Wi-Fi와 유선 또는 USB Gadget 연결의 전체 지연을 비교합니다. 유선에서만 지연이나 끊김이 크게 줄면 Wi-Fi 전송이 영향을 준 것입니다. 연결을 바꿔도 비슷하면 Pi의 인코딩과 PC의 디코딩·재생 버퍼도 확인해야 합니다.

카메라 미리보기를 닫은 상태에서, Pi의 `card_vision` 폴더에서 아래 두 명령으로 전송을 제외한 캡처·판별 처리율을 비교할 수 있습니다. USB 카메라는 `--picamera` 대신 `--camera 0`을 사용합니다.

```bash
python3 live_preview.py --picamera --benchmark --without-vision
python3 live_preview.py --picamera --benchmark
```

- [Raspberry Pi 카메라 도구 공식 안내](https://www.raspberrypi.com/documentation/accessories/camera-software.html)
