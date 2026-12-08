# MECapstone — 카드 IC칩 비전 판별과 정렬 기구 제어

떨어진 카드를 카메라로 보고 앞뒷면과 칩 방향을 판별한 뒤, 회전판·뒤집기·정렬 팔 서보로 칩이 정해진 방향을 향하게 맞추는 프로젝트입니다.

```
Windows PC ── 리그 콘솔 (상태 · 카메라+비전 화면 · 모터 버튼)
   │  SSH (명령·상태)  +  직접 TCP (저지연 영상)
Raspberry Pi ── rig_link.py: 카메라 → 비전 → 자동 제어
   │  USB 시리얼 (motor_server.py가 혼자 사용)
Arduino (CardMotors v8) ── 회전판 · 뒤집기 · 정렬 팔 서보, 킬스위치
```

| 폴더 | 내용 | 안내 |
|---|---|---|
| `card_vision/` | 카드·칩 검출, 앞뒷면·방향 판별, 자동 제어, Pi 실행 코드 | [비전](card_vision/README.md) · [실기 정렬](card_vision/RIG_ALIGNMENT.md) |
| `arduino/` | 서보 3개 펌웨어 (프로토콜 v8, 킬스위치, 인터록, 하트비트) | [모터 제어](arduino/README.md) |
| `pi_connect/` | Windows용 리그 콘솔, Pi Connect, 모터 패널 | [Pi 연결](pi_connect/README.md) |
| `camera_capture/` | PC 웹캠 영상 보기와 캡처 | [카메라 캡처](camera_capture/README.md) |

## 빠른 시작

