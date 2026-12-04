# 자원도감 AI

> 기업 잔여 소재(사진 + 메타데이터)를 입력받아 **놀이 장면 이미지 3장(탐색 · 변형 · 조합)** 을 생성하는 FastAPI 기반 멀티모달 생성 파이프라인.

![입력과 결과 예시](docs/images/example.jpg)

텍스트 LLM이 소재 분석 → 아이디어 발산 → 블라인드 채점 → 유형별 선택을 수행하고, 이미지 모델이 장면을 렌더링한 뒤 텍스트 LLM이 원본 대비 검수합니다. 모든 모델 호출은 BAZE API Gateway를 경유합니다.

---

## 목차

- [Overview](#overview)
- [Architecture](#architecture)
- [Pipeline](#pipeline)
- [Getting Started](#getting-started)
- [API](#api)
- [Configuration](#configuration)
- [Output & Monitoring](#output--monitoring)
- [Project Structure](#project-structure)
- [Docs](#docs)

---

## Overview

| 항목 | 내용 |
|---|---|
| **Input** | `multipart/form-data` · 이미지 0~5장 + 필수 필드 9개 (`name`, `original_use`, `material_type[]`, `shape[]`, `size`, `color`, `properties[]`, `interest`, `constraints`) |
| **Output** | 장면 3개 (`type`, `channel`, `title`, `use_shift`, `caption`, `image_url`, `verified` …) + `run_id` |
| **Latency** | `/generate` 약 4~5분 (동기) · 부분 재생성 30초~2분 |
| **Models** | Text `gemini-3.8-flash` (구조화 출력) · Image `gemini-nano-banana-2.1` |
| **Stack** | Python 3.10+, FastAPI, Pydantic v2, google-genai SDK, httpx, Pillow |
| **Storage** | DB 없음. 실행 단위로 `outputs/<run_id>/`에 이미지 + `result.json` 저장 |

### 도메인 용어

| 용어 | 정의 | 코드 |
|---|---|---|
| **놀이 유형** | 탐색(성질 탐구) · 변형(다른 용도로 전환) · 조합(다수 소재·인원의 구조물) | `PlayType` |
| **감각 채널** | 놀이가 사용하는 감각 축 9종. 한 실행의 세 장면은 채널이 서로 달라야 함 | `Channel` |
| **쓰임 전환** | `원래 쓰임 → 새 쓰임` 한 줄 요약. 양쪽 거리가 멀수록 고득점 | `Idea.use_shift` |
| **run_id** | 실행 식별자 `YYYYmmdd-HHMMSS-xxxx`. 재생성 API의 키 | `save_run()` |

---

## Architecture

![시스템 구성](docs/images/architecture.png)

| 컴포넌트 | 역할 |
|---|---|
| `app.py` (:8000) | API 서버. 입력 검증(Enum), 이미지 정규화, 결과 영속화. 모델 호출은 `run_in_threadpool`로 이벤트 루프 비차단 |
| `pipeline.py` | 단계별 LLM 호출, 선택 로직(`pick_best`), 렌더·검수 루프 |
| `schemas.py` | 단계별 I/O 스키마. Gemini `response_schema`로 그대로 전달 |
| `prompts/` | 단계별 system prompt, 이미지 템플릿, 그림체 프리셋. 요청마다 파일에서 로드 (재시작 불필요) |
| `data/case_cards.json` | 사례 DB. ③ 발산 · ④ 채점의 컨텍스트 |
| `monitor/` (:8001) | 실행 기록 대시보드. `outputs/` read-only |

---

## Pipeline

3개 페이즈, 9개 스텝으로 구성됩니다.

| 페이즈 | 스텝 | 요약 |
|---|---|---|
| **Analyze** | ① ② | 입력·이미지에서 놀이 가능 속성 추출 → 확정 소재(`ConfirmedMaterial`) |
| **Ideate & Select** | ②.5 ③ ④ 선택 | 아이 페르소나 관찰 → 후보 12개 발산 → 블라인드 채점 → 유형별 1개 선택 |
| **Render & Verify** | ⑤ ⑥ ⑦ | 브리프 → 이미지 생성 → 검수, 실패 시 `fix_hint`로 재시도 (최대 2회). 유형 3개 병렬 |

![생성 파이프라인](docs/images/pipeline.png)

<details>
<summary><b>스텝별 상세 (모델 · 프롬프트 · thinking · 실측 latency)</b></summary>

| 스텝 | 처리 | 모델 · 프롬프트 · thinking | Latency |
|---|---|---|---|
| ① analyze | 이미지 + 입력 → `MaterialAnalysis` (user_provided / ai_estimated / unverifiable) | Flash · `01_analyze.md` · low | ~12s |
| ② auto_confirm | user 입력 전체 + confidence ≠ low인 추정 → `ConfirmedMaterial` | 코드 | 0s |
| ②.5 imagine_children | 기질이 다른 아이 4명의 첫 반응 (`ChildVoice[]`) | Flash · `02_child_voices.md` · high | 30~50s |
| ③ ideate | 유형별 4개, 총 12개 `Idea` | Flash · `03_ideate.md` · high | 95~150s |
| ④ score | 출처 태그를 제거한 블라인드 루브릭 채점 (`ScoreSheet`) | Flash · `04_select.md` · high | 70~110s |
| pick_best | 가중합 기준 유형별 1개, 채널 중복 금지, `MIN_TOTAL` 미만 제외 | 코드 | 0s |
| ⑤ write_brief | 장면 → 영문 이미지 브리프 (`ImageBrief`) | Flash · `05_brief.md` · low | ~6s |
| ⑥ render | 고정 템플릿 + 스타일 프리셋 + 참조 이미지(최대 3장) | Nano Banana · `06_render_template.txt` | 25~30s |
| ⑦ verify | 원본 대비 7개 체크, `passed`는 코드에서 재계산 | Flash · `07_verify.md` · low | ~7s |

⑤~⑦은 `ThreadPoolExecutor(3)`로 유형별 병렬 실행. 프롬프트 설계 근거는 [PROMPT_DESIGN](docs/PROMPT_DESIGN.md).

</details>

---

## Getting Started

**Requirements**: Python 3.10+, BAZE API Key

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
cp .env.example .env    # BAZE_API_KEY 설정
```

```bash
.venv/bin/uvicorn app:app --port 8000
```

| Endpoint | 용도 |
|---|---|
| http://localhost:8000 | 테스트 UI |
| http://localhost:8000/docs | Swagger UI |

**Health check** — 게이트웨이 연결, 모델 목록, 구조화 출력 확인:

```bash
.venv/bin/python check_baze.py
```

**Batch test** — `test_materials/` 6종을 `/generate`로 일괄 실행 (서버 기동 상태에서):

```bash
.venv/bin/python run_tests.py
```

---

## API

### `POST /generate`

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

<details>
<summary><b>Request fields</b></summary>

| Field | Type | 설명 |
|---|---|---|
| `photos` | file[0..5] | jpeg · png · webp · heic. 서버에서 EXIF 회전 보정 → 긴 변 2000px → JPEG 정규화. 렌더 참조는 앞 3장 |
| `name` | string | 소재 이름 |
| `original_use` | string | 기존 쓰임 (`use_shift`의 좌변) |
| `material_type` | enum[] | `종이·판지` `플라스틱` `섬유·원단` `목재` `금속` `고무` `유리` `스펀지·폼` `복합소재` `기타` `모름` |
| `shape` | enum[] | `판·판재형` `시트·원단형` `원통·관형` `블록형` `조각형` `실·끈형` `비정형` `기타` `모름` |
| `size` | string | 크기 및 두께 |
| `color` | string | 색상 |
| `properties` | enum[] | `잘 휘어져요` `잘 늘어나요` `단단해요` `부드러워요` `가벼워요` `속이 비어있어요` `서로 끼울 수 있어요` `쌓을 수 있어요` `빛이 통과해요` `거칠거칠해요` `기타` `모름` |
| `interest` | string | 활용 목적. 조합 장면의 규모·인원에 반영 |
| `constraints` | string | 제약 (쉼표 구분, 없으면 `없음`). 위반 후보는 선택에서 제외 |
| `creativity` | `safe` \| `balanced` \| `wild` | optional, default `balanced` |
| `style` | `clay_real` \| `clay` \| `sketch` | optional, default `IMAGE_STYLE` |
| `provocation` | string | optional. ②.5에 전달되는 교사 질문 |

- 배열 필드는 동일 키 반복 전송. Enum 외 값은 `422`.
- `모름`은 user_provided에서 제외되고 ①에서 이미지 기반으로 추정, 선택된 `properties`는 확정 속성으로 취급.

</details>

<details>
<summary><b>Errors</b></summary>

| Status | 원인 |
|---|---|
| 400 | 미지원/디코딩 불가 이미지 |
| 404 | 존재하지 않는 `run_id` |
| 409 | 재생성에 필요한 중간 산출물이 없는 legacy 기록 |
| 422 | 필수 필드 누락, Enum 위반, 잘못된 `play_type` |
| 502 | 파이프라인 내부 예외 (게이트웨이 타임아웃 등). `detail`에 `ExceptionType: message` |

</details>

### Regenerate / Rerender

이전 실행의 `result.json`에 저장된 중간 산출물을 재사용해 필요한 스텝만 재실행합니다. 요청 바디 없음. 결과는 항상 새 `run_id`로 저장되며 원본은 유지됩니다.

| Endpoint | 동작 | 재실행 스텝 | Latency |
|---|---|---|---|
| `POST /regenerate/{run_id}` | 3장 전체 새 아이디어 | ②.5 ~ ⑦ | ~4m |
| `POST /regenerate/{run_id}/{play_type}` | 1장만 차순위 후보로 교체 | ⑤ ~ ⑦ (후보 소진 시 ②.5 ~ ⑦) | 30~60s |
| `POST /rerender/{run_id}` | 아이디어 유지, 이미지 3장 재생성 | ⑤ ~ ⑦ | 1~2m |
| `POST /rerender/{run_id}/{play_type}` | 아이디어 유지, 이미지 1장 재생성 | ⑤ ~ ⑦ | ~35s |

`play_type` ∈ `탐색` · `변형` · `조합`

```bash
curl -X POST http://localhost:8000/regenerate/20261204-042047-12b8/탐색
```

![생성 · 재생성 API](docs/images/regenerate.png)

<details>
<summary><b>Response fields (재생성 관련)</b></summary>

| Field | 설명 |
|---|---|
| `regenerated_from` | 원본 `run_id` |
| `regenerated_types` | 재생성한 유형 |
| `mode` | `full` · `new_ideas` · `next_candidate` · `rerender` |
| `scenes[].kept_from` | 유지된 장면의 원본 `run_id` |

유형별 재생성은 유지 장면과 채널 중복을 피하고, `used_titles`(실행 체인 내 유형별 사용 이력)에 있는 후보는 제외합니다.

</details>

<details>
<summary><b>Step API (백엔드 연동용)</b></summary>

사용자 확인 단계를 분리하는 플로우용. 상세는 [DEVELOPER_GUIDE](docs/DEVELOPER_GUIDE.md#4-api-명세).

| Endpoint | 스텝 |
|---|---|
| `POST /analyze` | ① |
| `POST /scenes` | ③ ~ ⑦ (`ConfirmedMaterial` 입력) |
| `POST /cases/extract` | ⓪ 사례 자료 → `CaseCard` (admin) |

</details>

---

## Configuration

`.env` 또는 환경 변수로 설정합니다.

| Variable | Default | 설명 |
|---|---|---|
| `BAZE_API_KEY` | — (required) | 게이트웨이 인증 키 |
| `TEXT_MODEL` | `gemini-3.8-flash` | ① ②.5 ⑤ ⑦ |
| `IDEA_MODEL` | `TEXT_MODEL` | ③ ④ 분리 지정 |
| `IMAGE_MODEL` | `gemini-nano-banana-2.1` | ⑥ |
| `IMAGE_SIZE` / `IMAGE_ASPECT` | `1K` / `4:3` | 렌더 해상도·비율 |
| `IMAGE_STYLE` | `clay_real` | 스타일 프리셋 (`prompts/styles/*.txt`) |
| `THINKING_VOICES` / `THINKING_IDEATE` / `THINKING_SCORE` | `high` | ②.5 / ③ / ④ thinking level. `THINKING_SCORE=low` 시 ④ 68~112s → 16~23s (평가 중) |
| `FORCE_CHANNELS` | (none) | 유형별 채널 고정. 예) `조합:빛`, `조합:빛,탐색:소리` |

```bash
FORCE_CHANNELS="조합:빛" .venv/bin/uvicorn app:app --port 8000
```

---

## Output & Monitoring

```
outputs/<run_id>/
├── input_1.jpg     # 정규화된 입력 이미지 (재생성 입력으로 재사용)
├── 탐색.png
├── 변형.png
├── 조합.png
└── result.json     # input, analysis, child_voices, ideas(12), scores, scenes(image_prompt, verification),
                    # timings, used_titles, regenerated_from, mode
```

품질 이슈 트레이싱: `scenes[].image_prompt` → `verification` → `scores` → `ideas` 순으로 역추적.

**Monitor** — `outputs/`를 15초 주기로 폴링해 latency, 스텝별 평균, 소재별 최신 결과를 표시:

```bash
.venv/bin/uvicorn monitor.app:app --port 8001    # OUTPUTS_DIR로 경로 변경 가능
```

---

## Project Structure

```
kakao_ai/
├── app.py               # FastAPI 엔드포인트, 입력 검증, 이미지 정규화, 결과 저장
├── pipeline.py          # 파이프라인 스텝, 선택 로직, 렌더·검수 루프
├── schemas.py           # Pydantic 스키마 (입력 Enum 포함)
├── prompts/             # system prompt (*.md), 이미지 템플릿, styles/
├── data/                # case_cards.json (사례 DB)
├── static/              # 테스트 UI
├── monitor/             # 모니터링 서버
├── test_materials/      # 테스트 픽스처 6종 (photo.jpg + material.json)
├── run_tests.py         # 배치 테스트 러너
├── check_baze.py        # 게이트웨이 헬스 체크
├── reports/             # 실험 리포트
└── docs/                # 가이드 문서, 다이어그램 (images/, 소스: diagrams.html)
```

---

## Docs

| 문서 | 내용 |
|---|---|
| [USER_GUIDE](docs/USER_GUIDE.md) | 테스트 UI 사용법, 입력 가이드, FAQ (비개발 직군 대상) |
| [DEVELOPER_GUIDE](docs/DEVELOPER_GUIDE.md) | API 명세, 데이터 모델, 결과 로그, 프롬프트 수정 워크플로, 배포·연동 |
| [PROMPT_DESIGN](docs/PROMPT_DESIGN.md) | 스텝별 입력 구성 원칙과 프롬프트 설계 근거 |
