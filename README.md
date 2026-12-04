# 자원도감 AI 파이프라인: 프롬프트와 입력 가이드

기업의 남는 소재를 입력하면 아이들의 놀이 장면 이미지 3장(탐색·변형·조합)을 만드는 AI 서버입니다.

| 문서 | 대상 |
|---|---|
| [사용자 가이드](docs/USER_GUIDE.md) | 화면·테스트 스크립트로 결과를 확인하는 기획자·디자이너·교사·기업 담당자 |
| [개발자 가이드](docs/DEVELOPER_GUIDE.md) | 서버 실행, API 명세, 파이프라인 구조, 프롬프트 수정, 배포 |
| 이 문서 | 단계별 프롬프트 입력 원칙 (프롬프트 설계 근거) |

## 최근 변경 (2026-12-04)

기존 커밋 `38adc7a` 위에 아래 커밋이 추가되었습니다.

1. `8a0a470` 같은 입력으로 다시 만들기(`POST /regenerate/{run_id}`) 추가. 이전 실행에 저장된 입력값·사진으로 모델 전체를 처음부터 다시 돌려 새 폴더에 저장합니다. 같은 초에 끝난 요청끼리 저장 폴더 이름(`run_id`)이 겹쳐 500 오류가 나던 문제도 수정했습니다.
2. `134de50` 생성 모니터 추가 (소요 시간, 단계별 평균 시간, 소재별 최신 결과).
3. `04b4c68` 생성 모니터를 메인 서버에서 분리해 별도 서버(`monitor/`)로 옮기고, 아래에 실행 방법을 추가했습니다.
4. `585456b` 조합 장면의 감각 채널을 '빛'으로 고정 (`FORCE_CHANNELS`).
5. `ac83b78` 유형별 재생성(`POST /regenerate/{run_id}/{play_type}`) 추가.
6. `/generate` 입력을 소재 입력 화면(소재 이름·기존 쓰임·재질·형태·크기 및 두께·색상·물성 및 특징·알아보고 싶은 활용·기타 특이사항 및 제약)과 같게 맞추고, 테스트 화면에 재질·형태·물성 선택 칩과 장면별 다시 만들기 버튼을 추가.

받아서 실행할 때는 두 서버를 따로 켭니다. 8000번이 메인 AI 서버(입력 → 출력), 8001번이 모니터 화면입니다.

```bash
git pull origin main
```

```bash
.venv/bin/uvicorn app:app --port 8000
```

```bash
.venv/bin/uvicorn monitor.app:app --port 8001
```

### 생성 · 재생성 API (Swagger `/docs`의 "생성" 묶음)

| 요청 | 하는 일 | 다시 도는 단계 | 소요 |
|---|---|---|---|
| `POST /generate` | 소재 입력 화면 값 → 장면 3장(탐색·변형·조합) 생성 | ①~⑦ 전부 | 4~5분 |
| `POST /regenerate/{run_id}` | 재생성(전체). 세 장면을 새 아이디어로 | ②.5~⑦ (① 분석은 저장된 결과 재사용) | 4분 |
| `POST /regenerate/{run_id}/{play_type}` | 재생성(유형별). 한 장면만 다른 아이디어로, 나머지 두 장은 그대로 | ⑤~⑦ (저장된 후보 12개에서 다음 순위 후보 사용. 다 쓰면 ②.5~④부터) | 1~2분 |
| `POST /rerender/{run_id}` | 그림만 다시(전체). 세 장면의 아이디어는 그대로, 이미지만 새로 | ⑤~⑦ | 1~2분 |
| `POST /rerender/{run_id}/{play_type}` | 그림만 다시(유형별). 한 장면의 이미지만 새로 | ⑤~⑦ | 1~2분 |

`play_type`은 `탐색`·`변형`·`조합`. 유형별 재생성의 새 장면은 남은 두 장면과 감각 채널이 겹치지 않고, 같은 실행 줄기에서 이미 쓴 제목(`result.json`의 `used_titles`)은 다시 고르지 않는다. 응답의 `mode`로 실제로 어떤 경로를 탔는지 알 수 있다 (`full` / `new_ideas` / `next_candidate` / `rerender`).

