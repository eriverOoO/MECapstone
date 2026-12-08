# MECapstone Raspberry Pi 연결

## 리그 콘솔 (권장): `Launch Rig Console.cmd`

라즈베리파이·아두이노 연결 확인, 카메라 영상과 비전 판별, 모터 제어를 **한 창**에서 합니다. 이 PC의 Python/Tkinter, Windows OpenSSH, FFmpeg(`ffmpeg.exe`)를 사용하며 별도 Python 패키지는 필요 없습니다.

1. **Raspberry Pi**를 고르고 주소·계정·포트·Pi 폴더(기본 `MECapstone/card_vision`, 홈 기준)를 입력합니다. **시뮬레이션**은 이 PC에서 합성 카메라와 가짜 아두이노로 전체 화면을 시험합니다.
2. 처음이거나 코드가 바뀌었으면 **Pi로 코드 복사**를 누릅니다(실행에 필요한 파일만, Pi의 모터 보정값은 유지).
3. **SSH 키 등록**을 한 번 해 두면 비밀번호를 묻지 않습니다. 새 창에서 비밀번호를 한 번 입력하면 이 PC의 키(`~/.ssh/id_ed25519`, 없으면 만듦)가 Pi에 등록됩니다. 키가 없거나 거절되면 연결할 때 새 창에서 비밀번호를 묻습니다.
4. **연결**을 누르면 오른쪽 상태 칸이 채워집니다.
   - **라즈베리파이**: 호스트 이름, CPU 온도, 부하, 전원·발열 경고(`vcgencmd get_throttled`)
   - **아두이노**: 시리얼 포트(펌웨어 `READY8` 확인), 킬 상태. 연결이 안 되면 이유를 표시합니다.
   - **카메라**: 종류(CSI/USB), fps, 영상 경로(직접 TCP 또는 SSH 경유)
   - **비전**: 처리 fps와 프레임당 시간
5. 영상 위에 비전 결과(카드 윤곽, 긴 축, 칩, 기준 십자선, 판별)가 겹쳐 표시됩니다. **판별 표시**는 겹친 표시만, **비전 처리 (Pi)**는 Pi의 비전 계산 자체를 끄고 켭니다. 검출이 잠깐 끊긴 동안은 직전 윤곽이 점선과 `(유지)`로 표시됩니다.
6. 아래쪽은 모터 패널과 같습니다: 비상정지·킬 해제, 모터별 버튼, 자동 모드, 속도 보정, 로그. [모터 제어 안내](../arduino/README.md)

창을 닫거나 **끊기**를 누르면 Pi는 진행 중인 동작을 멈추고 종료합니다. 화면이 작으면 영상 크기를 자동으로 줄입니다.

### 지연을 줄이는 구조

- Pi의 `card_vision/rig_link.py`가 SSH 세션 하나로 카메라, 비전, 모터 서버를 함께 다룹니다.
- 카메라 프레임은 **캡처 직후 비전보다 먼저 인코딩**해서 보냅니다. 비전 결과는 작은 데이터로 따로 보내 PC에서 겹쳐 그리므로, 비전 처리 시간이 영상을 늦추지 않습니다.
- 인코더(H.264, B-프레임 없음, 1프레임 버퍼)와 PC 디코더(버퍼링 끔)는 모두 최신 프레임만 다루고, 밀린 프레임은 버립니다.
- 영상은 SSH를 거치지 않고 Pi에서 PC로 **직접 TCP 연결**(지연 없는 전송 옵션)로 받습니다. Pi는 SSH로 접속한 이 PC의 주소에서, 일회용 토큰을 가진 연결만 받습니다. 직접 연결이 안 되는 네트워크에서는 자동으로 SSH 경유로 바꿉니다.
- 상태 칸 아래에 PC 표시 fps, 네트워크 왕복 시간, 캡처부터 비전 결과까지의 시간이 표시됩니다. 촬영부터 PC 표시까지의 전체 지연은 아래 **지연 비교**의 스톱워치 방법으로 재야 합니다.

Pi에 필요한 패키지:

```bash
sudo apt install -y python3-picamera2 python3-opencv python3-numpy python3-yaml python3-serial ffmpeg
```

## Pi Connect: `Launch Pi Connect.cmd`

연결 방식(Wi-Fi·USB·랜선)별 주소를 기억하고, SSH 터미널과 카메라 미리보기(ffplay 창)를 여는 기존 도구입니다. 리그 콘솔은 여기서 마지막으로 저장한 주소·계정을 함께 씁니다.

