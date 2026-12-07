# 자원도감 AI 개발자 가이드

> 대상: 이 AI 서버를 실행·수정·배포하거나 Spring Boot 백엔드와 연결하는 개발자
> 결과를 테스트만 하는 사람은 [사용자 가이드](USER_GUIDE.md)를, 단계별 프롬프트 입력 원칙은 [프롬프트 설계](PROMPT_DESIGN.md)를 보세요. 전체 흐름 플로우차트는 [README](../README.md)에 있습니다.

---

## 1. 한눈에 보기

FastAPI 서버 하나가 **텍스트 모델(Gemini Flash) → 이미지 모델(Nano Banana)** 순서의 다단계 파이프라인을 실행합니다. 모든 모델 호출은 **BAZE API Gateway**를 거칩니다.

| 구분 | 내용 |
|---|---|
| 언어/프레임워크 | Python 3.10, FastAPI, Pydantic v2 |
| 텍스트 모델 | `TEXT_MODEL` (기본 `gemini-3.8-flash`), 구조화 출력(JSON Schema) |
| 이미지 모델 | `IMAGE_MODEL` (기본 `gemini-nano-banana-2.1`) |
| 게이트웨이 | BAZE (`https://factchat-cloud.mindlogic.ai/v1/gateway`) |
| 상태 저장 | DB 없음. 실행마다 `outputs/<run_id>/`에 이미지 + `result.json` 저장, 재생성은 이 파일을 다시 읽음 |
| 사례 DB | `data/case_cards.json` (운영 시 MySQL JSON 컬럼 예정) |

---

## 2. 저장소 구조

```
kakao_ai/
├── app.py                    # FastAPI 엔드포인트, 입력 검증·사진 정규화, 결과 저장, 정적 파일 서빙
├── pipeline.py               # 단계별 모델 호출 함수 + 전체 흐름 + 설정 상수
├── schemas.py                # 단계별 입출력 Pydantic 모델 (= Gemini response_schema)
├── prompts/                  # 단계별 시스템 프롬프트 (코드와 분리, 수정 빈도 가장 높음)
│   ├── _shared_play_types.md #   탐색·변형·조합 정의 + 원칙. {{PLAY_TYPES}}로 모든 단계에 삽입
│   ├── 00_case_extract.md    #   ⓪ 사례 자료 → CaseCard
│   ├── 01_analyze.md         #   ① 소재 → 놀이 가능 성질 3그룹
│   ├── 02_child_voices.md    #   ②.5 아이 시점 발산
│   ├── 03_ideate.md          #   ③ 아이디어 발산
│   ├── 04_select.md          #   ④ 채점 루브릭
│   ├── 05_brief.md           #   ⑤ 이미지 프롬프트 가변부 (영문)
│   ├── 06_render_template.txt#   ⑥ 이미지 프롬프트 고정 템플릿 ({{OPENING}} {{STYLE}}은 styles/에서)
│   ├── 07_verify.md          #   ⑦ 생성 이미지 검수
│   └── styles/               #   그림체 프리셋: clay_real.txt(기본), clay.txt, sketch.txt
├── data/case_cards.json      # 사례 DB 시드 (ZA-001 기저귀 원단 사례)
├── static/index.html         # 테스트용 웹 화면 (GET /)
├── test_materials/           # 테스트 소재 세트 (photo.jpg + material.json)
├── run_tests.py              # test_materials → /generate 일괄 실행
├── check_baze.py             # 게이트웨이 연결 확인
├── monitor/                  # 생성 모니터 (별도 서버 :8001, outputs/ 읽기 전용)
├── docs/                     # 사용자·개발자 가이드, 프롬프트 설계
├── requirements.txt
├── .env.example              # 환경변수 템플릿 (실제 키는 .env, Git 제외)
└── outputs/                  # 생성 결과 (Git 제외)
```

---

## 3. 로컬 개발 환경

### 설치

```bash
python3.10 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
cp .env.example .env
```

`.env`에 BAZE 키를 넣습니다.

### 환경변수

| 변수 | 기본값 | 설명 |
|---|---|---|
| `BAZE_API_KEY` | (필수) | 없으면 `pipeline.py` import 시점에 `KeyError` |
| `BAZE_BASE` | `https://factchat-cloud.mindlogic.ai/v1/gateway` | 게이트웨이 주소 |
| `TEXT_MODEL` | `gemini-3.8-flash` | ①⑤⑦⓪ 분석·브리프·검수 |
| `IDEA_MODEL` | `TEXT_MODEL`과 같음 | ②.5③④ 아이 시점·발산·채점. **`gemini-4-carbon` + thinking high는 게이트웨이 504 타임아웃 발생 이력 있음** |
| `IMAGE_MODEL` | `gemini-nano-banana-2.1` | ⑥ 렌더링. 비교용 `gemini-3.1-flash-image-preview`, 빠른 초안 `gemini-3.1-flash-lite-image` |
| `IMAGE_SIZE` | `1K` | `1K` / `2K` / `4K` |
| `IMAGE_ASPECT` | `4:3` | 이미지 비율 |
| `IMAGE_STYLE` | `clay_real` | 기본 그림체 (`prompts/styles/<이름>.txt`). 요청의 `style`이 우선 |
| `THINKING_VOICES` · `THINKING_IDEATE` · `THINKING_SCORE` | `high` | ②.5 · ③ · ④ 추론 수준 (`low`·`medium`·`high`). `THINKING_SCORE=low`면 채점 68~112초 → 16~23초 (검토 중) |
| `FORCE_CHANNELS` | 없음 | 유형별 감각 채널 고정. 예) `조합:빛`. ③에 고정 규칙을 넣고 선택도 그 채널 후보로 제한 |