업로드 사진은 서버에서 한 번 정규화한다: EXIF 방향 보정 → 긴 변 2000px 이하 → JPEG (HEIC 포함, `pillow-heif`). 파이프라인·저장 파일(`input_N.jpg`)·재생성 입력이 모두 같은 JPEG를 쓴다. 모든 모델 호출 엔드포인트(`/analyze`, `/scenes`, `/cases/extract` 포함)는 스레드 풀에서 실행되어 다른 요청을 막지 않는다.

`/generate` 입력은 소재 입력 화면과 같고 모두 필수다. 재질·형태·물성은 같은 키를 여러 번 보내 복수 선택한다.

| 폼 필드 | 화면 이름 | 값 |
|---|---|---|
| `photos` | 1. 사진 등록 | 사진 0~5장 |
| `name` | 소재 이름 | 예) 종이관 |
| `original_use` | 기존 쓰임 | 예) 원단을 감는 데 사용했어요 |
| `material_type` | 재질 (복수) | 종이·판지, 플라스틱, 섬유·원단, 목재, 금속, 고무, 유리, 스펀지·폼, 복합소재, 기타, 모름 |
| `shape` | 형태 (복수) | 판·판재형, 시트·원단형, 원통·관형, 블록형, 조각형, 실·끈형, 비정형, 기타, 모름 |
| `size` | 크기 및 두께 | 예) 지름 약 8cm, 길이 30~60cm, 두께 약 3mm |
| `color` | 색상 | 예) 갈색 |
| `properties` | 물성 및 특징 (복수) | 잘 휘어져요, 잘 늘어나요, 단단해요, 부드러워요, 가벼워요, 속이 비어있어요, 서로 끼울 수 있어요, 쌓을 수 있어요, 빛이 통과해요, 거칠거칠해요, 기타, 모름 |
| `interest` | 알아보고 싶은 활용 | 예) 유아 놀이 프로그램 |
| `constraints` | 기타 특이사항 및 제약 | 예) 자르면 가루가 날림. 없으면 `없음` |
| `creativity`, `style`, `provocation` | (화면 없음, 고급) | 기본값 `balanced`, `clay_real`, 없음 |

"모름"은 분석 단계에서 사진으로 추정하고, 고른 물성은 사용자가 확인한 사실로 취급한다. 선택지 밖의 값은 422로 거절한다.

```bash
curl -X POST http://localhost:8000/generate -F photos=@photo.jpg -F name=지퍼 -F original_use="의류 부자재" -F material_type=플라스틱 -F material_type=섬유·원단 -F shape=실·끈형 -F size="길이 약 20cm" -F color="여러 색" -F properties="잘 휘어져요" -F properties="서로 끼울 수 있어요" -F interest="유아 놀이 프로그램" -F constraints="슬라이더가 작아 삼킴 주의"
```

```bash
curl -X POST http://localhost:8000/regenerate/<run_id>
```

```bash
curl -X POST http://localhost:8000/regenerate/<run_id>/탐색
```

```bash
curl -X POST http://localhost:8000/rerender/<run_id>/탐색
```

재생성은 모두 결과를 새 `run_id` 폴더에 저장하고 원래 결과는 남긴다. 응답의 `regenerated_from`에 원래 `run_id`가, 유형별 재생성은 `regenerated_types`에 다시 만든 유형이, 유지된 장면에는 `kept_from`이 들어간다.

조합 장면은 감각 채널을 '빛'으로 고정한다(`FORCE_CHANNELS`, 기본 `조합:빛`). 끄려면 `FORCE_CHANNELS=""`.