1. **Wi-Fi**, **USB 케이블**, **랜선** 중 연결 방식을 선택합니다. 선택지마다 주소와 계정 설정을 기억합니다.
2. **SSH 터미널 열기**를 누르면 명령줄에 접속할 수 있습니다. **미리보기**에서 **영상 + 카드 판별**을 선택한 뒤 **카메라 보기**를 누르면 실시간 영상 창이 열립니다. Pi가 영상에 가로·세로 기준 십자선, 청록색 카드 장축, 카드·칩 윤곽과 판별 결과를 표시합니다. `To H`와 `To V`는 판별된 카드 축에서 가까운 기준선까지의 보정 각도입니다. 집기 막대 각도를 설정하면 노란 기준선과 `To gripper`도 표시됩니다. [집기 막대 각도 설정](../card_vision/RIG_ALIGNMENT.md#시연-순서)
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

SSH로 Pi에 접속해 저장소를 내려받은 뒤, Pi Connect에서 `card_vision` 폴더 경로를 지정하세요. 기본값 `MECapstone/card_vision`은 SSH 계정의 홈 기준입니다. 아래 명령은 새 설치에 사용합니다. Windows에서는 영상과 판정 결과를 표시하고 Raspberry Pi에서 촬영, 판별, 오버레이를 처리합니다.

```bash
cd ~
git clone https://github.com/eriverOoO/MECapstone.git
sudo apt install -y python3-picamera2 python3-opencv python3-numpy python3-yaml python3-serial ffmpeg
```

**영상 + 판별 + 모터 자동 모드**는 Pi의 모터 서버를 함께 시작하고, 비전 판정으로 모터를 움직일 수 있게 합니다. 자동 모드는 리그 콘솔이나 `Launch Motor Panel.cmd` 패널에서 켜고 끕니다. [모터 제어 안내](../arduino/README.md)

**영상만 · 비교 측정**은 같은 Pi 캡처·인코딩 경로에서 판별만 건너뜁니다. **기본 카메라 스트림**은 Pi에 프로젝트를 복사하기 전에도 쓸 수 있는 기존 방식입니다. 리본 케이블 카메라에는 `rpicam-vid` 또는 `libcamera-vid`, USB 웹캠에는 Pi의 FFmpeg를 사용합니다. 영상은 SSH로 전송되며, 영상 창을 닫거나 앱에서 **카메라 닫기**를 눌러 종료할 수 있습니다.

## 지연 비교

1. 카메라에 PC의 밀리초 스톱워치를 비추고, 현재 시간과 영상에 표시된 시간의 차이를 여러 번 봅니다. 같은 PC 화면에 두 값이 있으므로 Pi와 PC의 시계를 동기화할 필요가 없습니다. 이 차이는 촬영부터 PC 표시까지의 전체 지연입니다.
2. 리그 콘솔에서는 **비전 처리 (Pi)**를 끄고 켜서, Pi Connect에서는 **영상 + 카드 판별**과 **영상만 · 비교 측정**을 비교합니다. 두 모드의 전송 경로는 같으며, 차이가 커지면 Pi의 비전 처리 부하가 영향을 준 것입니다. 화면의 `Vision`은 해당 프레임의 Pi 처리 시간이고, `Read wait`는 다음 프레임을 기다린 시간으로 센서의 전체 지연과는 다릅니다.
3. **영상만 · 비교 측정**을 유지하고 Wi-Fi와 유선 또는 USB Gadget 연결의 전체 지연을 비교합니다. 유선에서만 지연이나 끊김이 크게 줄면 Wi-Fi 전송이 영향을 준 것입니다. 연결을 바꿔도 비슷하면 Pi의 인코딩과 PC의 디코딩·재생 버퍼도 확인해야 합니다.

카메라 미리보기를 닫은 상태에서, Pi의 `card_vision` 폴더에서 아래 두 명령으로 전송을 제외한 캡처·판별 처리율을 비교할 수 있습니다. USB 카메라는 `--picamera` 대신 `--camera 0`을 사용합니다.

```bash
python3 live_preview.py --picamera --benchmark --without-vision
python3 live_preview.py --picamera --benchmark
```

- [Raspberry Pi 카메라 도구 공식 안내](https://www.raspberrypi.com/documentation/accessories/camera-software.html)