1. **하드웨어 없이**: `Launch Rig Console.cmd` → **시뮬레이션** → **연결**. 합성 카메라와 가짜 아두이노로 화면·버튼·인터록을 시험합니다.
2. **실제 장비**:
   1. 아두이노에 `arduino/CardMotors/CardMotors.ino`를 올리고 킬스위치(D2, NC)와 서보 전원을 배선합니다. [배선](arduino/README.md#1-하드웨어)
   2. 리그 콘솔에서 **Raspberry Pi**를 고르고 **Pi로 코드 복사** → **연결**.
   3. 모터 속도를 보정하고, 카메라가 기울어 있으면 `tools/calibrate_stage.py`로 보정합니다.
3. **동작 흐름 영상**: `card_vision/tools/simulate_auto.py`가 착지 상태 8가지(앞면 4방향, 뒷면 3가지, 킬스위치)의 제어 과정을 영상으로 만듭니다.

## 동작 흐름

1. 카드가 떨어지면 정렬 팔이 한 번 눌러 정렬합니다.
2. **앞면**: 회전판을 돌려 칩이 아래(`FRONT_DOWN`)를 향하게 합니다. 회전은 카메라로 각도를 재며 멈추고, 착지할 때 비스듬히 놓인 각도도 보정합니다.
3. **뒷면**: 정렬 팔로 카드를 잡고 180° 뒤집어 칩 방향을 확인한 뒤, 되뒤집고 팔을 올리고 기억한 방향으로 회전판을 돌립니다.
4. 킬스위치를 누르면 모든 서보가 즉시 멈추고, 풀고 해제할 때까지 명령을 거절합니다.

## 비전만 PC에서 실행

Python 3.10 이상을 사용합니다. Windows PowerShell 예시:

```powershell
cd card_vision
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools/generate_demo.py
.\.venv\Scripts\python.exe main.py --source data/test/demo_correct.avi
```

```powershell
# 단일 이미지
.\.venv\Scripts\python.exe main.py --source data/images/card.jpg
# 폴더 일괄 처리: CSV/JSON 및 검출 박스 이미지 저장
.\.venv\Scripts\python.exe main.py --batch data/images --recursive --save-annotated
# 테스트
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Linux에서는 `python3 -m venv .venv`, `.venv/bin/python`을 사용합니다. `main.py`의 동작 표시는 모의 장치이며 모터를 움직이지 않습니다. 파일 선택창·재생 키·Headless·정답 라벨·설정은 [상세 사용 설명](card_vision/README.md)을 참고하세요.

## 현재 검증 범위

- **이 PC에서 확인**: 하드웨어 없는 테스트(통과하지 않는 홀로그램 회귀 테스트 1개 제외), 펌웨어 컴파일(대체 Servo 헤더), 동작 시뮬레이션 8가지, 리그 콘솔 시뮬레이션 연결(30 fps 표시, 직접 TCP 영상).
- **아직 확인 안 함**: 실제 서보·킬스위치 배선, 실제 Pi에서의 리그 콘솔 연결과 영상 지연, 실제 카메라에서의 판별 정확도와 카메라 정지 정확도, 뒷면 흐름의 실제 기구 동작.

## 카드 이미지 검증 결과

Wikimedia Commons 원본 13장과 그 평면 변형 156장, 총 169장에 대한 결과 이미지를 포함했습니다. 같은 원본의 변형은 독립적인 카드 종류가 아닙니다.

| 실행 | 카드 검출 표시 | 칩 검출 표시 | UNKNOWN |
|---|---:|---:|---:|
| 전체 화면 검사 | 119/169 | 64/169 | 111/169 |
| 여유 있는 검색창 적용 | 107/169 | 64/169 | 123/169 |

**검출 표시는 정확도가 아닙니다.** 홀로그램·결제 아이콘을 칩으로 오인하는 문제가 남아 있습니다. 칩 없는 뒷면 91장 중 19장에서 칩 검출 표시가 발생했습니다. 검색창 적용으로 사진 배경을 카드로 잡던 일부 결과가 UNKNOWN으로 바뀌었으며, 칩 분류기 자체를 개선한 결과는 아닙니다.

![검색창 적용 후 검출 예시](card_vision/outputs/topdown_roi_retest/roi_results_preview.png)

- [첫 검사 보고서](card_vision/outputs/topdown_kit_baseline/TEST_REPORT.md) · [첫 검사 전체 169장](card_vision/outputs/topdown_kit_baseline/batch_20261024_153642_f36f4efa/annotated)
- [검색창 적용 보고서](card_vision/outputs/topdown_roi_retest/REPORT.md) · [재검사 전체 169장](card_vision/outputs/topdown_roi_retest/annotated)
- [전후 이미지 비교](card_vision/outputs/topdown_roi_retest/before_after.png) · [재검사 CSV](card_vision/outputs/topdown_roi_retest/results.csv)
- [테스트·미검증 항목](card_vision/VALIDATION.md) — Windows PC에서 52개 테스트 통과. 실제 기구·검정 필라멘트 바닥·Pi 성능은 미검증.

2026-10-26에는 여유 있는 칩 위치 필터와 같은 색상 배경에서 접점 경계 후보를 찾는 보완을 적용했습니다. 같은 169장 재검사에서 칩 없는 뒷면의 칩 검출 표시는 **19 → 2장**, 앞면을 뒷면으로 추정한 사례는 **4 → 0장**이었습니다. 최종 판정은 앞면 정방향 6장, 앞면 반대방향 27장, 뒷면 추정 16장, 판단 보류 120장입니다. 같은 개발 이미지의 회귀 검사이며 새로운 카드에 대한 성능 추정치가 아닙니다. 본 PC에서는 46개 테스트가 통과했습니다.

- [칩 위치 필터 및 세 가지 업무 상태 보고서](card_vision/outputs/chip_position_retest/REPORT.md)
- [분류 결과 이미지](card_vision/outputs/chip_position_retest/classification_preview.png) · [전체 169장](card_vision/outputs/chip_position_retest/annotated)

이후 면적 2.8% 이상 **및** 가로/세로 비율 1.50 이상일 때만 제외하는 느슨한 결합 조건을 추가했습니다. 같은 169장의 남은 뒷면 오검출 **2 → 0건**, 기존 앞면 칩 검출 **50/50건 유지**를 확인했습니다. 같은 개발 이미지에 맞춘 회귀 결과이며 새로운 카드의 성능을 보장하지 않습니다.

- [최신 크기·비율 조건 보고서](card_vision/outputs/chip_size_retest/REPORT.md) · [결과 이미지](card_vision/outputs/chip_size_retest/classification_preview.png)

원본별 검사창을 키트의 이동/회전 정보로 환산한 오프라인 실험이며, 고정된 실물 카메라에서 하나의 검색창을 사용한 시험은 아닙니다.

## 데이터와 이미지 출처

검증 결과 이미지의 원본 저작자·라이선스·출처와 가공 내용은 [이미지 출처 및 라이선스](card_vision/IMAGE_ATTRIBUTIONS.md)에 정리했습니다. 공개된 테스트 이미지의 파생 결과이며 사용자의 실제 카드 영상은 포함하지 않습니다. 원본 이미지·개인 촬영 데이터·가상환경·설치 패키지·일반 실행 로그는 Git 추적에서 제외합니다.

기존 저장소 내용은 `backup/before-card-vision-2026-10-25` 브랜치에 보존했습니다.