빠른 시작:

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
cp .env.example .env
```

```bash
.venv/bin/uvicorn app:app --port 8000
```

`.env`에 BAZE 키를 넣은 뒤 서버를 켜고 http://localhost:8000 (화면) 또는 http://localhost:8000/docs (API)를 엽니다.

생성 모니터는 메인 서버와 별도로 띄웁니다. 메인 서버가 `outputs/`에 저장한 실행 기록을 읽기만 하고, 15초마다 새 실행을 자동으로 반영합니다.

```bash
.venv/bin/uvicorn monitor.app:app --port 8001
```

http://localhost:8001 에서 소요 시간, 단계별 평균 시간, 소재별 최신 결과를 봅니다. `outputs` 위치가 다르면 `OUTPUTS_DIR` 환경 변수로 지정합니다.

```
jawon-ai/
├── prompts/
│   ├── _shared_play_types.md   # 탐색·변형·조합 정의 + 원칙 (모든 단계에 자동 삽입)
│   ├── 00_case_extract.md      # ⓪ 사례 자료 → 사례 카드
│   ├── 01_analyze.md           # ① 소재 사진 → 놀이 가능 성질 (3그룹)
│   ├── 02_child_voices.md      # ②.5 아이 시점 발산 (creativity ≠ safe)
│   ├── 03_ideate.md            # ③ 아이디어 발산 (유형별 4개)
│   ├── 04_select.md            # ④ 채점 루브릭
│   ├── 05_brief.md             # ⑤ 이미지 프롬프트 가변 부분 작성 (영문)
│   ├── 06_render_template.txt  # ⑥ Nano Banana 2 고정 템플릿
│   └── 07_verify.md            # ⑦ 생성 이미지 검수
├── schemas.py                  # 단계별 입출력 스키마 (Pydantic → Gemini 구조화 출력)
├── pipeline.py                 # 단계별 호출 함수 + 전체 흐름
├── app.py                      # FastAPI 엔드포인트 (Spring Boot가 호출)
├── monitor/                    # 생성 모니터 (별도 서버, outputs/ 읽기 전용)
└── data/case_cards.json        # 사례 DB 시드 (PDF 사례 ZA-001 변환본)
```

---

## 입력의 공통 원칙 (모든 단계)

| 원칙 | 하는 방법 | 이유 |
|---|---|---|
| **지시문과 데이터를 분리** | 프롬프트 파일 → `system_instruction`, 사진·JSON·사용자 입력 → `contents` | 사용자가 입력란에 쓴 문장이 지시로 해석되는 것을 막음 |
| **데이터는 XML 태그로 감싸기** | `<confirmed_material>…</confirmed_material>` (`pipeline.block()`) | 어떤 데이터가 무엇인지 모델이 헷갈리지 않음. 프롬프트가 태그 이름으로 데이터를 지칭함 |
| **이미지 앞에 라벨 텍스트** | `"[소재 사진 1]"` → 이미지 → `"[소재 사진 2]"` → 이미지 | 여러 장일 때 모델이 사진을 번호로 구분하고 근거(evidence)에 인용할 수 있음 |
| **contents 마지막 줄은 짧은 실행 지시** | `"위 소재의 놀이 가능 성질을 세 그룹으로 정리하라."` | 긴 데이터 뒤에 할 일을 다시 상기시킴 |
| **출력은 스키마로 강제** | `response_mime_type="application/json"` + `response_schema=<Pydantic 모델>` | 백엔드가 파싱 실패 없이 저장. Nano Banana 2는 구조화 출력을 지원하지 않으므로 JSON이 필요한 일은 모두 Flash가 맡음 |
| **temperature는 건드리지 않음** | 기본값 1.0 유지. 창의성은 프롬프트 구조(발산→선별)로 조절 | Gemini 3 가이드가 기본값 유지를 강하게 권장 |
| **계산과 최종 판정은 코드가** | ④ 합계·선택, ⑦ 종합 pass 여부는 `pipeline.py`가 계산 | 모델의 산술·자기판정 오류를 제거 |

`{{PLAY_TYPES}}`, `{{N_PER_TYPE}}` 같은 자리표시자는 `load_prompt()`가 채운다. 유형 정의를 바꿀 때는 `_shared_play_types.md` 한 곳만 고치면 모든 단계에 반영된다.

---

## ⓪ 사례 추출 — 자원랩 자료를 사례 DB로

**언제**: 자원랩에서 새 사례 자료를 받을 때 (관리자 작업, 서비스 사용자와 무관)

| 입력 위치 | 내용 | 비고 |
|---|---|---|
| system | `00_case_extract.md` | |
| contents ① | `<case_id>ZA-002</case_id>` | 팀이 부여 |
| contents ② | `<teacher_record>` PDF 본문 텍스트 | **pdfminer.six로 추출**. 이번 PDF는 한글 폰트가 임베드되지 않아 pypdf·pdftotext로는 글자가 깨짐 |
| contents ③ | `<team_note>` 팀 메모 | 사진만 있는 자료라면 **필수**: 연령, 장소, 놀이가 시작된 계기 한두 줄 |
| contents ④ | `"[사진 1] 파일명: xxx.jpg"` + 이미지 (반복) | 아동 사진도 여기서는 분석용으로 사용 가능 |
| 설정 | `thinking_level="high"`, 출력 `CaseCard` | |

```bash
# PDF 텍스트 추출 (한글 CID 폰트 대응)
python -c "from pdfminer.high_level import extract_text; print(extract_text('case.pdf'))" > case.txt
```

**그다음 반드시 팀이 검수**한다. 확인할 것: stage별 유형 태그, `transferable_patterns`에 소재 이름이 빠졌는지, `safety_notes`. 검수가 끝난 카드만 `data/case_cards.json`(운영 시 MySQL JSON 컬럼)에 넣는다.

**사진만 있는 자료를 넣는 예** (이번에 받은 결과물 사진들):
```
case_id: PH-007
team_note: "8~10세, 돌봄센터. 배관 연결부품을 쌓다가 종이관을 팔다리로 붙여 인형을 만들고,
            코르크에 얼굴을 그려 책상 모서리에 앉혀 놓음. 글루건은 교사가 함께 사용."