`.env`는 `python-dotenv`가 자동으로 읽습니다. 값에 쉘 명령 같은 잘못된 줄이 있으면 `could not parse statement` 경고가 납니다.

### 실행과 확인

```bash
.venv/bin/uvicorn app:app --port 8000 --reload
```

`--reload`를 붙이면 `.py` 수정 시 자동 재시작됩니다. **프롬프트(`.md`)는 요청마다 파일에서 읽으므로 재시작 없이 바로 반영됩니다.** (`load_prompt`가 매 호출 시 `read_text`)

```bash
.venv/bin/python check_baze.py
```

키 → 모델 목록 → 텍스트 호출 → 구조화 출력 순서로 확인합니다. `--image`를 붙이면 이미지 1장도 생성합니다(크레딧 차감).

| 주소 | 내용 |
|---|---|
| `http://localhost:8000/` | 테스트 웹 화면 |
| `http://localhost:8000/docs` | Swagger UI (파일 업로드 포함 테스트 가능) |
| `http://localhost:8000/outputs/<run_id>/…` | 생성 결과 정적 파일 |

생성 모니터(별도 서버)는 `outputs/`를 읽기만 합니다.

```bash
.venv/bin/uvicorn monitor.app:app --port 8001
```

---

## 4. API 명세

### 4.1 `POST /generate` — 원스텝 (입력 → 이미지 3장)

사용자 확인 단계를 코드(`auto_confirm`)로 대신해, 한 번의 요청으로 끝까지 실행합니다. 모델 호출은 스레드 풀에서 실행되어 다른 요청을 막지 않습니다. **동기 요청이며 4~5분 걸립니다.** 클라이언트 타임아웃을 10분 이상으로 잡으세요.

