# 자원도감 AI

기업의 남는 소재(사진 + 소재 정보)를 넣으면, 아이들이 그 소재로 노는 **놀이 장면 이미지 3장(탐색 · 변형 · 조합)** 을 만드는 FastAPI 서버입니다.
텍스트 모델이 소재를 분석해 놀이 아이디어를 발산·채점·선택하고, 이미지 모델이 장면을 그린 뒤 다시 검수합니다. 모델은 모두 BAZE 게이트웨이를 거쳐 호출합니다.

| 문서 | 대상 |
|---|---|
| 이 문서 | 구성, 실행, API, 파이프라인 흐름 |
| [사용자 가이드](docs/USER_GUIDE.md) | 화면·테스트 스크립트로 결과를 확인하는 기획자·디자이너·교사·기업 담당자 |
| [개발자 가이드](docs/DEVELOPER_GUIDE.md) | API 상세, 데이터 모델, 결과 로그, 프롬프트 수정, 배포 |
| [프롬프트 설계](docs/PROMPT_DESIGN.md) | 단계별로 모델에 무엇을 어디에 왜 넣는지 (설계 근거) |

---

## 목차

1. [시스템 구성](#1-시스템-구성)
2. [생성 파이프라인](#2-생성-파이프라인)
3. [생성 · 재생성 API](#3-생성--재생성-api)
4. [빠른 시작](#4-빠른-시작)
5. [설정 (환경 변수)](#5-설정-환경-변수)
6. [결과 저장과 모니터](#6-결과-저장과-모니터)
7. [저장소 구조](#7-저장소-구조)

---

## 1. 시스템 구성

![시스템 구성](docs/images/architecture.png)

| 구성 | 역할 |
|---|---|
| `app.py` (:8000) | 생성 서버. 입력 검증, 업로드 사진 정규화, 생성·재생성 API, 결과 저장. 모델 호출은 모두 스레드 풀에서 실행 |
| `pipeline.py` | 단계별 모델 호출과 선택 로직 |
| `schemas.py` | 단계별 입출력 스키마 (Gemini 구조화 출력) |
| `prompts/` | 단계별 프롬프트와 그림체 프리셋 |
| `data/case_cards.json` | 사례 DB (발산·채점의 근거) |
| `monitor/` (:8001) | 생성 모니터. `outputs/`를 읽기만 하는 별도 서버 |

## 2. 생성 파이프라인

![생성 파이프라인](docs/images/pipeline.png)

| 단계 | 하는 일 | 모델 · 프롬프트 | 실측 |
|---|---|---|---|
| ① 분석 | 사진 + 입력 → 놀이 가능 성질 (사용자 입력 / AI 추정 / 확인 불가) | Flash · `01_analyze.md` · thinking low | 약 12초 |
| ② 자동 확인 | 사용자 입력 전부 + confidence가 low가 아닌 AI 추정 → 확인된 소재 | 코드 `auto_confirm` | 0초 |
| ②.5 아이 시점 | 기질이 다른 아이 4명이 소재를 처음 만나는 관찰 기록 | Flash · `02_child_voices.md` · high | 30~50초 |
| ③ 발산 | 유형별 4개, 총 12개 후보 | Flash · `03_ideate.md` · high | 95~150초 |
| ④ 채점 | 12개를 루브릭으로 블라인드 채점 | Flash · `04_select.md` · high | 70~110초 |
| 선택 | 합계 점수로 유형별 1개, 세 장면의 감각 채널은 서로 다르게 | 코드 `pick_best` | 0초 |
| ⑤ 브리프 | 장면을 영문 이미지 지시로 | Flash · `05_brief.md` · low | 약 6초 |
| ⑥ 렌더링 | 고정 템플릿 + 그림체 + 소재 사진 참조 | Nano Banana 2.1 · `06_render_template.txt` | 25~30초 |
| ⑦ 검수 | 원본 사진과 비교해 7항목 검사, 실패하면 ⑤로 (최대 2회) | Flash · `07_verify.md` · low | 약 7초 |

⑤~⑦은 탐색·변형·조합 3개를 병렬로 돌립니다. 전체 4~5분. Flash = `gemini-3.8-flash`, Nano Banana 2.1 = `gemini-nano-banana-2.1`.

## 3. 생성 · 재생성 API

![생성 · 재생성 API](docs/images/regenerate.png)

| 요청 | 하는 일 | 실측 |
|---|---|---|
| `POST /generate` | 소재 입력 → 장면 3장 | 4~5분 |
| `POST /regenerate/{run_id}` | 재생성(전체): 세 장면을 새 아이디어로 (① 분석은 저장값 재사용) | 약 4분 |
| `POST /regenerate/{run_id}/{유형}` | 재생성(유형별): 한 장면만 저장된 후보 중 다음 순위로, 나머지 두 장은 유지 | 31~62초 |
| `POST /rerender/{run_id}` | 그림만 다시(전체): 아이디어는 그대로, 이미지 3장만 새로 | 약 1~2분 |
| `POST /rerender/{run_id}/{유형}` | 그림만 다시(유형별): 한 장면의 이미지만 새로 | 35초 |

`{유형}`은 `탐색` · `변형` · `조합`. 결과는 항상 새 `run_id` 폴더에 저장되고 원래 결과는 남습니다. 응답의 `mode`(`full` · `new_ideas` · `next_candidate` · `rerender`), `regenerated_from`, `regenerated_types`, 유지된 장면의 `kept_from`으로 어떤 경로를 탔는지 알 수 있습니다.

### `/generate` 입력 (소재 입력 화면과 같음, 모두 필수)

| 폼 필드 | 화면 이름 | 값 |
|---|---|---|
| `photos` | 사진 등록 | 사진 0~5장. 서버에서 EXIF 방향 보정 → 긴 변 2000px → JPEG로 정규화 (HEIC 포함) |
| `name` | 소재 이름 | 예) 종이관 |
| `original_use` | 기존 쓰임 | 예) 원단을 감는 데 사용했어요 |
| `material_type` | 재질 (복수) | 종이·판지, 플라스틱, 섬유·원단, 목재, 금속, 고무, 유리, 스펀지·폼, 복합소재, 기타, 모름 |
| `shape` | 형태 (복수) | 판·판재형, 시트·원단형, 원통·관형, 블록형, 조각형, 실·끈형, 비정형, 기타, 모름 |
| `size` | 크기 및 두께 | 예) 지름 약 8cm, 길이 30~60cm, 두께 약 3mm |
| `color` | 색상 | 예) 갈색 |
| `properties` | 물성 및 특징 (복수) | 잘 휘어져요, 잘 늘어나요, 단단해요, 부드러워요, 가벼워요, 속이 비어있어요, 서로 끼울 수 있어요, 쌓을 수 있어요, 빛이 통과해요, 거칠거칠해요, 기타, 모름 |
| `interest` | 알아보고 싶은 활용 | 예) 유아 놀이 프로그램 |
| `constraints` | 기타 특이사항 및 제약 | 예) 자르면 가루가 날림. 없으면 `없음` |
| `creativity` · `style` · `provocation` | (고급, 화면 없음) | 기본 `balanced` · `clay_real` · 없음 |

- 복수 선택은 같은 키를 여러 번 보냅니다. 선택지 밖의 값은 422로 거절합니다.
- "모름"은 분석 단계에서 사진으로 추정하고, 고른 물성은 사용자가 확인한 사실로 취급합니다.

```bash
curl -X POST http://localhost:8000/generate -F photos=@photo.jpg -F name=지퍼 -F original_use="의류 부자재" -F material_type=플라스틱 -F material_type=섬유·원단 -F shape=실·끈형 -F size="길이 약 20cm" -F color="여러 색" -F properties="잘 휘어져요" -F properties="서로 끼울 수 있어요" -F interest="유아 놀이 프로그램" -F constraints="슬라이더가 작아 삼킴 주의"
```

```bash
curl -X POST http://localhost:8000/regenerate/<run_id>/탐색
```

```bash
curl -X POST http://localhost:8000/rerender/<run_id>/탐색
```

### 단계별 엔드포인트 (백엔드 연동용)

사용자 확인 화면을 따로 두는 흐름에서 씁니다. 자세한 형식은 [개발자 가이드](docs/DEVELOPER_GUIDE.md#4-api-명세).

| 요청 | 단계 |
|---|---|
| `POST /analyze` | ① 분석만 (AI 초안) |
| `POST /scenes` | 사용자가 확인한 소재 → ③~⑦ |
| `POST /cases/extract` | ⓪ 사례 자료 → 사례 카드 (관리자용) |

## 4. 빠른 시작

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
cp .env.example .env
```

`.env`에 `BAZE_API_KEY`를 넣고 서버를 켭니다.

```bash
.venv/bin/uvicorn app:app --port 8000
```

- http://localhost:8000 테스트 화면 (입력폼, 장면별 "다른 아이디어로" · "그림만 다시" 버튼)
- http://localhost:8000/docs Swagger

준비된 테스트 소재 6종(`test_materials/`)을 한 번에 돌리려면 서버를 켠 상태에서:

```bash
.venv/bin/python run_tests.py
```

BAZE 연결만 확인하려면 `python check_baze.py` (모델 목록 + 텍스트 1회), `python check_baze.py --image` (이미지 1장).

## 5. 설정 (환경 변수)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `BAZE_API_KEY` | (필수) | BAZE 게이트웨이 키 |
| `TEXT_MODEL` | `gemini-3.8-flash` | ①②.5⑤⑦ 텍스트 모델 |
| `IDEA_MODEL` | `TEXT_MODEL` | ③④ 발산·채점 모델만 따로 바꿀 때 |
| `IMAGE_MODEL` | `gemini-nano-banana-2.1` | ⑥ 이미지 모델 |
| `IMAGE_SIZE` · `IMAGE_ASPECT` | `1K` · `4:3` | 이미지 크기·비율 |
| `IMAGE_STYLE` | `clay_real` | 그림체: `clay_real` · `clay` · `sketch` (`prompts/styles/`) |
| `THINKING_VOICES` · `THINKING_IDEATE` · `THINKING_SCORE` | `high` | ②.5 · ③ · ④ 추론 수준. `THINKING_SCORE=low`면 채점이 68~112초 → 16~23초 (4개 소재 재채점에서 선택 일치도는 high 재실행과 비슷, 검토 중) |
| `FORCE_CHANNELS` | 없음 | 유형별 감각 채널 고정. 예) `조합:빛` · `조합:빛,탐색:소리` |

## 6. 결과 저장과 모니터

실행마다 `outputs/<run_id>/`에 저장합니다.

```
outputs/20261204-034003-0a06/
├── input_1.jpg            # 정규화된 입력 사진 (재생성 입력)
├── 탐색.png  변형.png  조합.png
└── result.json            # 입력, 분석, 아이 시점, 후보 12개, 점수, 선택 장면, 이미지 프롬프트, 검수, 단계별 시간, used_titles
```

생성 모니터는 별도 서버로 띄웁니다. `outputs/`를 읽기만 하고 15초마다 새 실행을 반영합니다 (소요 시간, 단계별 평균 시간, 소재별 최신 결과).

```bash
.venv/bin/uvicorn monitor.app:app --port 8001
```

`outputs` 위치가 다르면 `OUTPUTS_DIR`로 지정합니다.

## 7. 저장소 구조

```
kakao_ai/
├── app.py                     # FastAPI 생성 서버 (:8000)
├── pipeline.py                # 단계별 모델 호출 + 선택 로직
├── schemas.py                 # 입출력 스키마 (입력폼 선택지 포함)
├── prompts/
│   ├── _shared_play_types.md  # 탐색·변형·조합 정의 + 감각 채널 (모든 단계에 자동 삽입)
│   ├── 00_case_extract.md     # ⓪ 사례 자료 → 사례 카드
│   ├── 01_analyze.md          # ① 분석
│   ├── 02_child_voices.md     # ②.5 아이 시점
│   ├── 03_ideate.md           # ③ 발산
│   ├── 04_select.md           # ④ 채점 루브릭
│   ├── 05_brief.md            # ⑤ 브리프
│   ├── 06_render_template.txt # ⑥ 이미지 프롬프트 고정 템플릿
│   ├── 07_verify.md           # ⑦ 검수
│   └── styles/                # 그림체 프리셋 (clay_real · clay · sketch)
├── data/case_cards.json       # 사례 DB
├── static/index.html          # 테스트 화면
├── monitor/                   # 생성 모니터 (:8001)
├── test_materials/            # 테스트 소재 6종 (사진 + 입력폼 값)
├── run_tests.py               # 테스트 소재 일괄 실행
├── check_baze.py              # BAZE 연결 확인
├── reports/                   # 실험 보고서
└── docs/
    ├── USER_GUIDE.md  DEVELOPER_GUIDE.md  PROMPT_DESIGN.md
    └── images/                # README 플로우차트 (diagrams.html이 원본)
```