photos: [인형 사진]
```
→ `source: "photo_only"`, stage 1~2개짜리 가벼운 카드가 나온다. 같은 소재(배관 부품, 시계, 종이관, 파티클보드 자투리 등)의 사진은 case_id 접두어를 맞춰 두면 나중에 소재별로 모아 보기 쉽다.

---

## ① 소재 분석 — `POST /analyze`

| 입력 위치 | 내용 | 비고 |
|---|---|---|
| system | `01_analyze.md` | |
| contents ① | `<user_input>{"name": "...", "size": "...", ...}</user_input>` | 사용자가 아무것도 안 넣었으면 `입력 없음` |
| contents ② | `"[소재 사진 1]"` + 이미지 … 최대 5장 | **소재가 가장 잘 보이는 사진을 1번으로** 정렬해 보내기 (프론트에서) |
| contents ③ | `"위 소재의 놀이 가능 성질을 세 그룹으로 정리하라."` | |
| 설정 | `thinking_level="low"`, `media_resolution=HIGH`, 출력 `MaterialAnalysis` | 질감·두께를 읽어야 하므로 이미지 해상도는 높게, 추론은 가볍게 |

Spring → FastAPI 호출 형태:
```
POST /analyze  (multipart/form-data)
  photos:     파일 1~5개
  user_input: '{"name":"PVC 배관 연결부품","original_use":"배관 연결","material_type":["플라스틱"],"shape":["원통·관형"],"properties":["단단해요","서로 끼울 수 있어요"]}'