**요청** `multipart/form-data`

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `photos` | file[] | 선택 (0~5) | `image/jpeg·png·webp·heic·heif`. 서버가 EXIF 방향 보정 → 긴 변 2000px → JPEG로 정규화. 첫 장이 대표, 렌더링 참조는 앞 3장. 읽을 수 없는 파일은 400 |
| `name` | string | 필수 | 소재 이름 |
| `original_use` | string | 필수 | 기존 쓰임 |
| `material_type` | enum[] | 필수 | 재질 (복수, 같은 키 반복): 종이·판지, 플라스틱, 섬유·원단, 목재, 금속, 고무, 유리, 스펀지·폼, 복합소재, 기타, 모름 |
| `shape` | enum[] | 필수 | 형태 (복수): 판·판재형, 시트·원단형, 원통·관형, 블록형, 조각형, 실·끈형, 비정형, 기타, 모름 |
| `size` | string | 필수 | 크기 및 두께 |
| `color` | string | 필수 | 색상 |
| `properties` | enum[] | 필수 | 물성 및 특징 (복수): 잘 휘어져요, 잘 늘어나요, 단단해요, 부드러워요, 가벼워요, 속이 비어있어요, 서로 끼울 수 있어요, 쌓을 수 있어요, 빛이 통과해요, 거칠거칠해요, 기타, 모름 |
| `interest` | string | 필수 | 알아보고 싶은 활용. ③에서 조합 장면의 인원·규모에 반영 |
| `constraints` | string | 필수 | 기타 특이사항 및 제약 (없으면 `없음`). 쉼표·줄바꿈·`;`·`/`로 구분. 어기는 후보는 선택에서 제외, 검수 항목 `constraint_respected` |
| `style` | `clay_real`·`clay`·`sketch` | 선택 (기본 `IMAGE_STYLE` = `clay_real`) | 그림체 프리셋 |
| `creativity` | `safe`·`balanced`·`wild` | 선택 (기본 `balanced`) | [6장](#6-창의성-설계) |
| `provocation` | string | 선택 | 교사의 질문. ②.5 단계에 전달 |

"모름"은 분석 단계에서 사진으로 추정하고(사용자 입력으로 넣지 않음), "기타"는 무시합니다. 고른 물성은 `user_provided`로 들어갑니다 (`prompts/01_analyze.md`).

```bash
curl -s -m 900 \
  -F "photos=@test_materials/03_zipper_scraps/photo.jpg;type=image/jpeg" \
  --form-string "name=봉제 지퍼 자투리" --form-string "original_use=의류 생산 후 남은 지퍼예요" \
  -F "material_type=섬유·원단" -F "material_type=금속" -F "shape=실·끈형" \
  --form-string "size=길이 20~50cm, 폭 약 3cm" --form-string "color=남색, 코랄, 겨자색" \
  -F "properties=잘 휘어져요" -F "properties=서로 끼울 수 있어요" \
  --form-string "interest=초등 돌봄교실 프로그램" --form-string "constraints=슬라이더 등 작은 금속 부품이 있음" \
  http://127.0.0.1:8000/generate
```

**응답 200**

```json
{
  "run_id": "20261124-173134-a1b2",
  "regenerated_from": null,
  "regenerated_types": null,
  "mode": null,
  "seconds": 321,
  "photos": 1,
  "creativity": "balanced",
  "scenes": [
    {
      "type": "변형",
      "title": "쩍 벌어지는 아기 악어 입 인형",
      "use_shift": "의류 부자재 → 무는 이빨을 가진 인형",
      "channel": "숨김·드러냄",
      "made_thing": "아기 악어",
      "child_logic": "의인화",
      "child_says": "선생님, 이 지퍼 물어요! 금니가 뾰족뾰족 난 아기 악어예요!",
      "caption": "지퍼의 금속 이빨을 반쯤 열어 책상 모서리를 덥석 무는 아기 악어 인형 놀이를 하고 있어요.",
      "image_url": "http://127.0.0.1:8000/outputs/20261124-173134/변형.jpg",
      "verified": true,
      "attempts": 1,
      "next_play": "…",
      "check_before_use": ["슬라이더 조작 시 아이 손가락 살이 끼이지 않도록 주의", "…"]
    }
  ],
  "log_url": "http://127.0.0.1:8000/outputs/20261124-173134/result.json"
}
```

| 응답 필드 | 설명 |
|---|---|
| `scenes` | 항상 3개 (탐색·변형·조합 순) |
| `scenes[].image_url` | `null`이면 그 유형은 `MIN_TOTAL` 미달로 장면 없음. 이때 `caption`에 사유 |
| `scenes[].use_shift` | "원래 쓰임 → 새 쓰임" 한 줄 (화면 노출용) |
| `scenes[].channel` | 감각 채널. 세 장면은 항상 서로 다름 |
| `scenes[].child_says` | 아이 시점(②.5)에서 출발한 장면만 값이 있음 |
| `scenes[].verified` | ⑦ 검수 7개 항목 전부 통과 여부 (코드가 재계산) |
| `scenes[].kept_from` | 재생성에서 그대로 둔 장면이면 원래 `run_id` |
| `scenes[].attempts` | 렌더링 시도 횟수 (1~3) |

**오류**

| 코드 | 원인 |
|---|---|
| 400 | 지원하지 않거나 읽을 수 없는 이미지 |
| 404 | 재생성: 없는 `run_id` |
| 409 | 재생성: 저장된 소재 정보·아이디어가 없는 예전 기록 |
| 422 | 필수 항목 누락, 선택지 밖의 재질·형태·물성, 잘못된 유형 등 폼 검증 실패 |
| 502 | 파이프라인 내부 예외. `detail`에 `ExceptionType: message` (예: `ServerError: 504 Gateway Time-out`, `RuntimeError: BAZE 이미지 생성 실패 403`) |

### 4.2 재생성 · 그림만 다시 그리기

| 요청 | 다시 도는 단계 | 실측 |
|---|---|---|
| `POST /regenerate/{run_id}` | ②.5~⑦ (① 분석은 `confirmed_material` 재사용). 저장값이 없는 예전 기록은 ①부터 | 약 4분 |
| `POST /regenerate/{run_id}/{play_type}` | ⑤~⑦. 저장된 `ideas`·`scores`에서 그 유형의 다음 순위 후보 선택, 다 쓰면 ②.5~④부터 | 31~62초 |
| `POST /regenerate/{run_id}/{play_type}?additional_prompt=...` | ②.5~⑦. 추가 조건을 아이 반응 단계에 붙여 후보를 새로 생성 (저장된 후보 재사용 안 함) | 약 4분 |
| `POST /rerender/{run_id}` | ⑤~⑦. 세 장면의 아이디어 그대로 | 약 1~2분 |
| `POST /rerender/{run_id}/{play_type}` | ⑤~⑦. 한 장면만 | 35초 |

요청 본문은 없습니다. 입력·사진·설정은 이전 실행의 `result.json`과 `input_N.jpg`에서 읽고, 결과는 새 `run_id`에 저장합니다. 응답 형식은 `/generate`와 같고 `regenerated_from`, `regenerated_types`, `mode`(`full`·`new_ideas`·`next_candidate`·`rerender`)가 채워집니다.

- 유형별 재생성의 새 장면은 남은 두 장면과 감각 채널이 겹치지 않고, `used_titles`(실행 줄기에서 유형별로 이미 쓴 제목)에 있는 후보는 고르지 않습니다.
- 그대로 둔 장면은 이미지를 새 폴더로 복사하고 `kept_from`을 붙입니다.
- 구현: `app.py`의 `regenerate`, `regenerate_one`, `rerender_run` / `pipeline.py`의 `regenerate_types(saved=…)`, `rerender`, `render_picks`.

### 4.3 `POST /analyze` — ① 단계만

| 필드 | 설명 |
|---|---|
| `photos` | file[] **필수** (현재 엔드포인트는 1장 이상 요구. 파이프라인 함수는 0장 허용) |
| `user_input` | `UserMaterialInput` JSON 문자열 (예: `{"name":"…","original_use":"…","material_type":["플라스틱"]}`) |

응답: `MaterialAnalysis` (`user_provided`, `ai_estimated[confidence, evidence]`, `unverifiable`, `notes`). Spring Boot는 이 응답을 **AI 초안**으로 그대로 저장하고, 사용자 수정본은 별도로 저장합니다.

### 4.4 `POST /scenes` — ③~⑦ 단계 (사용자 확인 후)

| 필드 | 설명 |
|---|---|
| `photos` | file[] 필수 |
| `confirmed` | `ConfirmedMaterial` JSON 문자열 |

응답: `scenes[]`(이미지는 `image_base64`), `ideas`, `scores`. **현재 `creativity`는 받지 않고 기본값 `balanced`로 동작**합니다.

### 4.5 `POST /cases/extract` — ⓪ 관리자용

`case_id`, `record_text`(PDF 텍스트), `team_note`, `photos` → `CaseCard` 초안. 팀 검수 후 `data/case_cards.json`에 수동 추가합니다.

### 4.6 `GET /`, `GET /outputs/*`
테스트 웹 화면과 결과 정적 파일. 운영 배포 시에는 비활성화하거나 인증 뒤에 두세요.

---

## 5. 파이프라인 단계 상세

| 단계 | 함수 | 프롬프트 | 모델 / thinking | 입력 (`contents`) | 출력 스키마 |
|---|---|---|---|---|---|
| ① 분석 | `analyze_material` | `01_analyze.md` | TEXT / low, 사진 있으면 `media_resolution=HIGH` | `<user_input>`, 사진 없으면 `<photos>없음</photos>`, `[소재 사진 n]`+이미지 | `MaterialAnalysis` |
| ② 확인 | `auto_confirm` | — | 코드 | `user_provided` 전부 + `ai_estimated` 중 `confidence != "low"`, `constraints`(분리), `interest` | `ConfirmedMaterial` |
| ②.5 아이 시점 | `imagine_children` | `02_child_voices.md` (`{{N_VOICES}}`) | IDEA / high | `<confirmed_material>`, `<provocation>` | `ChildVoiceSet` |
| ③ 발산 | `ideate` | `03_ideate.md` (`{{N_PER_TYPE}}`, `{{N_TOTAL}}`, `{{MIN_FROM_VOICES}}`) | IDEA / high | `<confirmed_material>`, `<case_library>`(media 제외), `<child_voices>` | `IdeaSet` (12개) |
| ④ 채점 | `score` | `04_select.md` | IDEA / high | `<confirmed_material>`, `<case_library>`(stage 행동만), `<candidates>`(**`from_voice`·`child_logic` 제외 = 블라인드**) | `ScoreSheet` |
| ④ 선택 | `pick_best` | — | 코드 | 통과 조건 필터 → 유형별 상위 4개 → **채널이 서로 다른 조합 중 합계 최대** | `TypePick[3]` |
| ⑤ 브리프 | `write_brief` | `05_brief.md` | TEXT / low | `<selected_scene>`, `<confirmed_material>`, `<reference_images>`, `<child_voice>`, 재시도 시 `<previous_attempt_feedback>` | `ImageBrief` (`material_look`, `scene`, `composition`, `caption_ko`) |
| ⑥ 렌더링 | `load_style` → `build_image_prompt` → `render` | `06_render_template.txt` + `styles/<style>.txt` | IMAGE | 프롬프트 + `input_images`(data URL, 최대 3장) | bytes, mime |
| ⑦ 검수 | `verify` | `07_verify.md` | TEXT / low, `media_resolution=HIGH` | 원본 사진(없으면 `<material>` 설명) + 생성 이미지 + `<brief>` + `<scene_info>`(use_shift, channel, constraints, style) | `Verification` (7개 항목) |

### 공통 호출 규칙 (`call_json`)
- 지시문은 `system_instruction`, 데이터는 `contents`. 데이터는 `block(tag, payload)`로 XML 태그에 감쌈 → 사용자 입력이 지시로 해석되는 것을 방지.
- `response_mime_type="application/json"` + `response_schema=<Pydantic 모델>`. 게이트웨이에서 `parsed`가 비면 텍스트에서 JSON을 직접 파싱.
- **temperature는 지정하지 않음** (Gemini 3 권장: 기본값 1.0 유지). 다양성은 프롬프트 구조로 조절.
- **산술·최종 판정은 코드가 함**: `total_of`, `pick_best`, `Verification.passed` 재계산.

### 선택 로직 (`pick_best`)

```
total = 소재특이성×3 + 상상력×3 + 놀라움×w_surprise + 개방성×1 + 유형적합×2 + 시각화×1 + 주의사항×1 − (사례베끼기 ? 5 : 0)
```

- 제외: `type_fit == 1`, `feasible == False`(특수 장비 필요), `violates_constraint == True`(알려진 제약 위반), 합계 `MIN_TOTAL`(12) 미만
- 유형별 상위 `top_k`(4)개 후보로 최대 64개 조합을 만들고, ① 세 채널이 모두 다른가 ② 채워진 장면 수 ③ 합계 순으로 최선 조합을 고름 (`combo_key`)
- 유형에 후보가 없으면 `idea=None` → 응답의 `image_url=null`
- `imagination`은 이제 "쓰임의 거리"(use_shift 양쪽이 얼마나 먼가)를 뜻함

### 그림체와 배경 (`load_style`)
`prompts/styles/<style>.txt`를 `---`로 나눠 첫째가 `{{OPENING}}`, 둘째가 `{{STYLE}}`, (선택) 셋째가 **FRAMING**입니다. `#` 줄은 주석.
FRAMING은 ⑤ 브리프에 `<framing>` 블록으로 전달되어 구도 기본값보다 우선합니다 (`style_parts`, `write_brief`).

| 그림체 | 인물 | FRAMING |
|---|---|---|
| `clay_real` (기본) | 7~10세 실제 비율(머리 = 키의 1/6), 실제 크기, 손이 소재를 쥔 자세 | 아이가 화면 높이 1/3 이상, 아이 눈높이 카메라, 조합은 사람을 줄이지 말고 구조물 가장자리를 자름 |
| `clay` | small stylized clay child figurines with simple round faces | 없음 (브리프 기본 구도) |
| `sketch` | 7~10세 연필 드로잉 인물 | 없음 |

| 조건 | clay · clay_real | sketch |
|---|---|---|
| 탐색 | `pale lavender backdrop` | 기본 방 |
| 변형 | `soft peach backdrop` | 기본 방 |
| 조합 | `soft butter-yellow backdrop` | 기본 방 |
| 채널이 빛·그림자 | `in a dim room` | `in a dimmed corner lit by a single light source` |

브리프(⑤)는 배경색과 인물 모습을 쓰지 않고 `a child` / `three children`만 씁니다. 인물 모습은 스타일 파일이 정해서 세 장면이 같은 그림체를 유지합니다. 새 그림체는 `styles/`에 파일을 추가하고 `app.py`의 `style: Literal[…]`, 웹 화면 `<select>`, `run_tests.py`의 `choices`에 이름을 넣으면 됩니다.

### 렌더링·검수 루프 (`make_scene`)

```
for attempt in 1..(1 + MAX_RENDER_RETRY):        # 최대 3회
    brief  = write_brief(idea, …, fix_hint, voice)
    prompt = build_image_prompt(brief, n_refs)
    image  = render(prompt, refs)
    v      = verify(refs[0] or None, image, brief, …, material)
    if v.passed: break
    fix_hint = v.fix_hint                         # 영어 긍정형 문장 → 다음 브리프에 반영
```

유형 3개는 `ThreadPoolExecutor(max_workers=3)`로 병렬 실행합니다.

### 사진 유무에 따른 분기

| 지점 | 사진 있음 | 사진 없음 |
|---|---|---|
| `analyze_material` | 이미지 파트 + `media_resolution=HIGH` | `<photos>없음</photos>`, confidence ≤ medium (프롬프트 규칙) |
| `write_brief` | "the first image"로 지칭 | "the main material" + `material_look` |
| `build_image_prompt` | `MATERIAL_FIDELITY` = 참조 이미지 유지 문장 + `material_look` | `MATERIAL_FIDELITY` = `material_look` 묘사 문장 |
| `render` | `input_images` 포함 (편집·합성 모드) | 텍스트만 (생성 모드) |
| `verify` | 원본 사진과 비교 | `ConfirmedMaterial` 설명·`material_look`과 비교 |

### 사례 DB (`select_cases`)
- 사례 50건(`FULL_CONTEXT_LIMIT`) 이하: 전부 프롬프트에 포함
- 초과: 소재 특성 단어와 `properties + transferable_patterns` 겹침 상위 5건 + 관련도 낮은 쪽에서 1건(다양성)
- TODO: 수백 건 규모에서는 임베딩 검색으로 교체

---

## 6. 창의성 설계

"창의적으로"라는 지시만으로는 모델이 소재의 **용도**에서 출발해 쌓기·늘어놓기로 수렴합니다. 아이는 용도를 모르고 오해하고, 몸부터 들이밀고, 규칙과 이야기를 붙입니다. 이 차이를 **구조**로 만듭니다.

| 장치 | 위치 | 원리 |
|---|---|---|
| 역할 전환 | `02_child_voices.md` | 모델을 "기획자"가 아닌 "관찰자"로. 기질이 다른 아이 N명의 첫 반응(`says`, `first_action`, `twist`, `grows_into`)을 기록 |
| 별도 호출 | `imagine_children` | 발산(③)과 섞이면 어른 문장으로 희석되므로 분리 |
| 논리 목록 | `schemas.ChildLogic` (10종) | 의인화, 다른 물건으로 보기, 규모 뒤집기, 몸을 재료로, 규칙·게임, 물리 실험, 수집·분류, 엉뚱한 결합, 이야기·역할, 무너뜨리고 다시. 같은 논리 최대 2회 |
| 출발 강제 | `03_ideate.md` `<child_voices_rules>` | 유형마다 `MIN_FROM_VOICES`개 이상은 아이 기록에서 출발, 교육 목표로 평범화 금지 |
| 놀라움 점수 | `04_select.md` `surprise` | "어른 10명 중 8명이 떠올릴 놀이인가?" 소재와 무관한 공상은 3점 상한 |
| 블라인드 채점 | `score()` | 후보에서 `from_voice`·`child_logic` 제거 → 출처 꼬리표로 점수가 부풀지 않게 |
| 그림 반영 | `05_brief.md` | `<child_voice>`를 넘겨 아이의 논리가 그림에 보이게 |
| 사람의 손잡이 | API `provocation` | 교사의 질문을 ②.5에 전달 (레지오 에밀리아의 provocation) |

`pipeline.CREATIVITY`:

| 모드 | `voices` | `min_from` | `w_surprise` |
|---|---|---|---|
| `safe` | 0 (②.5 생략) | 0 | 0 |
| `balanced` | 4 | 1 | 2 |
| `wild` | 6 | 2 | 4 |

새 모드를 추가하려면 이 딕셔너리에 항목을 넣고, `app.py`의 `creativity: Literal[…]`과 `static/index.html`의 `<select>`, `run_tests.py`의 `choices`에도 추가합니다.

---

### 놀이 장면 프롬프트 가이드(디자인 파트) 반영 내역
디자인 파트의 「열린 설명서 · 놀이 장면 이미지 프롬프트 가이드」에서 아래를 가져왔습니다.

| 가져온 것 | 반영 위치 |
|---|---|
| 감각 채널 표 (물성 → 소리·빛·그림자·찍기·숨김·구조·공동작업) | `_shared_play_types.md` `<channels>`, `Idea.channel` |
| 세 장면에 서로 다른 채널 배정 | `pick_best` 조합 선택 |
| "원래 쓰임 → 새 쓰임" 한 줄과 거리 평가 | `Idea.use_shift`, `Score.imagination` 재정의, 검수 `use_shift_readable` |
| 판단 기준 5개 (소재 교체·쓰임 거리·현장 실현·사례 중복·제약) | `03_ideate.md` `<filters>`, `Score.feasible`, `Score.violates_constraint` |
| 입력 항목 "알려진 제약", "알아보고 싶은 활용" | `UserMaterialInput`, `ConfirmedMaterial` |
| 유형 역할 재정의 (탐색 = 감각 1~2명 / 변형 = 역할 변환 / 조합 = 재료·공간·여러 명) | `_shared_play_types.md` |
| 클레이 미니어처 + 유형별 고정 배경색, 빛·그림자는 dim room | `styles/clay.txt`, `BACKDROPS` |
| 인물 표현 고정 ("small stylized clay child figurines with simple round faces") | `styles/clay.txt` (이후 기본값은 사람을 키운 `styles/clay_real.txt`로 변경) |
| 필요 없는 소품은 언급하지 않기 (부정형 지시 무시 문제) | `05_brief.md` |

가져오지 않은 것: 단일 활동 설계 단계(우리는 아이 시점·발산·블라인드 채점으로 이미 분리), "집·터널은 뻔하다"는 금지(실제 사례가 원단 비밀기지라서 금지 대신 소재 교체 테스트로 거름).

## 7. 데이터 모델 (`schemas.py`)

| 모델 | 쓰이는 곳 | 주요 필드 |
|---|---|---|
| `UserMaterialInput` | ① 입력 | `name`, `original_use`, `material_type[]`, `shape[]`, `size`, `color`, `properties[]`, `interest`, `constraints`. 선택지는 `MaterialKind`·`ShapeKind`·`PropertyKind`. 스키마는 선택 항목(예전 기록 재생성용), 필수 검사는 `/generate`에서 |
| `MaterialAnalysis` | ① 출력 | `user_provided: Feature[]`, `ai_estimated: EstimatedFeature[]`(`confidence`, `evidence`), `unverifiable: UnverifiableItem[]` |
| `ConfirmedMaterial` | ②→③ | `name`, `features: ConfirmedFeature[]`(`origin`: user·ai_confirmed·ai_edited), `unverifiable: str[]`, `constraints: str[]`, `interest` |
| `ChildVoice` | ②.5 | `id`, `child`, `says`, `first_action`, `twist`, `grows_into`, `logic: ChildLogic` |
| `Idea` | ③ | `id`, `type`, `title`, `action_verb`, `space`, `group`, `features_used`, `channel`, `use_shift`, `from_voice`, `child_logic`, `made_thing`, `other_materials`, `scene_description`, `next_play`, `check_before_use`, `inspired_by` |
| `Score` | ④ | `material_specificity`, `imagination`(쓰임의 거리), `surprise`, `openness`, `type_fit`, `visualizability`, `care_noted` (1~5), `feasible`, `violates_constraint`, `case_copy`, `reason`, `improvement` |
| `TypePick` | ④ | `type`, `idea | None`, `total`, `reason` |
| `ImageBrief` | ⑤ | `material_look`(영), `scene`(영), `composition`(영), `caption_ko` |
| `Verification` | ⑦ | `checks[7]`(material_fidelity, scene_match, use_shift_readable, constraint_respected, safe_depiction, no_identifiable_person, no_text_artifacts), `passed`, `fix_hint` |
| `CaseCard` | ⓪ 사례 DB | `material`, `context`, `stages[]`, `transferable_patterns`, `safety_notes`, `media[]` |

**주의**: 스키마는 Gemini `response_schema`로 그대로 넘어갑니다. `dict[str, Any]` 같은 자유 형식 필드는 변환이 불안정하니 쓰지 마세요. 필드를 추가하면 관련 프롬프트에 그 필드를 어떻게 채울지도 함께 적어야 합니다.

---

## 8. 결과 로그 (`outputs/<run_id>/result.json`)

| 키 | 내용 | 품질 분석 용도 |
|---|---|---|
| `input`, `photos`, `creativity`, `provocation`, `style`, `thinking` | 요청 조건 | 실험 조건 비교 |
| `regenerated_from`, `regenerated_types`, `mode`, `used_titles` | 재생성 경로와 이미 쓴 제목 | 재생성 추적 |
| `timings` | 단계별 시작·소요 시간 | 병목 확인 (모니터가 사용) |
| `analysis` | ① AI 초안 | AI 추정 정확도 |
| `confirmed_material` | ② 자동 확인 결과 | 어떤 특성이 다음 단계로 갔나 |
| `child_voices` | ②.5 아이 기록 | 발상이 충분히 엉뚱했나 |
| `ideas` | ③ 후보 12개 | 발산이 충분히 다양했나 |
| `scores` | ④ 점수 + 모드 가중치로 계산한 `total` | 왜 이 장면이 뽑혔나 |
| `scenes[].image_prompt` | ⑥ 실제 이미지 프롬프트 | 그림이 이상할 때 프롬프트 문제인지 확인 |
| `scenes[].verification` | ⑦ 항목별 결과·`fix_hint` | 재시도 원인 |

**품질 문제 역추적 순서**: 그림이 이상하다 → `image_prompt` 확인 → 프롬프트가 맞으면 ⑥(모델) 문제, 틀리면 ⑤ 문제 → 장면 자체가 별로다 → `scores` 확인 → 점수가 잘못됐으면 ④, 후보가 다 별로면 ③·②.5 문제.

---

## 9. 프롬프트 수정 워크플로

프롬프트는 이 서비스에서 **가장 자주 바뀌는 부분**입니다. 코드와 분리되어 있고 매 요청마다 파일에서 읽으므로 서버 재시작 없이 바로 반영됩니다.

### 자리표시자

| 표시 | 채우는 곳 | 값 |
|---|---|---|
| `{{PLAY_TYPES}}` | `load_prompt` (모든 프롬프트) | `_shared_play_types.md` 전체 |
| `{{N_PER_TYPE}}` | `ideate` | `N_PER_TYPE` (4) |
| `{{N_TOTAL}}` | `ideate` | `N_PER_TYPE × 3` |
| `{{MIN_FROM_VOICES}}` | `ideate` | 모드의 `min_from` |
| `{{N_VOICES}}` | `imagine_children` | 모드의 `voices` |
| `{{OPENING}}`, `{{STYLE}}` | `build_image_prompt` | `styles/<style>.txt` (+ `{{BACKDROP}}`) |
| `{{MATERIAL_FIDELITY}}`, `{{SCENE}}`, `{{COMPOSITION}}` | `build_image_prompt` | 브리프 + 사진 유무 분기 문장 |

### 어디를 고치면 무엇이 바뀌나

| 바꾸고 싶은 것 | 파일 |
|---|---|
| 놀이 유형 정의, 서비스 전체 원칙 | `_shared_play_types.md` (모든 단계에 반영) |
| 아이디어의 방향·규모·금지 사항 | `03_ideate.md` |
| 아이다운 발상의 종류·강도 | `02_child_voices.md`, `schemas.ChildLogic` |
| 어떤 아이디어가 뽑히는가 | `04_select.md` 루브릭 + `pipeline.total_of` 가중치 |
| 그림 구도·등장인물·배경 | `05_brief.md` |
| 그림체, 배경색 | `styles/*.txt`, `pipeline.BACKDROPS`, `DIM_CHANNELS` |
| 소재 유지 규칙 | `06_render_template.txt`, `build_image_prompt` |
| 감각 채널 목록 | `_shared_play_types.md` `<channels>` + `schemas.Channel` (둘을 함께 수정) |
| 검수 기준 (안전 등) | `07_verify.md` |

### 권장 절차
1. 브랜치를 만들고 프롬프트 수정
2. 같은 소재로 비교: `.venv/bin/python run_tests.py` (결과는 `outputs/test_summary.json`에 누적)
3. 수정 전후 `result.json`의 `scores`, `image_prompt`, 그림을 비교
4. 커밋 메시지에 **무엇을, 왜** 바꿨는지와 비교 결과 요약 (예: `05_brief: 아이 나이 7~10세 명시 — 유아처럼 그려지던 문제`)

### 프롬프트 작성 규칙 (현재 코드가 전제하는 것)
- 데이터는 XML 태그 이름으로 지칭 (`confirmed_material`, `child_voices` 등). 태그 이름을 바꾸면 `pipeline.py`의 `block()` 호출도 같이 바꿀 것
- 이미지 프롬프트(⑤⑥)는 영어, 나머지 출력은 한국어
- 이미지 프롬프트는 부정형("no X") 대신 긍정형으로 원하는 것을 묘사
- 안전·물성은 AI가 판정하지 않는다는 원칙 유지 (`unverifiable`, `check_before_use`)

---

## 10. 테스트

| 도구 | 용도 |
|---|---|
| `check_baze.py` | 게이트웨이 연결, 모델 목록, 구조화 출력 |
| `run_tests.py` | `test_materials/*`(입력폼 형식 `material.json`)를 `/generate`로 일괄 실행. 옵션: 폴더 필터, `--no-photo`, `--creativity`, `--provocation`, `--style`, `--url` |
| Swagger `/docs` | 개별 요청 수동 테스트 |
| `static/index.html` | 비개발자용 화면 테스트 |

자동화된 단위 테스트는 아직 없습니다. 모델 호출을 목(mock)으로 바꿔 `pick_best`, `total_of`, `auto_confirm`, `build_image_prompt` 분기를 검증하는 테스트부터 추가하는 것을 권장합니다.

---

## 11. 호출 수·시간·비용 감각 (요청 1건)

| 단계 | 호출 수 | 모델 |
|---|---|---|
| ① | 1 | Flash (이미지 입력 시 고해상도 토큰) |
| ②.5 | 0~1 | Flash |
| ③ | 1 | Flash |
| ④ | 1 | Flash |
| ⑤⑦ | 3 × (1~3) × 2 | Flash |
| ⑥ | 3 × (1~3) | Nano Banana |

재시도가 없으면 Flash 9~10회 + 이미지 3장. 실측 소요 시간: safe ≈ 4분, balanced 5~7분, wild(사진 없음) ≈ 7분.

---

## 12. Spring Boot 연동

### 원스텝 흐름 (현재 기획)
```
[프론트] 소재 등록 → [Spring] POST /generate (multipart, timeout ≥ 10분)
                   → 응답의 image_url을 내려받아 자체 스토리지에 저장
                   → scenes 메타데이터 + result.json을 DB에 저장
```

### 확인 단계가 있는 흐름 (기존 설계, 선택)
```
POST /analyze → AI 초안 저장 → 사용자 수정 → ConfirmedMaterial 생성 → POST /scenes
```

### 저장 권장
| 데이터 | 이유 |
|---|---|
| `result.json` 전체 | 품질 평가·프롬프트 개선의 근거 |
| `analysis`(AI 초안)과 사용자 수정본을 분리 | AI 추정 수정률 측정 |
| 실행 당시 프롬프트 버전(Git 커밋 ID) | 어떤 프롬프트로 나온 결과인지 추적 (현재 미구현) |

---

## 13. 배포 시 고려 사항 / 알려진 한계

| 항목 | 현재 | 운영 권장 |
|---|---|---|
| 요청 방식 | 동기, 3~7분 | **작업 큐**로 전환: `POST /jobs` → `job_id` 즉시 반환, `GET /jobs/{id}`로 상태·결과 조회 (Celery/RQ, 또는 Cloud Tasks) |
| 결과 저장 | 로컬 `outputs/` | 오브젝트 스토리지(S3, GCS)에 저장하고 서명 URL 반환 |
| 인증 | 없음 | Spring Boot만 호출하도록 내부망 + API 키 헤더 |
| 동시성 | 요청당 스레드 1개 + 렌더링 3개 | uvicorn 워커 수와 BAZE 요율 제한에 맞춰 큐 동시성 제한 |
| 테스트 화면·`/outputs` | 공개 | 운영에서는 비활성화 |
| `/analyze` | 사진 1장 이상 필수 | 사진 없는 흐름이 필요하면 `File(default=[])`로 변경 |
| `/scenes` | `creativity` 미지원 | 폼 필드 추가 후 `generate_scenes`에 전달 |
| `MIN_TOTAL` | 12 (가중치가 늘어 사실상 항상 통과) | 실측 점수 분포를 보고 재조정 |
| 재현성 | 매번 다른 결과 | 실험 비교 시 같은 입력으로 여러 번 돌려 분포로 판단 |
| 데이터 전송 | 사진·텍스트가 BAZE → Google로 전송 | 자원랩과 합의한 활용 범위(AI 학습 목적) 확인. 사례 DB의 아동 사진은 렌더링 참조로 절대 넣지 않음 (`render` 주석 참고) |

---

## 14. 문제 해결

| 증상 | 원인 | 조치 |
|---|---|---|
| `KeyError: 'BAZE_API_KEY'` | `.env` 없음 | `cp .env.example .env` 후 키 입력 |
| 401 | 키 오류 | 키 확인, 다른 BAZE 배포의 키인지 확인 |
| 403 | 조직 미허용 모델 | `check_baze.py`의 목록에서 모델 선택 |
| 502 + `504 Gateway Time-out` | 무거운 모델 + thinking high | `IDEA_MODEL` 비우기 (Flash 사용) |
| `구조화 출력 파싱 실패` | 모델이 스키마 밖 JSON 반환 | 해당 프롬프트의 출력 규칙 점검, 스키마 필드 설명 보강 |
| `BAZE 이미지 생성 실패 400` | 참조 이미지가 data URL이 아님 / 25MB 초과 | 사진 축소, `to_data_url` 확인 |
| `address already in use` | 같은 포트에 서버가 이미 있음 | `lsof -ti tcp:8000 \| xargs kill` 또는 다른 포트 |
| 프롬프트 수정이 안 보임 | 다른 포트의 예전 서버에 요청 중 | 요청 URL의 포트 확인 |
