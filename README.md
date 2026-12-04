# 자원도감 AI

![생성 예시: 종이관](docs/images/example.jpg)

기업에서 나온 잔여 소재의 사진과 정보를 입력하면, 아이들이 그 소재로 노는 장면 이미지 3장을 생성하는 FastAPI 서버.

```
Input   소재 사진 0~5장 + 소재 정보 폼
Output  놀이 장면 3개 (탐색 / 변형 / 조합). 장면마다 제목, 설명, 이미지
```

위 이미지는 종이관을 입력했을 때의 결과입니다 (왼쪽부터 탐색 · 변형 · 조합).

| 유형 | 정의 | 위 이미지 |
|---|---|---|
| **탐색** | 소재 자체의 성질(소리, 빛, 촉감 등)을 직접 느껴 보는 놀이 | 긴 종이관 한쪽에 대고 말하고, 반대쪽에서 귀를 대고 울리는 소리를 듣는다 (소리) |
| **변형** | 소재를 원래 용도와 다른 도구로 바꿔 쓰는 놀이 | 종이관에 끈을 감고 물감을 묻혀 굴리는 롤러 도장으로 써서 줄무늬를 찍는다 (흔적·찍기) |
| **조합** | 소재 여러 개를 이어 여럿이 함께 큰 구조물을 만드는 놀이 | 종이관을 돔에 꽂아 손전등을 비추면 안쪽 바닥에 색 빛이 겹쳐 비친다 (빛) |

- Models: 텍스트 `gemini-3.8-flash`, 이미지 `gemini-nano-banana-2.1` (BAZE API Gateway 경유)
- Stack: Python 3.10+, FastAPI, Pydantic v2, google-genai, httpx, Pillow
- Storage: DB 없음. 실행마다 `outputs/<run_id>/`에 이미지와 `result.json` 저장

---

## How it works

```
Client ─▶ app.py ─▶ pipeline.py ─▶ BAZE Gateway ─▶ Gemini (text / image)
             └─▶ outputs/<run_id>/ ◀─ monitor/
```

`POST /generate` 한 번의 처리 순서입니다. LLM은 판단만 하고, 점수 합산과 선택은 코드가 합니다.

| # | 단계 | 함수 | 하는 일 |
|---|---|---|---|
| 1 | 소재 분석 | `analyze_material`, `auto_confirm` | 사진 + 폼 → 소재 속성 정리. 폼 값은 그대로, 사진에서만 보이는 정보는 AI 추정으로 보완 |
| 2 | 아이 반응 | `imagine_children` | 성향이 다른 가상의 아이 4명의 첫 반응 생성 (아이디어 재료) |
| 3 | 아이디어 | `ideate` | 유형별 4개, 총 12개 후보 |
| 4 | 채점 | `score` | 후보별 항목 점수 (1~5) |
| 5 | 선택 | `pick_best` | 유형별 1개. 세 장면의 감각 채널은 서로 다르게, 제약 위반·저득점 후보 제외 |
| 6 | 이미지 | `write_brief` → `render` → `verify` | 지시문 작성 → 원본 사진 참조해 생성 → 원본과 비교 검수. 실패 시 최대 2회 재시도. 유형 3개 병렬 |

- **감각 채널**: 장면이 주로 쓰는 감각 축 9종 (`소리`, `빛`, `그림자`, `흔적·찍기`, `숨김·드러냄`, `몸·움직임`, `공간 만들기`, `이어 만드는 구조`, `대형 공동작업`)
- **쓰임 전환** (`use_shift`): `원래 쓰임 → 새 쓰임` (예: `여닫는 잠금 부품 → 단추 삼키는 악어 턱`)
- 재생성 API는 저장된 중간 결과를 재사용해 필요한 단계만 다시 실행합니다.

---

## Getting Started

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
cp .env.example .env    # BAZE_API_KEY 입력
```

```bash
.venv/bin/uvicorn app:app --port 8000
```

- http://localhost:8000: 테스트 UI
- http://localhost:8000/docs: Swagger UI
- 게이트웨이 연결 확인: `.venv/bin/python check_baze.py`

---

## API

| Method | Path | 설명 |
|---|---|---|
| `POST` | `/generate` | 장면 3개 생성 |
| `POST` | `/regenerate/{run_id}` | 소재 분석만 재사용, 3개 모두 새 아이디어로 |
| `POST` | `/regenerate/{run_id}/{play_type}` | 1개만 다음 후보로 교체 |
| `POST` | `/rerender/{run_id}` | 아이디어 유지, 이미지 3장 재생성 |
| `POST` | `/rerender/{run_id}/{play_type}` | 아이디어 유지, 이미지 1장 재생성 |
| `POST` | `/analyze`, `/scenes`, `/cases/extract` | 단계별 호출용 ([DEVELOPER_GUIDE](docs/DEVELOPER_GUIDE.md#4-api-명세)) |

`play_type`은 `탐색` · `변형` · `조합`. 재생성 계열은 요청 바디가 없고, 결과는 새 `run_id`로 저장됩니다(원본 유지).

### `POST /generate`

```bash
curl -X POST http://localhost:8000/generate \
  -F photos=@photo.jpg \
  -F name=지퍼 -F original_use="의류 부자재" \
  -F material_type=플라스틱 -F material_type=섬유·원단 \
  -F shape=실·끈형 -F size="길이 약 20cm" -F color="여러 색" \
  -F properties="잘 휘어져요" -F properties="서로 끼울 수 있어요" \
  -F interest="유아 놀이 프로그램" -F constraints="삼킴 주의"