```

**저장**: 응답 전체를 `material_analysis_ai`(AI 초안)로 저장한다. 사용자 수정본과 섞지 않는다. 나중에 "AI가 얼마나 틀렸나"를 측정하는 데이터가 된다.

---

## ② 사용자 확인 — 프롬프트 없음

프론트 화면에서 세 그룹을 보여준다.
- `user_provided`는 그대로 표시
- `ai_estimated`는 항목마다 [맞아요 / 수정 / 삭제] (confidence가 low인 항목은 기본 해제 상태로 두는 것을 권장)
- `unverifiable`은 수정 불가, "실물 확인 필요" 배지

백엔드가 결과를 `ConfirmedMaterial`로 만든다:
```json
{
  "name": "PVC 배관 연결부품",
  "features": [
    {"label": "원통형, 속이 빔", "detail": "지름 약 3cm, 길이 4cm", "origin": "ai_confirmed"},
    {"label": "나사산으로 서로 끼워짐", "detail": "두 개를 돌려 연결 가능", "origin": "ai_confirmed"},
    {"label": "흰색 단색", "detail": "표면에 세로 홈", "origin": "ai_edited"},
    {"label": "약 500개", "detail": "같은 모양 반복", "origin": "user"}
  ],
  "unverifiable": ["강도", "표면 코팅", "위생 상태"]
}
```
`origin`을 남기는 이유: ③에서 사용자가 확인한 특성만 근거로 쓰게 하고, 나중에 AI 추정의 수정률을 계산하기 위해서다.

---

## ③~⑦ 장면 생성 — `POST /scenes`

```
POST /scenes  (multipart/form-data)
  photos:    ①에서 쓴 같은 사진들 (1번이 대표 사진)
  confirmed: ConfirmedMaterial JSON 문자열
```
내부에서 아래 다섯 단계가 순서대로 돈다.

### ③ 발산 (`ideate`)

| 입력 위치 | 내용 |
|---|---|
| system | `03_ideate.md` (`{{N_PER_TYPE}}` = 4) |
| contents ① | `<confirmed_material>` ConfirmedMaterial JSON |
| contents ② | `<case_library>` 사례 카드 배열 (`media` 필드 제외) |
| contents ③ | `"탐색, 변형, 조합 유형마다 정확히 4개씩, 총 12개의 아이디어를 만들어라."` |
| 설정 | `thinking_level="high"`, 출력 `IdeaSet` |

**사례 DB를 넣는 방법**
- 사례 50건 이하: **전부** 넣는다. Flash 컨텍스트로 충분하고 검색 오류가 없다.
- 50건 초과: `select_cases()`가 소재 특성과 `properties + transferable_patterns`의 겹침으로 상위 5건을 고르고, **관련도 낮은 사례 1건을 섞는다** (뻔한 연결을 깨는 다양성 장치). 수백 건이 되면 임베딩 검색으로 교체.
- 사례의 `media`(사진 파일 정보)는 넣지 않는다. 텍스트 패턴만 전달한다.

### ④ 채점 + 선택 (`score` → `pick_best`)

| 입력 위치 | 내용 |
|---|---|
| system | `04_select.md` |
| contents ① | `<confirmed_material>` |
| contents ② | `<case_library>` 사례별 `case_id`와 stage 행동만 (베끼기 판정용, 가볍게) |
| contents ③ | `<candidates>` ③의 아이디어 12개 |
| 설정 | `thinking_level="high"`, 출력 `ScoreSheet` |

③과 **다른 호출**로 분리하는 것이 핵심이다. 같은 호출에서 만들고 평가하면 자기 아이디어를 후하게 본다. 프롬프트에도 "너는 이 아이디어를 만들지 않았다"를 명시했다.

모델은 항목 점수와 근거만 매기고, `pick_best()`가 코드로 합계를 계산해 유형별 최고점을 고른다.
```
total = 소재특이성×3 + 개방성×2 + 유형적합×2 + 시각화 + 주의사항 − (사례 베끼기면 5)
```
`type_fit`이 1점이면 제외하고, 최고점이 12점 미만이면 그 유형은 "적합한 장면 없음"으로 반환한다. 억지 장면을 보여주는 것보다 정직하다.

### ⑤ 브리프 (`write_brief`)

| 입력 위치 | 내용 |
|---|---|
| system | `05_brief.md` (영문) |
| contents ① | `<selected_scene>` 선택된 Idea (`inspired_by`, `next_play` 제외) |
| contents ② | `<confirmed_material>` |
| contents ③ | `<reference_images>1장 — the first image로 지칭</reference_images>` |
| contents ④ | (재시도일 때만) `<previous_attempt_feedback>` ⑦의 fix_hint |
| 설정 | `thinking_level="low"`, 출력 `ImageBrief` (scene, composition, caption_ko) |

Flash가 쓰는 것은 **SCENE과 COMPOSITION 두 칸뿐**이다. 스타일과 소재 유지 문장은 ⑥ 템플릿에 고정돼 있어서, 어떤 소재든 서비스 전체의 그림 톤이 일정하게 나온다.

### ⑥ 렌더링 (`render`)

최종 프롬프트는 `06_render_template.txt`에 브리프를 끼워 만든다:
```
Create an illustration of a children's open-ended play scene.

