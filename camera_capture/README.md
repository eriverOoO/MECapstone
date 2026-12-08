# 카메라 영상 보기 · C 키 캡처

노트북에 연결한 USB 웹캠(UVC 카메라)의 영상을 표시하고, **영상 창을 클릭한 뒤 영문 `c`**를 누르면 현재 프레임을 PNG로 저장합니다. `q`, `Esc`, 창 닫기로 종료합니다.

## 이 PC에서 바로 실행

MECapstone 폴더의 PowerShell에서 실행합니다. 이 PC에 준비된 Python/OpenCV를 사용합니다.

```powershell
.\camera_capture\run.ps1
# 내장 카메라 대신 연결한 외장 카메라 선택
.\camera_capture\run.ps1 --camera 1
# 필요하면 2, 3 등 다른 장치 번호로 시도
.\camera_capture\run.ps1 --camera 2
```

기본 저장 위치는 이 폴더의 `captures/`입니다. 콘솔에 저장한 파일의 전체 경로가 표시됩니다. 파일명에 촬영 시각을 넣고 기존 파일은 덮어쓰지 않습니다. 미리보기와 같은 원본 프레임을 저장하며 글자나 검출 박스를 추가하지 않습니다.

## 다른 노트북에서 설치 · 실행

Python 3.10 이상과 GUI를 지원하는 `opencv-python`이 필요합니다.

```powershell
cd camera_capture
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe capture.py --camera 0
```

macOS/Linux에서는 `python3 -m venv .venv`를 실행한 뒤 `.venv/bin/python`으로 설치·실행합니다.

해상도 및 저장 위치를 지정할 수도 있습니다. 해상도는 요청값이며 실제 크기는 카메라가 지원하는 모드에 따라 달라집니다.

```powershell
.\camera_capture\run.ps1 --camera 1 --width 1280 --height 720 --output "$env:USERPROFILE\Pictures\camera"
```

영상이 열리지 않으면 카메라 번호, USB 연결, Windows의 **설정 → 개인 정보 및 보안 → 카메라 → 데스크톱 앱의 카메라 액세스 허용**을 확인하고 카메라를 사용하는 다른 앱을 종료하세요. 캡처 키는 영상 창이 활성화되어 있고 영문 입력 상태일 때 누릅니다.

## 원본과 변경 범위

- 저장소: https://github.com/eriverOoO/Autonomous_Capstone
- 기준: `main`, 커밋 `1c0a19c5cca5db587174343ef0336ed5167d51c4`
- 참고 파일: `src/camera_perception_pkg/camera_perception_pkg/image_publisher_node.py`
- 원본의 `cv2.VideoCapture` 기반 영상 수신과 640×480 기본 설정을 참고해 독립 실행용으로 재작성했습니다. `c` 키 저장, 장치 선택, 종료 및 오류 처리를 추가했습니다.
- `src/data_collection/data_collection.py`는 시리얼 차량 제어와 Python 3.10 바이트코드 라이브러리에 의존하므로 실행에 사용하지 않습니다. 필요한 설치 패키지는 OpenCV뿐입니다.

실제 연결 카메라의 영상·키 입력 동작은 해당 노트북에서 실행해 확인해야 합니다.