```

| Field | 필수 | 값 |
|---|---|---|
| `photos` | | 0~5장 (jpeg, png, webp, heic) |
| `name`, `original_use`, `size`, `color`, `interest` | ✓ | 문자열 |
| `constraints` | ✓ | 주의사항, 없으면 `없음` |
| `material_type` | ✓ | `종이·판지` `플라스틱` `섬유·원단` `목재` `금속` `고무` `유리` `스펀지·폼` `복합소재` `기타` `모름` |
| `shape` | ✓ | `판·판재형` `시트·원단형` `원통·관형` `블록형` `조각형` `실·끈형` `비정형` `기타` `모름` |
| `properties` | ✓ | `잘 휘어져요` `잘 늘어나요` `단단해요` `부드러워요` `가벼워요` `속이 비어있어요` `서로 끼울 수 있어요` `쌓을 수 있어요` `빛이 통과해요` `거칠거칠해요` `기타` `모름` |
| `creativity` | | `safe` · `balanced`(기본) · `wild` |
| `style` | | `clay_real`(기본) · `clay` · `sketch` |
| `provocation` | | 아이 반응 단계에 넣을 교사 질문 |

배열 필드는 같은 키를 반복해 보냅니다. `모름`은 사진을 보고 AI가 추정합니다.

### Response

```json
{
  "run_id": "20261204-052400-5784",
  "mode": "full",
  "scenes": [
    {
      "type": "변형",
      "channel": "숨김·드러냄",
      "title": "뻐끔거리는 지퍼 악어 입",
      "use_shift": "여닫는 잠금 부품 → 단추 삼키는 악어 턱",
      "caption": "지퍼를 둥글게 오므려 만든 악어 입속으로 노란 단추를 쏙 집어넣어요.",
      "image_url": "http://localhost:8000/outputs/20261204-052400-5784/변형.png",
      "verified": true
    }
  ],
  "log_url": "http://localhost:8000/outputs/20261204-052400-5784/result.json"
}
```

- `mode`: `full` · `new_ideas` · `next_candidate` · `rerender`
- 재생성 응답에는 `regenerated_from`, `regenerated_types`, 유지된 장면의 `kept_from`이 추가됩니다.

| Status | 원인 |
|---|---|
| `400` | 열 수 없는 이미지 |
| `404` | 없는 `run_id` |
| `409` | 재생성에 필요한 중간 결과가 없는 예전 기록 |
| `422` | 필수 필드 누락, 허용되지 않은 값 |
| `502` | 파이프라인 내부 오류 (게이트웨이 타임아웃 등) |

---

## Configuration

| Variable | Default | 설명 |
|---|---|---|
| `BAZE_API_KEY` | **required** | 게이트웨이 키 |
| `TEXT_MODEL` | `gemini-3.8-flash` | 텍스트 모델 |
| `IDEA_MODEL` | `TEXT_MODEL` | 3·4단계만 다른 모델로 |
| `IMAGE_MODEL` | `gemini-nano-banana-2.1` | 이미지 모델 |
| `IMAGE_SIZE` / `IMAGE_ASPECT` | `1K` / `4:3` | 이미지 해상도·비율 |
| `IMAGE_STYLE` | `clay_real` | 기본 그림체 (`prompts/styles/`) |
| `THINKING_VOICES` / `THINKING_IDEATE` / `THINKING_SCORE` | `high` | 2·3·4단계 thinking level |
| `FORCE_CHANNELS` | (없음) | 유형별 채널 고정. 예: `조합:빛` |

---

## Development

```bash
.venv/bin/python run_tests.py 03    # test_materials/ 소재 일괄 실행 (인자 없으면 전체)
```

```bash
.venv/bin/uvicorn monitor.app:app --port 8001    # 실행 기록 대시보드
```

- 결과는 `outputs/<run_id>/`에 `탐색.png`, `변형.png`, `조합.png`, `result.json`(모든 단계 중간 결과·소요 시간)으로 남습니다.
- 결과가 이상하면 `result.json`을 `scenes[].verification` → `image_prompt` → `scores` → `ideas` → `analysis` 순으로 거슬러 봅니다.
- `prompts/`는 요청마다 다시 읽으므로 수정 후 재시작이 필요 없습니다.

---

## Project Structure

```
app.py            API 엔드포인트, 입력 검증, 결과 저장
pipeline.py       단계별 LLM 호출, 후보 선택, 이미지 생성·검수
schemas.py        입출력 스키마
prompts/          단계별 프롬프트, 이미지 템플릿, 그림체
data/             사례 DB (case_cards.json)
static/           테스트 UI
monitor/          모니터 서버
test_materials/   테스트 소재 6종
docs/             USER_GUIDE · DEVELOPER_GUIDE · PROMPT_DESIGN
```