[MATERIAL FIDELITY]
The material in this scene is the one shown in the first image. Keep its exact colors, surface texture, ...

[SCENE]
Several children's hands thread the white tube-shaped fittings from the first image onto each other,
twisting them together along their threaded ends into a long, wobbly column on a light wooden floor. ...

[COMPOSITION]
Low three-quarter view at floor level, the growing column in the center of the frame ...

[STYLE]
Fine ink line illustration with light hatching and a soft, muted watercolor wash, ...
```

| 입력 위치 | 내용 |
|---|---|
| contents ① | 위 최종 프롬프트 텍스트 (system_instruction 없이 contents에 바로) |
| contents ② | 기업 소재 사진 (최대 3장, `input_images` 순서 = the first / second / third image) |
| 호출 | BAZE `POST /images/generate/` — `{"model", "prompt", "input_images": [data URL...], "aspect_ratio": "4:3", "image_size": "1K"}` |

**참조 이미지 규칙**
- 넣는 것: **사용자가 올린 기업 소재 사진만**
- 넣지 않는 것: 사례 DB의 아동 사진, ZAONE 모듈 렌더링 (자원랩 이용 안내: 초상권·지적재산권, 케이스 스터디·AI 학습 목적 한정)
- 프롬프트에서 사진을 `the first image`처럼 순서로 부르고, 무엇을 유지할지(색, 질감, 두께, 모서리 형태)를 명시해야 소재가 원본처럼 나온다.
- 스타일 문장은 PDF 4~6쪽 선화 드로잉의 느낌을 **텍스트로 묘사**한 것이다. 드로잉 이미지 자체는 참조로 넣지 않는다.

### ⑦ 검수 (`verify`)

| 입력 위치 | 내용 |
|---|---|
| system | `07_verify.md` |
| contents | `"(1) 원본 소재 사진:"` + 사진 → `"(2) 생성된 이미지:"` + 이미지 → `<brief>` → 지시 |
| 설정 | `thinking_level="low"`, `media_resolution=HIGH`, 출력 `Verification` |

다섯 항목(소재 일치, 장면 일치, 안전한 묘사, 식별 가능한 인물 없음, 글자·왜곡 없음) 중 하나라도 fail이면 `fix_hint`를 ⑤에 넘겨 다시 생성한다 (최대 2회). 종합 `passed`는 코드가 재계산한다.

---

## 원스텝 결과 테스트 — `POST /generate`

사용자 화면에는 "소재 입력 → 이미지 3장"만 보인다. 내부에서는 텍스트 모델 단계가 모두 끝난 뒤 이미지 모델로 넘어간다.

```
입력(사진 0~5장 + 소재 입력 화면 값, creativity, provocation)
 → ① 분석            텍스트   사진이 없으면 입력 텍스트만으로 추정 (confidence ≤ medium)
 → ② 자동 확인        코드     사용자 입력 전부 + AI 추정 중 low가 아닌 것 (auto_confirm)
 → ②.5 아이 시점 발산  텍스트   creativity가 safe가 아닐 때만 (02_child_voices.md)
 → ③ 발산 → ④ 블라인드 채점·선택 → ⑤ 브리프   텍스트
 → ⑥ 렌더링 → ⑦ 검수   이미지 + 텍스트
