# 자원도감 AI

> 기업에서 나온 잔여 소재의 사진과 정보를 입력하면, 아이들이 그 소재로 노는 장면 이미지 3장을 생성하는 FastAPI 서버.

```
Input   소재 사진 0~5장 + 소재 정보 폼 (이름, 원래 용도, 재질, 모양, 크기, 색, 성질, 관심사, 제약)
Output  놀이 장면 3개 (탐색 / 변형 / 조합). 장면마다 제목, 설명, 이미지 1장
```

---

## 목차

- [Overview](#overview)
- [Architecture](#architecture)
- [Pipeline](#pipeline)
- [Getting Started](#getting-started)
- [Usage](#usage)
- [API Reference](#api-reference)
- [Configuration](#configuration)
- [Development](#development)
- [Project Structure](#project-structure)
- [Documentation](#documentation)

---

## Overview

### 생성 결과

요청 한 번에 아래 세 유형의 장면을 하나씩 만듭니다. (예시는 지퍼 자투리 실행 결과)

| 유형 | 정의 | 예시 |
|---|---|---|
| **탐색** | 소재 자체의 성질(소리, 빛, 촉감 등)을 관찰하는 놀이 | 지퍼를 천천히 당기며 이빨이 내는 소리 듣기 |
| **변형** | 소재를 원래 용도와 전혀 다른 물건으로 바꾸는 놀이 | 지퍼를 오므려 단추를 삼키는 악어 입으로 |
| **조합** | 소재 여러 개를 이어 큰 구조물을 만드는 놀이 | 반쯤 연 지퍼들을 이어 구슬이 굴러가는 길로 |

각 장면은 텍스트 LLM이 아이디어를 만들고 이미지 모델이 그린 뒤, 텍스트 LLM이 원본 소재와 비교해 검수한 결과입니다.

### 스펙

| 항목 | 내용 |
|---|---|
| **API** | `POST /generate` (`multipart/form-data`) → 장면 3개 + `run_id` 반환 |
| **Latency** | 동기 처리, 약 4~5분. 장면 1개만 다시 만들 때 30초~2분 |
| **Models** | 텍스트 `gemini-3.8-flash` (JSON 스키마 출력) · 이미지 `gemini-nano-banana-2.1` |
| **Gateway** | 모든 모델 호출은 BAZE API Gateway 경유 (`BAZE_API_KEY` 필요) |
| **Stack** | Python 3.10+, FastAPI, Pydantic v2, google-genai, httpx, Pillow |
| **Storage** | DB 없음. 실행마다 `outputs/<run_id>/`에 이미지와 `result.json` 저장 |

### 용어

코드와 응답 필드에 반복해서 나오는 용어입니다.

| 용어 | 의미 | 코드 |
|---|---|---|
| **놀이 유형** | 탐색 / 변형 / 조합 | `PlayType` |
| **감각 채널** | 장면이 주로 쓰는 감각 축. `소리`, `빛`, `그림자`, `흔적·찍기`, `숨김·드러냄`, `몸·움직임`, `공간 만들기`, `이어 만드는 구조`, `대형 공동작업` 9종. 세 장면은 서로 다른 채널을 써야 함 | `Channel` |
| **쓰임 전환** | `원래 쓰임 → 새 쓰임` 한 줄 요약 (예: `여닫는 잠금 부품 → 단추 삼키는 악어 턱`) | `Idea.use_shift` |
| **run_id** | 실행 ID (`YYYYmmdd-HHMMSS-xxxx`). 결과 폴더 이름이자 재생성 API의 키 | `save_run()` |

---

## Architecture

```
Client ── multipart ──▶ app.py ──▶ pipeline.py ──▶ BAZE Gateway ──▶ Gemini (text / image)
                          │
                          └──▶ outputs/<run_id>/ (PNG + result.json) ◀── monitor/ (read-only)
```

| 파일 | 역할 |
|---|---|
| `app.py` (:8000) | HTTP 레이어. 폼 검증, 업로드 이미지 정규화(회전 보정·JPEG 변환), 결과 저장. 모델 호출은 `run_in_threadpool`로 실행해 이벤트 루프를 막지 않음 |
| `pipeline.py` | 생성 로직 전체. 단계별 LLM 호출, 후보 선택(`pick_best`), 이미지 생성·검수 루프 |
| `schemas.py` | 단계별 입출력 Pydantic 모델. Gemini `response_schema`로 그대로 넘겨 JSON 출력을 강제 |
| `prompts/` | 단계별 시스템 프롬프트, 이미지 프롬프트 템플릿, 그림체 프리셋. 요청마다 파일을 다시 읽으므로 수정 후 재시작 불필요 |
| `data/case_cards.json` | 기존 놀이 사례 모음. 아이디어 생성·채점 시 참고 자료로 주입 |
| `monitor/` (:8001) | `outputs/`를 읽어 실행 기록을 보여 주는 대시보드 (별도 서버) |

---

## Pipeline

`POST /generate` 한 번은 아래 순서로 처리됩니다. LLM은 판단(분석, 아이디어, 점수, 검수)만 하고, 합계 계산과 선택은 코드가 합니다.

**1. 소재 분석**: `analyze_material` → `auto_confirm`
사진과 폼을 LLM에 넘겨 소재 속성(재질, 형태, 성질 등)을 정리합니다. 폼에 입력된 값은 그대로 쓰고, 사진에서만 알 수 있는 정보는 AI 추정치로 추가합니다. 추정 신뢰도가 `low`인 항목은 버립니다. 결과는 `ConfirmedMaterial`.

**2. 아이 반응 생성**: `imagine_children`
성향이 다른 가상의 아이 4명이 이 소재를 처음 봤을 때의 말과 행동을 생성합니다. 어른 시점의 뻔한 아이디어를 줄이기 위한 다음 단계의 입력 재료입니다.

**3. 아이디어 생성**: `ideate`
소재 정보, 아이 반응, 사례 DB를 넣어 유형별 4개씩 총 12개의 후보(`Idea`)를 만듭니다.

**4. 채점**: `score`
12개 후보를 항목별 1~5점으로 채점합니다(소재 활용도, 쓰임 전환 거리, 의외성, 실현 가능성 등). 후보가 어느 입력에서 나왔는지는 가리고 채점해 편향을 줄입니다.

**5. 선택**: `pick_best` (코드)
가중합 점수로 유형별 1개를 고릅니다. 세 장면의 감각 채널이 겹치지 않는 조합 중 합계가 가장 높은 조합을 택하고, 실현 불가·제약 위반·`MIN_TOTAL` 미만 후보는 제외합니다.

**6. 이미지 생성 + 검수**: `write_brief` → `render` → `verify` (유형 3개 병렬)
장면을 영문 이미지 지시문으로 바꾸고, 원본 사진을 참조 이미지로 넣어 그립니다. 이어서 LLM이 원본과 비교해 7개 항목(소재 일치, 장면 일치, 안전한 묘사, 이미지 내 글자 없음 등)을 검사하고, 실패하면 수정 지시(`fix_hint`)를 붙여 최대 2회 다시 그립니다.

재생성 API는 이 결과(`result.json`)를 재사용해 필요한 단계만 다시 실행합니다. ([API Reference](#api-reference) 참고)

<details>
<summary><b>단계별 상세 (함수 · 프롬프트 · thinking · 실측 latency)</b></summary>

| # | 함수 | 출력 | 프롬프트 · thinking | Latency |
|---|---|---|---|---|
| 1 | `analyze_material` | `MaterialAnalysis` (폼 값 / AI 추정 / 확인 불가로 구분) | `01_analyze.md` · low | ~12s |
| 1 | `auto_confirm` | `ConfirmedMaterial` | 코드 | 0s |
| 2 | `imagine_children` | `ChildVoice[]` ×4 | `02_child_voices.md` · high | 30~50s |
| 3 | `ideate` | `Idea[]` ×12 | `03_ideate.md` · high | 95~150s |
| 4 | `score` | `Score[]` ×12 | `04_select.md` · high | 70~110s |
| 5 | `pick_best` | `TypePick[]` ×3 | 코드 | 0s |
| 6 | `write_brief` | `ImageBrief` | `05_brief.md` · low | ~6s |
| 6 | `render` | PNG | `06_render_template.txt` + 그림체 프리셋 + 참조 이미지 최대 3장 | 25~30s |
| 6 | `verify` | `Verification` (7 checks, `passed`는 코드에서 재계산) | `07_verify.md` · low | ~7s |

- 6단계는 `ThreadPoolExecutor(3)`로 유형별 병렬 실행.
- 채점 합계: `소재활용×3 + 쓰임거리×3 + 의외성×w + 개방성 + 유형적합×2 + 시각화 + 배려 − 사례복제 5`. `w`는 `creativity` 설정에 따라 바뀜.
- 프롬프트 설계 근거는 [PROMPT_DESIGN](docs/PROMPT_DESIGN.md).

</details>

---

## Getting Started

### Prerequisites

- Python 3.10+
- BAZE API Gateway 키 (`BAZE_API_KEY`)

### Installation

```bash
git clone https://github.com/chaeyeoniklmw/kakao_ai.git
```

```bash
cd kakao_ai
```

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
cp .env.example .env
```

`.env`의 `BAZE_API_KEY`를 실제 키로 바꿉니다. 나머지 값은 기본값으로 동작합니다 ([Configuration](#configuration)).

### Run

```bash
.venv/bin/uvicorn app:app --port 8000
```

| URL | 설명 |
|---|---|
| http://localhost:8000 | 테스트 UI (폼 입력 → 생성 → 재생성) |
| http://localhost:8000/docs | Swagger UI. 파일 업로드 포함 모든 API를 직접 호출 가능 |

게이트웨이 연결이 정상인지 먼저 확인하려면:

```bash
.venv/bin/python check_baze.py
```

---

## Usage

### 1. 장면 생성

```bash
curl -X POST http://localhost:8000/generate \
  -F photos=@photo.jpg \
  -F name=지퍼 \
  -F original_use="의류 부자재" \
  -F material_type=플라스틱 -F material_type=섬유·원단 \
  -F shape=실·끈형 \
  -F size="길이 약 20cm" \
  -F color="여러 색" \
  -F properties="잘 휘어져요" -F properties="서로 끼울 수 있어요" \
  -F interest="유아 놀이 프로그램" \
  -F constraints="슬라이더가 작아 삼킴 주의"
```

응답 (요약):

```json
{
  "run_id": "20261204-052400-5784",
  "mode": "full",
  "seconds": 236,
  "scenes": [
    {
      "type": "변형",
      "channel": "숨김·드러냄",
      "title": "뻐끔거리는 지퍼 악어 입",
      "use_shift": "여닫는 잠금 부품 → 단추 삼키는 악어 턱",
      "caption": "지퍼를 둥글게 오므려 만든 악어 입속으로 노란 단추를 쏙 집어넣어요.",
      "image_url": "http://localhost:8000/outputs/20261204-052400-5784/변형.png",
      "verified": true,
      "attempts": 1
    }
  ],
  "log_url": "http://localhost:8000/outputs/20261204-052400-5784/result.json"
}
```

### 2. 마음에 안 드는 장면만 다시 만들기

받은 `run_id`로 호출합니다. 나머지 장면은 그대로 유지됩니다.

```bash
# 탐색 장면을 다른 아이디어로 교체
curl -X POST http://localhost:8000/regenerate/20261204-052400-5784/탐색
```

```bash
# 변형 장면은 아이디어 그대로, 그림만 다시
curl -X POST http://localhost:8000/rerender/20261204-052400-5784/변형
```

---

## API Reference

| Method | Path | 설명 | Latency |
|---|---|---|---|
| `POST` | `/generate` | 소재 입력 → 장면 3개 생성 | 4~5m |
| `POST` | `/regenerate/{run_id}` | 소재 분석만 재사용, 3개 모두 새 아이디어로 | ~4m |
| `POST` | `/regenerate/{run_id}/{play_type}` | 1개만 다음 순위 후보로 교체 | 30~70s |
| `POST` | `/rerender/{run_id}` | 아이디어 유지, 이미지 3장만 다시 생성 | 1~2m |
| `POST` | `/rerender/{run_id}/{play_type}` | 아이디어 유지, 이미지 1장만 다시 생성 | ~30s |
| `GET` | `/outputs/{run_id}/{file}` | 생성된 이미지, `result.json` | — |

- `play_type`: `탐색` · `변형` · `조합`
- 재생성·재렌더링은 요청 바디가 없습니다. 결과는 항상 **새 `run_id`** 로 저장되고 원본은 남습니다.

### `POST /generate` request

`multipart/form-data`. 배열 필드는 같은 키를 반복해서 보냅니다 (`-F shape=A -F shape=B`).

| Field | Type | Required | 설명 |
|---|---|---|---|
| `photos` | file[] | – | 0~5장. jpeg · png · webp · heic. 서버에서 회전 보정 후 JPEG(긴 변 2000px)로 변환. 이미지 생성 참조에는 앞 3장 사용 |
| `name` | string | ✓ | 소재 이름 |
| `original_use` | string | ✓ | 원래 용도. `use_shift`의 왼쪽 값이 됨 |
| `material_type` | enum[] | ✓ | `종이·판지` `플라스틱` `섬유·원단` `목재` `금속` `고무` `유리` `스펀지·폼` `복합소재` `기타` `모름` |
| `shape` | enum[] | ✓ | `판·판재형` `시트·원단형` `원통·관형` `블록형` `조각형` `실·끈형` `비정형` `기타` `모름` |
| `size` | string | ✓ | 크기 및 두께 |
| `color` | string | ✓ | 색상 |
| `properties` | enum[] | ✓ | `잘 휘어져요` `잘 늘어나요` `단단해요` `부드러워요` `가벼워요` `속이 비어있어요` `서로 끼울 수 있어요` `쌓을 수 있어요` `빛이 통과해요` `거칠거칠해요` `기타` `모름` |
| `interest` | string | ✓ | 활용 목적. 조합 장면의 규모·인원에 반영 |
| `constraints` | string | ✓ | 주의사항(쉼표 구분). 없으면 `없음`. 위반하는 후보는 선택에서 제외 |
| `creativity` | enum | – | `safe` · `balanced`(기본) · `wild`. 채점에서 의외성 가중치를 조절 |
| `style` | enum | – | `clay_real` · `clay` · `sketch`. 기본값은 `IMAGE_STYLE` |
| `provocation` | string | – | 아이 반응 생성 단계에 넣을 교사 질문 (예: "이게 살아 있다면?") |

`모름`을 고른 항목은 사진을 보고 AI가 추정합니다.

### Response

| Field | 설명 |
|---|---|
| `run_id` | 실행 ID. 재생성 API의 키 |
| `mode` | 실행 경로. `full` · `new_ideas` · `next_candidate` · `rerender` |
| `seconds` | 총 소요 시간 |
| `scenes[]` | `type`, `channel`, `title`, `use_shift`, `child_says`, `caption`, `image_url`, `verified`, `attempts` |
| `scenes[].kept_from` | 재생성 시 그대로 유지된 장면의 원본 `run_id` |
| `regenerated_from` / `regenerated_types` | 재생성 원본 `run_id`와 다시 만든 유형 |
| `log_url` | 중간 결과 전체가 담긴 `result.json` 경로 |

### Errors

| Status | 원인 |
|---|---|
| `400` | 지원하지 않거나 열 수 없는 이미지 |
| `404` | 없는 `run_id` |
| `409` | 재생성에 필요한 중간 결과가 없는 예전 실행 기록 |
| `422` | 필수 필드 누락, 허용되지 않은 enum 값, 잘못된 `play_type` |
| `502` | 파이프라인 내부 오류 (게이트웨이 타임아웃 등). `detail`에 `ExceptionType: message` |

### 단계별 API

사용자가 분석 결과를 확인·수정한 뒤 생성하는 흐름처럼, 단계를 나눠 호출해야 할 때 사용합니다. 명세는 [DEVELOPER_GUIDE](docs/DEVELOPER_GUIDE.md#4-api-명세).

| Path | 수행 단계 |
|---|---|
| `POST /analyze` | 1. 소재 분석 |
| `POST /scenes` | 2~6 (`ConfirmedMaterial`을 입력으로 받음) |
| `POST /cases/extract` | 사례 자료 → `CaseCard` 변환 (사례 DB 관리용) |

---

## Configuration

`.env` 또는 환경 변수로 설정합니다.

| Variable | Default | 설명 |
|---|---|---|
| `BAZE_API_KEY` | **required** | 게이트웨이 인증 키 |
| `TEXT_MODEL` | `gemini-3.8-flash` | 텍스트 단계 전체에 쓰는 모델 |
| `IDEA_MODEL` | `TEXT_MODEL` | 3. 아이디어 생성 · 4. 채점만 다른 모델로 바꿀 때 |
| `IMAGE_MODEL` | `gemini-nano-banana-2.1` | 이미지 생성 모델 |
| `IMAGE_SIZE` / `IMAGE_ASPECT` | `1K` / `4:3` | 생성 이미지 해상도·비율 |
| `IMAGE_STYLE` | `clay_real` | 기본 그림체 (`prompts/styles/*.txt`) |
| `THINKING_VOICES` / `THINKING_IDEATE` / `THINKING_SCORE` | `high` | 2 / 3 / 4단계의 thinking level. `THINKING_SCORE=low`면 채점이 70~110s → 16~23s (품질 검토 중) |
| `FORCE_CHANNELS` | (없음) | 유형별 감각 채널 고정. 예: `조합:빛`, `조합:빛,탐색:소리` |

---

## Development

### 테스트 소재로 일괄 실행

`test_materials/`의 소재 6종을 `/generate`로 실행합니다. 서버가 떠 있어야 합니다.

```bash
.venv/bin/python run_tests.py              # 전체
```

```bash
.venv/bin/python run_tests.py 03           # 이름에 03이 들어간 소재만
```

옵션: `--no-photo`, `--creativity wild`, `--style sketch`, `--provocation "..."`, `--url http://...`

### 결과 디버깅

실행마다 아래 파일이 남습니다.

```
outputs/<run_id>/
├── input_1.jpg     # 정규화된 입력 사진 (재생성 때 재사용)
├── 탐색.png · 변형.png · 조합.png
└── result.json     # 모든 단계의 중간 결과 + 단계별 소요 시간
```

결과가 이상하면 `result.json`을 뒤에서부터 봅니다: `scenes[].verification`(검수) → `scenes[].image_prompt`(이미지 지시문) → `scores`(채점) → `ideas`(후보) → `analysis`(소재 분석).

### 모니터

`outputs/`를 읽어 실행 기록, 단계별 평균 소요 시간, 소재별 최신 결과를 보여 주는 대시보드입니다 (15초마다 갱신).

```bash
.venv/bin/uvicorn monitor.app:app --port 8001
```

다른 위치의 결과를 보려면 `OUTPUTS_DIR=/path/to/outputs`를 지정합니다.

### 프롬프트 수정

`prompts/`의 파일은 요청마다 다시 읽으므로 서버 재시작 없이 바로 반영됩니다. 수정 후 `run_tests.py`로 같은 소재를 돌려 이전 `result.json`과 비교합니다. 설계 근거는 [PROMPT_DESIGN](docs/PROMPT_DESIGN.md).

---

## Project Structure

```
kakao_ai/
├── app.py               # FastAPI 엔드포인트, 입력 검증, 이미지 정규화, 결과 저장
├── pipeline.py          # 단계별 LLM 호출, 후보 선택, 이미지 생성·검수 루프
├── schemas.py           # Pydantic 입출력 스키마 (폼 enum 포함)
├── prompts/             # 단계별 프롬프트(*.md), 이미지 템플릿, styles/
├── data/                # case_cards.json (사례 DB)
├── static/              # 테스트 UI
├── monitor/             # 모니터 서버 (:8001)
├── test_materials/      # 테스트 소재 6종 (photo.jpg + material.json)
├── run_tests.py         # 일괄 실행 스크립트
├── check_baze.py        # 게이트웨이 연결 확인
├── reports/             # 실험 리포트
└── docs/                # 가이드 문서
```

---

## Documentation

| 문서 | 대상 | 내용 |
|---|---|---|
| [USER_GUIDE](docs/USER_GUIDE.md) | 기획·운영 | 테스트 UI 사용법, 입력 가이드, FAQ |
| [DEVELOPER_GUIDE](docs/DEVELOPER_GUIDE.md) | 개발 | API 상세 명세, 데이터 모델, 결과 로그 구조, 배포·연동 |
| [PROMPT_DESIGN](docs/PROMPT_DESIGN.md) | 개발·기획 | 단계별 입력 구성과 프롬프트 설계 근거 |