```

폼 필드는 위 [생성 · 재생성 API](#생성--재생성-api-swagger-docs의-생성-묶음) 표를 따른다. 사진이 없으면 이름·재질·형태·크기·색상만으로 그린다 (text-to-image).

결과는 `outputs/<실행시각>/`에 이미지 3장 + `result.json`(아이 시점 기록, 후보 12개, 점수, 이미지 프롬프트)으로 저장된다.

### 사진 없이 생성하는 방법

| 단계 | 사진이 있을 때 | 사진이 없을 때 |
|---|---|---|
| ① 분석 | 사진에서 추정 | 이름·설명과 그 소재의 일반적 특성에서 추정, `evidence`에 "사진 없음" 명시 |
| ⑤ 브리프 | `material_look` + "the first image" | `material_look`(영문 생김새 묘사)이 유일한 근거, "the main material"로 지칭 |
| ⑥ 렌더링 | `input_images`로 편집·합성 모드 | 참조 없이 생성. `[MATERIAL FIDELITY]`를 `material_look` 문장으로 채움 (`build_image_prompt`) |
| ⑦ 검수 | 원본 사진과 비교 | 소재 설명·`material_look`과 비교 |

### 아이의 창의성을 넣는 방법 — 어디에 무엇을 추가했나

어른 기획자는 소재의 "용도"에서 출발하고, 모델도 그렇다. 그래서 그냥 "창의적으로"라고 지시하면 쌓기·늘어놓기 같은 뻔한 놀이로 수렴한다. 아이는 용도를 모르고 오해하고, 몸부터 들이밀고, 규칙과 이야기를 붙인다. 이 차이를 파이프라인 구조로 만든다.

| 위치 | 추가한 것 | 이유 |
|---|---|---|
| **새 단계 ②.5** `imagine_children()` + `prompts/02_child_voices.md` | 기질이 다른 아이 N명(몸으로 먼저/이야기 짓기/규칙 만들기/실험/수집/숨기 …)이 소재를 처음 만나는 장면을 **관찰 기록**처럼 쓴다. 아이마다 `says`(아이 말투), `first_action`, `twist`(어른 쓰임에서 벗어나는 지점), `grows_into`, `logic` | "기획" 대신 "관찰"로 역할을 바꾸면 모델이 용도 중심 발상에서 벗어난다. 발산과 다른 호출로 분리해야 섞이지 않는다 |
| 스키마 `ChildLogic` (10가지) | 의인화, 다른 물건으로 보기, 규모 뒤집기, 몸을 재료로, 규칙·게임, 물리 실험, 수집·분류, 엉뚱한 결합, 이야기·역할, 무너뜨리고 다시 | 아동 놀이 관찰에서 반복되는 논리를 목록으로 강제하고, 같은 논리는 두 번까지만 허용해 다양성을 확보 |
| ③ `03_ideate.md` `<child_voices_rules>` | 유형마다 최소 `MIN_FROM_VOICES`개는 아이 기록에서 출발. 아이의 논리를 교육 목표로 다듬어 평범하게 만들지 말 것 (나쁜 예/좋은 예 포함) | 발상이 다음 단계에서 "탐색한다" 같은 어른 문장으로 희석되는 것을 막음 |
| ④ `04_select.md` `surprise` 점수 | "어른 기획자 10명 중 8명이 떠올릴 놀이인가?"로 1~5점. 소재 특성과 무관한 공상은 3점 상한 | 엉뚱함을 점수로 보상하되, 소재 특이성과 함께 봐서 공상을 거름 |
| ④ 블라인드 채점 | 채점 모델에는 `from_voice`, `child_logic` 꼬리표를 빼고 보냄 | "아이 시점에서 나왔다"는 꼬리표만으로 점수가 부풀지 않게 |
| ⑤ `05_brief.md` | `child_voice`를 함께 넘기고, 아이의 논리가 그림에 보이게 (인형을 재운 구름 침대 등) | 아이디어는 엉뚱한데 그림이 평범해지는 것을 막음 |
| API `creativity` | 아래 표 | 서비스·실험 상황에 따라 조절 |
| API `provocation` | 교사의 질문을 ②.5에 전달, 아이 절반 이상이 반응 | 레지오 에밀리아의 "도발(provocation)" 방식. 사람이 방향을 줄 수 있는 손잡이 |

`creativity` 모드 (`pipeline.CREATIVITY`):

| 모드 | 아이 시점 | 유형당 아이 기록 출발 아이디어 | `surprise` 가중치 | 용도 |
|---|---|---|---|---|
| `safe` | 생략 | 0 | 0 | 검증된 패턴 위주, 가장 빠름 |
| `balanced` | 4명 | 1 | 2 | 기본값 |
| `wild` | 6명 | 2 | 4 | 어른이 상상 못한 놀이를 적극 선택 |

합계: `소재특이성×3 + 상상력×3 + 놀라움×(모드) + 개방성 + 유형적합×2 + 시각화 + 주의사항 − 사례베끼기 5`

temperature는 여전히 건드리지 않는다. 창의성은 역할 전환(관찰자), 별도 호출, 논리 목록, 점수 가중치라는 구조로 조절한다.

---

## 호출 수와 비용 감각 (장면 3개 기준)

| 단계 | 호출 | 모델 |
|---|---|---|
| ① | 1 | Flash (이미지 입력) |
| ②.5 | 0~1 (creativity) | Flash |
| ③ | 1 | Flash |
| ④ | 1 | Flash |
| ⑤⑥⑦ | 3 × (1~3회) | Flash + Nano Banana 2 + Flash |

재시도가 없으면 Flash 9회, 이미지 생성 3장이다. 품질 검토(소재 10개 × 3장)는 `/scenes` 응답의 `ideas`, `scores`, `image_prompt`를 함께 저장해 두면, 어느 단계에서 품질이 떨어졌는지 역추적할 수 있다.

## BAZE 게이트웨이 연결

이 코드는 BAZE API Gateway를 통해 모델을 호출한다. Google AI Studio 키가 아니라 **BAZE API 키**를 쓴다.

| 용도 | 경로 | 방식 |
|---|---|---|
| 텍스트 (Flash, ①③④⑤⑦⓪) | `{BAZE_BASE}/gemini/v1beta/models/{model}:generateContent` | google-genai SDK의 `base_url`만 BAZE로 변경 (Gemini 네이티브 패스스루) |
| 이미지 (Nano Banana, ⑥) | `{BAZE_BASE}/images/generate/` | httpx로 REST 호출, 참조 사진은 `data:image/...;base64,` 데이터 URL |

`.env` 예시 (BAZE 모델 목록 기준):
```
BAZE_API_KEY=여기에_키
TEXT_MODEL=gemini-3.8-flash
IDEA_MODEL=                      # 비우면 TEXT_MODEL. ③④만 gemini-4 계열로 올려 비교해 볼 수 있음
IMAGE_MODEL=gemini-nano-banana-2.1
```
연결 확인: `python check_baze.py` (모델 목록 + 텍스트 1회), `python check_baze.py --image` (이미지 1장, 크레딧 차감).

## 시작 전 확인할 것

1. **모델 이름**: BAZE 기준 이름을 쓴다. 기본값은 텍스트 `gemini-3.8-flash`, 이미지 `gemini-nano-banana-2.1`. 이미지 품질 비교 시 `gemini-3.1-flash-image-preview`(Nano Banana 2), 빠른 초안은 `gemini-3.1-flash-lite-image`. 조직에서 허용하지 않은 모델은 403.
2. **구조화 출력 패스스루**: BAZE 문서에 `responseSchema` 지원 여부가 명시돼 있지 않다. `call_json()`은 파싱이 비면 텍스트에서 JSON을 직접 읽도록 대비해 두었다. `check_baze.py`가 이것도 확인한다.
3. **데이터 전송 동의**: 사례 사진과 소재 사진이 BAZE를 거쳐 Google로 전송된다. 자원랩과 합의한 "AI 학습 목적"에 포함되는지 확인.
4. **요청 크기**: 이미지 요청 본문은 25MB 제한. 사진은 긴 변 2000px 이하로 줄여서 보낼 것.
