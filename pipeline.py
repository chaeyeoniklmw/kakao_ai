"""자원도감 AI 파이프라인.

단계:
  0. extract_case      사례 자료(PDF 텍스트/사진/팀 메모) → CaseCard      [관리자용, DB 적재]
  1. analyze_material  소재 사진 1~5장 + 사용자 입력 → MaterialAnalysis
  2. (사용자 확인)     프론트에서 수정 → 백엔드가 ConfirmedMaterial 생성  [프롬프트 없음]
  3. ideate            ConfirmedMaterial + 사례 DB → 아이디어 후보 (유형별 N개)
  4. score + pick_best 후보 채점(모델) → 유형별 1개 선택(코드)
  5. write_brief       선택된 장면 → 이미지 프롬프트의 가변 부분(영문)
  6. render            고정 템플릿 + 브리프 + 소재 사진 → Nano Banana 2 이미지
  7. verify            원본 사진 + 생성 이미지 + 브리프 → 검수, 실패 시 6으로 재시도

필요 패키지: pip install google-genai pydantic httpx python-dotenv
환경변수:    BAZE_API_KEY, (선택) TEXT_MODEL, IMAGE_MODEL, BAZE_BASE

연결 방식 (BAZE API Gateway):
  - 텍스트(Flash): Gemini 네이티브 패스스루 → google-genai SDK의 base_url만 BAZE로 변경
  - 이미지(Nano Banana): BAZE 이미지 생성 API (/images/generate/) → httpx로 직접 호출
"""
from __future__ import annotations

import base64
import contextvars
import functools
import json
import threading
import time
import os
import itertools
import random
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx
from google import genai
from google.genai import types

try:  # .env 파일이 있으면 자동으로 읽음
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from schemas import (
    CaseCard, ChildVoice, ChildVoiceSet, ConfirmedFeature, ConfirmedMaterial, Idea, IdeaSet, ImageBrief, MaterialAnalysis,
    Score, ScoreSheet, TypePick, UserMaterialInput, Verification,
)

# ── BAZE 게이트웨이 설정 ──
BAZE_API_KEY = os.environ["BAZE_API_KEY"]  # 없으면 여기서 바로 에러 → .env 확인
BAZE_BASE = os.getenv("BAZE_BASE", "https://factchat-cloud.mindlogic.ai/v1/gateway")

# 모델 이름은 BAZE 기준. 목록 확인: python check_baze.py
TEXT_MODEL = os.getenv("TEXT_MODEL", "gemini-3.8-flash")            # ①⑤⑦⓪: 분석·브리프·검수
IDEA_MODEL = os.getenv("IDEA_MODEL") or TEXT_MODEL                     # ③④: 발산·채점 (창의성 핵심 단계)
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "gemini-nano-banana-2.1")     # Nano Banana 2.1 (BAZE 이름)
IMAGE_SIZE = os.getenv("IMAGE_SIZE", "1K")          # BAZE Gemini 이미지: 1K / 2K / 4K
IMAGE_ASPECT = os.getenv("IMAGE_ASPECT", "4:3")
IMAGE_STYLE = os.getenv("IMAGE_STYLE", "clay_real")  # prompts/styles/<이름>.txt — clay_real(기본) | clay | sketch

# 단계별 thinking 수준 (low | medium | high). 소요 시간의 대부분이 ③④에서 나와 조절할 수 있게 둔다.
THINKING = {
    "voices": os.getenv("THINKING_VOICES", "high"),   # ②.5 아이 시점
    "ideate": os.getenv("THINKING_IDEATE", "high"),   # ③ 발산
    "score":  os.getenv("THINKING_SCORE", "low"),     # ④ 채점: low로도 high와 선택 일치도가 같고 70~90초 빠름 (README)
}      # prompts/styles/<이름>.txt — clay(기본) | sketch

# 그림체가 clay일 때 놀이 유형별 고정 배경색: 글을 읽지 않아도 세 장면의 유형이 구분된다.
# 빛·그림자 채널은 어두운 공간이 필요해 예외로 dim room.
BACKDROPS = {"탐색": "pale lavender backdrop", "변형": "soft peach backdrop", "조합": "soft butter-yellow backdrop"}
DIM_CHANNELS = {"빛", "그림자"}

N_PER_TYPE = 4            # ③ 유형당 후보 수 → 총 12개

# 창의성 모드: API의 creativity 값으로 고른다.
#   voices        ②.5 아이 시점 발산에서 만들 아이 수 (0이면 단계 생략)
#   min_from      ③ 유형마다 아이 관찰 기록에서 출발해야 하는 아이디어 수
#   w_surprise    ④ surprise(아이의 논리) 점수 가중치
CREATIVITY = {
    "safe":     {"voices": 0, "min_from": 0, "w_surprise": 0},  # 검증된 패턴 위주, 가장 빠름
    "balanced": {"voices": 4, "min_from": 1, "w_surprise": 2},  # 기본값
    "wild":     {"voices": 6, "min_from": 2, "w_surprise": 4},  # 어른이 상상 못한 놀이를 적극 선택
}
# 유형별 감각 채널 고정 (하드 설정). 기본: 조합 장면은 항상 '빛'.
# 환경 변수로 바꿀 수 있다. 예) FORCE_CHANNELS="조합:빛,탐색:소리"  /  끄기: FORCE_CHANNELS=""
FORCE_CHANNELS = dict(pair.split(":", 1) for pair in
                      os.getenv("FORCE_CHANNELS", "조합:빛").replace(" ", "").split(",") if ":" in pair)

MAX_RENDER_RETRY = 2      # ⑦ 검수 실패 시 재생성 횟수
MIN_TOTAL = 12            # ④ 이 점수 미만이면 해당 유형은 "적합한 장면 없음"
FULL_CONTEXT_LIMIT = 50   # 사례가 이 수 이하면 전부 프롬프트에 넣고, 넘으면 검색

BASE = Path(__file__).parent
PROMPTS = BASE / "prompts"
CASES_PATH = BASE / "data" / "case_cards.json"

# 텍스트: Gemini 네이티브 패스스루. SDK가 base_url 뒤에 /v1beta/models/{model}:generateContent 를 붙인다.
client = genai.Client(
    api_key=BAZE_API_KEY,
    http_options=types.HttpOptions(base_url=f"{BAZE_BASE}/gemini"),
)

# 이미지: BAZE 이미지 생성 API (동기 응답, Gemini는 5~10초. 타임아웃 넉넉히)
http = httpx.Client(
    headers={
        "Authorization": f"Bearer {BAZE_API_KEY}",
        "Content-Type": "application/json",
        "User-Agent": "jawon-dogam/1.0",  # User-Agent가 비어 있으면 BAZE가 403 반환
    },
    timeout=120.0,
)


# ── 단계별 소요 시간 기록 ─────────────────────────────────────
# 요청마다 리스트 하나를 contextvar에 두고, @timed 함수가 끝날 때마다 한 줄씩 쌓는다.
# 장면 3개는 병렬이라 SCENE에 유형 이름을 넣어 구분한다. result.json의 "timings"로 저장된다.
TIMINGS: contextvars.ContextVar = contextvars.ContextVar("timings", default=None)
SCENE: contextvars.ContextVar = contextvars.ContextVar("scene", default="")
_T0: contextvars.ContextVar = contextvars.ContextVar("t0", default=0.0)
_LOCK = threading.Lock()


def timed(step: str):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            start = time.time()
            ok = True
            try:
                return fn(*args, **kwargs)
            except Exception:
                ok = False
                raise
            finally:
                log = TIMINGS.get()
                if log is not None:
                    with _LOCK:
                        log.append({"step": step, "scene": SCENE.get(), "ok": ok,
                                    "start": round(start - _T0.get(), 1),
                                    "seconds": round(time.time() - start, 1)})
        return wrapper
    return deco


# ── 공통 헬퍼 ───────────────────────────────────────────────
def load_prompt(name: str, **vars) -> str:
    text = (PROMPTS / name).read_text(encoding="utf-8")
    shared = (PROMPTS / "_shared_play_types.md").read_text(encoding="utf-8")
    text = text.replace("{{PLAY_TYPES}}", shared)
    for k, v in vars.items():
        text = text.replace("{{" + k + "}}", str(v))
    return text


def img_part(data: bytes, mime: str = "image/jpeg") -> types.Part:
    return types.Part.from_bytes(data=data, mime_type=mime)


def block(tag: str, payload) -> str:
    """입력 데이터를 XML 태그로 감싼다. 지시문(system)과 데이터(contents)를 섞지 않기 위함."""
    if not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False, indent=1)
    return f"<{tag}>\n{payload}\n</{tag}>"


def call_json(system: str, contents: list, schema, thinking: str = "high",
              media_high: bool = False, model: Optional[str] = None):
    """구조화 출력 호출. Gemini 3은 temperature 기본값(1.0) 유지를 권장하므로 지정하지 않는다."""
    config = types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json",
        response_schema=schema,
        thinking_config=types.ThinkingConfig(thinking_level=thinking),
    )
    if media_high:  # 소재 질감·두께를 읽어야 하는 단계에서만 고해상도 이미지 토큰 사용
        config.media_resolution = types.MediaResolution.MEDIA_RESOLUTION_HIGH
    resp = client.models.generate_content(model=model or TEXT_MODEL, contents=contents, config=config)
    if resp.parsed is not None:
        return resp.parsed
    # 게이트웨이를 거치며 parsed가 비는 경우 대비: 텍스트에서 JSON을 직접 파싱
    text = (resp.text or "").strip().removeprefix("```json").removesuffix("```").strip()
    try:
        return schema.model_validate_json(text)
    except Exception as e:
        raise RuntimeError(f"구조화 출력 파싱 실패: {text[:300]}") from e


# ── 0. 사례 추출 (DB 적재) ───────────────────────────────────
def extract_case(case_id: str, record_text: Optional[str] = None,
                 photos: list[tuple[str, bytes]] = (), team_note: Optional[str] = None) -> CaseCard:
    """
    record_text: PDF에서 뽑은 교사 기록 텍스트 (pdfminer.six 권장 — 한글 CID 폰트도 추출됨)
    photos:      [(파일명, bytes)] — 아동이 나와도 '분석 전용'으로만 사용
    team_note:   사진만 있는 경우 팀이 쓰는 한 줄 맥락 (연령, 장소, 놀이 시작 계기)
    """
    contents: list = [block("case_id", case_id)]
    if record_text:
        contents.append(block("teacher_record", record_text))
    if team_note:
        contents.append(block("team_note", team_note))
    for i, (fname, data) in enumerate(photos, 1):
        contents.append(f"[사진 {i}] 파일명: {fname}")
        contents.append(img_part(data))
    contents.append("위 자료로 CaseCard 하나를 작성하라. 결과는 팀이 검수한 뒤 DB에 저장된다.")
    return call_json(load_prompt("00_case_extract.md"), contents, CaseCard, thinking="high")


def load_cases() -> list[CaseCard]:
    if not CASES_PATH.exists():
        return []
    return [CaseCard(**c) for c in json.loads(CASES_PATH.read_text(encoding="utf-8"))]


def select_cases(material: ConfirmedMaterial, cases: list[CaseCard], k: int = 5) -> list[CaseCard]:
    """사례가 적으면 전부, 많으면 물성 겹침으로 상위 k개 + 다른 계열 1개(다양성용)."""
    if len(cases) <= FULL_CONTEXT_LIMIT:
        return cases
    words = {w for f in material.features for w in (f.label + " " + f.detail).split()}

    def overlap(c: CaseCard) -> int:
        text = " ".join(c.material.properties + c.transferable_patterns)
        return sum(1 for w in words if w in text)

    ranked = sorted(cases, key=overlap, reverse=True)
    picked, rest = ranked[:k], ranked[k:]
    if rest:
        picked.append(random.choice(rest[len(rest) // 2:]))  # 관련도 낮은 쪽에서 1개
    return picked
    # TODO: 사례가 수백 건이 되면 properties + transferable_patterns 임베딩 검색으로 교체


# ── 1. 소재 분석 ────────────────────────────────────────────
@timed("① 분석")
def analyze_material(photos: list[bytes], user_input: UserMaterialInput) -> MaterialAnalysis:
    if len(photos) > 5:
        raise ValueError("소재 사진은 최대 5장")
    if not photos and not user_input.name:
        raise ValueError("사진이 없으면 소재 이름이 필요합니다")
    contents: list = [block("user_input", user_input.model_dump(exclude_none=True) or "입력 없음")]
    if not photos:
        contents.append(block("photos", "없음 — 사용자 입력만으로 추정"))
    for i, data in enumerate(photos, 1):
        contents.append(f"[소재 사진 {i}]")
        contents.append(img_part(data))
    contents.append("위 소재의 놀이 가능 성질을 세 그룹으로 정리하라.")
    return call_json(load_prompt("01_analyze.md"), contents, MaterialAnalysis,
                     thinking="low", media_high=bool(photos))


# ── 2.5 아이 시점 발산 ──────────────────────────────────────
@timed("②.5 아이 시점")
def imagine_children(material: ConfirmedMaterial, n: int,
                     provocation: Optional[str] = None) -> list[ChildVoice]:
    """서로 다른 기질의 아이 n명이 소재를 처음 만나는 장면을 관찰 기록처럼 상상한다.
    어른 기획자의 '용도' 중심 발상을 깨기 위해 ③ 발산과 별도 호출로 분리한다."""
    contents = [block("confirmed_material", material.model_dump())]
    if provocation:
        contents.append(block("provocation", provocation))
    contents.append(f"서로 다른 아이 {n}명의 첫 만남을 기록하라.")
    system = load_prompt("02_child_voices.md", N_VOICES=n)
    result: ChildVoiceSet = call_json(system, contents, ChildVoiceSet, thinking=THINKING["voices"], model=IDEA_MODEL)
    return result.voices


# ── 3. 아이디어 발산 ────────────────────────────────────────
@timed("③ 발산")
def ideate(material: ConfirmedMaterial, cases: list[CaseCard],
           voices: list[ChildVoice] = (), min_from_voices: int = 0) -> list[Idea]:
    contents = [
        block("confirmed_material", material.model_dump()),
        block("case_library", [c.model_dump(exclude={"media"}) for c in cases]),
    ]
    if voices:
        contents.append(block("child_voices", [v.model_dump() for v in voices]))
    contents.append(f"탐색, 변형, 조합 유형마다 정확히 {N_PER_TYPE}개씩, 총 {N_PER_TYPE * 3}개의 아이디어를 만들어라.")
    for t, ch in FORCE_CHANNELS.items():
        others = [x for x in ("탐색", "변형", "조합") if x != t]
        contents.append(f"[고정 규칙] {t} 유형의 아이디어 {N_PER_TYPE}개는 모두 channel을 '{ch}'로 한다. "
                        f"같은 채널 안에서 '{ch}'을 쓰는 방식(재료, 장면, 결과물)이 서로 확실히 달라야 한다. "
                        f"이 경우 '같은 유형 안에서 같은 channel을 두 번 쓰지 않는다' 규칙은 {t} 유형에만 적용하지 않는다. "
                        f"{'·'.join(others)} 유형은 '{ch}'를 쓰지 않는다.")
    system = load_prompt("03_ideate.md", N_PER_TYPE=N_PER_TYPE, N_TOTAL=N_PER_TYPE * 3,
                         MIN_FROM_VOICES=min_from_voices)
    result: IdeaSet = call_json(system, contents, IdeaSet, thinking=THINKING["ideate"], model=IDEA_MODEL)
    return result.ideas


# ── 4. 채점(모델) + 선택(코드) ───────────────────────────────
@timed("④ 채점")
def score(ideas: list[Idea], material: ConfirmedMaterial, cases: list[CaseCard]) -> list[Score]:
    contents = [
        block("confirmed_material", material.model_dump()),
        block("case_library", [{"case_id": c.case_id, "stages": [s.action for s in c.stages]} for c in cases]),
        # 블라인드 채점: 출처 꼬리표(from_voice, child_logic)를 빼야 surprise 점수가 부풀지 않는다
        block("candidates", [i.model_dump(exclude={"from_voice", "child_logic"}) for i in ideas]),
        "모든 후보를 루브릭으로 채점하라.",
    ]
    sheet: ScoreSheet = call_json(load_prompt("04_select.md"), contents, ScoreSheet,
                                  thinking=THINKING["score"], model=IDEA_MODEL)
    return sheet.scores


def total_of(s: Score, w_surprise: int = CREATIVITY["balanced"]["w_surprise"]) -> float:
    return (s.material_specificity * 3 + s.imagination * 3 + s.surprise * w_surprise
            + s.openness + s.type_fit * 2
            + s.visualizability + s.care_noted - (5 if s.case_copy else 0))


def pick_best(ideas: list[Idea], scores: list[Score], w_surprise: int = 2,
              top_k: int = 4, types: tuple = ("탐색", "변형", "조합"),
              avoid_channels: tuple = (), exclude_titles: tuple = ()) -> list[TypePick]:
    """유형별 1개씩 고르되, 세 장면의 감각 채널이 서로 다르도록 조합 전체의 합계를 최대화한다.
    feasible=False(특수 장비 필요)나 violates_constraint=True(알려진 제약 위반)는 제외.
    일부 유형만 다시 만들 때는 types로 유형을 좁히고, 남겨 둘 장면의 채널(avoid_channels)과
    이전에 나온 제목(exclude_titles)을 피한다."""
    by_id = {s.idea_id: s for s in scores}
    pools = []
    for t in types:
        cands = [(i, by_id[i.id]) for i in ideas
                 if i.type == t and i.id in by_id and by_id[i.id].type_fit > 1
                 and by_id[i.id].feasible and not by_id[i.id].violates_constraint
                 and i.title not in exclude_titles
                 and total_of(by_id[i.id], w_surprise) >= MIN_TOTAL]
        if t in FORCE_CHANNELS:  # 고정 채널: 해당 채널 후보만. 하나도 없으면 원래 후보로 대체
            forced = [c for c in cands if c[0].channel == FORCE_CHANNELS[t]]
            cands = forced or cands
        cands.sort(key=lambda p: (total_of(p[1], w_surprise), p[1].material_specificity), reverse=True)
        pools.append(cands[:top_k] or [None])

    def combo_key(combo):
        chosen = [c for c in combo if c]
        channels = [c[0].channel for c in chosen]
        distinct = len(set(channels)) == len(chosen) and not set(channels) & set(avoid_channels)
        return (distinct, len(chosen), sum(total_of(c[1], w_surprise) for c in chosen))

    best = max(itertools.product(*pools), key=combo_key)  # 최대 4×4×4 = 64가지
    picks = []
    for t, c in zip(types, best):
        if c is None:
            picks.append(TypePick(type=t, idea=None, total=None,
                                  reason="이 소재의 특성으로 기준을 넘는 장면을 찾지 못했습니다."))
        else:
            idea, s = c
            picks.append(TypePick(type=t, idea=idea, total=total_of(s, w_surprise),
                                  reason=s.reason, improvement=s.improvement))
    return picks


# ── 5. 브리프 ──────────────────────────────────────────────
@timed("⑤ 브리프")
def write_brief(idea: Idea, material: ConfirmedMaterial, n_refs: int,
                fix_hint: Optional[str] = None, voice: Optional[ChildVoice] = None,
                style: str = IMAGE_STYLE) -> ImageBrief:
    contents = [
        block("selected_scene", idea.model_dump(exclude={"inspired_by", "next_play"})),
        block("confirmed_material", material.model_dump()),
        block("reference_images", f"{n_refs}장 — 순서대로 the first image, the second image, ... 로 지칭"
              if n_refs else "0장 — 사진 없음. material_look만으로 소재를 그린다"),
    ]
    if voice:
        contents.append(block("child_voice", voice.model_dump()))
    parts = style_parts(style)
    if len(parts) > 2 and parts[2]:  # 그림체별 구도 지시 (예: clay_real은 사람을 크게)
        contents.append(block("framing", parts[2]))
    if fix_hint:
        contents.append(block("previous_attempt_feedback", fix_hint))
    contents.append("이 장면의 scene, composition, caption_ko를 작성하라.")
    return call_json(load_prompt("05_brief.md"), contents, ImageBrief, thinking="low")


# ── 6. 렌더링 ──────────────────────────────────────────────
def style_parts(style: str) -> list[str]:
    """prompts/styles/<style>.txt → [OPENING, STYLE, (FRAMING)]. '#' 줄은 주석, '---'로 나눈다.
    FRAMING이 있으면 ⑤ 브리프에 구도 지시로 전달된다."""
    raw = (PROMPTS / "styles" / f"{style}.txt").read_text(encoding="utf-8")
    raw = "\n".join(l for l in raw.splitlines() if not l.startswith("#"))
    return [part.strip() for part in raw.split("---")]


def load_style(style: str, play_type: str, channel: Optional[str]) -> tuple[str, str]:
    opening, body = style_parts(style)[:2]
    dim = channel in DIM_CHANNELS
    backdrop = "in a dim room" if dim else BACKDROPS.get(play_type, "soft neutral backdrop")
    opening = (opening.replace("{{BACKDROP}}", backdrop)
               .replace("{{BACKDROP_SKETCH}}", ", in a dimmed corner lit by a single light source" if dim else ""))
    return opening, body


def build_image_prompt(brief: ImageBrief, n_refs: int, style: str = IMAGE_STYLE,
                       play_type: str = "", channel: Optional[str] = None) -> str:
    # BAZE 이미지 API는 input_images 순서대로 "첫 번째 이미지", "두 번째 이미지"로 지칭하도록 안내함
    look = brief.material_look.strip().rstrip(".")
    if n_refs:
        names = ["the first image", "the second image", "the third image"][:n_refs]
        refs = names[0] if n_refs == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        fidelity = (f"The main material in this scene is the one shown in {refs} ({look}). "
                    "Keep its exact colors, surface texture, thickness, proportions and edge shapes, "
                    "at a believable real-world scale next to the children. "
                    "Draw it as the same physical material, only placed into the new scene.")
    else:  # 사진 없음: 텍스트 묘사가 유일한 근거
        fidelity = (f"The main material in this scene looks like this: {look}. "
                    "Draw it with exactly this appearance everywhere it appears, "
                    "at a believable real-world scale next to the children.")
    opening, style_text = load_style(style, play_type, channel)
    return load_prompt("06_render_template.txt", OPENING=opening, MATERIAL_FIDELITY=fidelity,
                       SCENE=brief.scene, COMPOSITION=brief.composition, STYLE=style_text)


def to_data_url(data: bytes, mime: str = "image/jpeg") -> str:
    # raw base64는 400으로 거절됨. 반드시 data:image/...;base64, 접두사 포함
    return f"data:{mime};base64," + base64.b64encode(data).decode()


@timed("⑥ 렌더링")
def render(prompt: str, material_photos: list[bytes]) -> tuple[bytes, str]:
    """참조 이미지는 '기업 소재 사진'만 넣는다. 사례 DB의 아동 사진·모듈 렌더링은 절대 넣지 않는다.
    요청 본문 25MB 제한(base64 포함) → 사진은 프론트/백엔드에서 긴 변 2000px 이하로 줄여서 보낼 것."""
    body = {
        "model": IMAGE_MODEL,
        "prompt": prompt,
        "aspect_ratio": IMAGE_ASPECT,
        "image_size": IMAGE_SIZE,
        "number_of_images": 1,
    }
    if material_photos:  # 값이 있으면 BAZE가 편집·합성 모드로 동작
        body["input_images"] = [to_data_url(p) for p in material_photos]
    resp = http.post(f"{BAZE_BASE}/images/generate/", json=body)
    if resp.status_code != 200:
        raise RuntimeError(f"BAZE 이미지 생성 실패 {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    if not data.get("data"):
        raise RuntimeError(f"이미지 없음 (status={data.get('status')}): {str(data)[:300]}")
    url = data["data"][0]["url"]  # Gemini 계열은 data:image/png;base64,... 로 옴
    if url.startswith("data:"):
        header, b64 = url.split(",", 1)
        mime = header[5:].split(";")[0] or "image/png"
        return base64.b64decode(b64), mime
    img = httpx.get(url, timeout=60.0)  # 다른 제공업체 모델로 바꿨을 때(HTTPS URL) 대비
    img.raise_for_status()
    return img.content, img.headers.get("content-type", "image/png")


# ── 7. 검수 ────────────────────────────────────────────────
@timed("⑦ 검수")
def verify(original: Optional[bytes], generated: bytes, brief: ImageBrief,
           generated_mime: str = "image/png", material: Optional[ConfirmedMaterial] = None,
           idea: Optional[Idea] = None, style: str = IMAGE_STYLE) -> Verification:
    first = (["(1) 원본 소재 사진:", img_part(original)] if original else
             ["(1) 소재 설명 (사진 없음):", block("material", material.model_dump() if material else "없음")])
    contents = [
        *first,
        "(2) 생성된 이미지:", img_part(generated, generated_mime),
        block("brief", brief.model_dump()),
        block("scene_info", {
            "use_shift": idea.use_shift if idea else None,
            "channel": idea.channel if idea else None,
            "constraints": material.constraints if material else [],
            "style": style,
        }),
        "일곱 항목을 검수하라.",
    ]
    v: Verification = call_json(load_prompt("07_verify.md"), contents, Verification,
                                thinking="low", media_high=True)
    v.passed = all(c.passed for c in v.checks)  # 모델의 종합 판정 대신 코드로 재계산
    return v


# ── 전체 흐름 (③~⑦) ─────────────────────────────────────────
@dataclass
class SceneResult:
    pick: TypePick
    brief: Optional[ImageBrief] = None
    image: Optional[bytes] = None
    image_mime: Optional[str] = None
    prompt: Optional[str] = None
    verification: Optional[Verification] = None
    attempts: int = 0
    error: Optional[str] = None  # 모든 시도가 예외로 끝났을 때 마지막 오류 (다른 장면은 정상 반환)


def make_scene(pick: TypePick, material: ConfirmedMaterial, photos: list[bytes],
               voices: list[ChildVoice] = (), style: str = IMAGE_STYLE) -> SceneResult:
    res = SceneResult(pick=pick)
    if pick.idea is None:
        return res
    voice = next((v for v in voices if v.id == pick.idea.from_voice), None)
    refs = photos[:3]  # 참조는 최대 3장: 소재가 가장 잘 보이는 사진을 앞에 두도록 프론트에서 정렬
    fix_hint = None
    for attempt in range(1 + MAX_RENDER_RETRY):
        res.attempts = attempt + 1
        try:
            brief = write_brief(pick.idea, material, len(refs), fix_hint, voice, style)
            prompt = build_image_prompt(brief, len(refs), style, pick.type, pick.idea.channel)
            image, mime = render(prompt, refs)
        except Exception as e:
            # 이미지 모델이 빈 응답·차단을 돌려주는 경우가 있다 (예: "No response parts returned").
            # 이 장면만 표현을 바꿔 다시 시도하고, 끝내 실패해도 다른 장면은 정상 반환한다.
            res.error = f"{type(e).__name__}: {e}"[:300]
            fix_hint = ("Describe the same activity again in simple, calm, everyday words, "
                        "with the children's hands at table or floor height.")
            continue
        res.brief, res.prompt, res.image, res.image_mime = brief, prompt, image, mime
        res.error = None
        try:
            res.verification = verify(refs[0] if refs else None, image, brief,
                                      mime, material, pick.idea, style)
        except Exception as e:  # 검수 호출 실패: 이미지는 살리고 미검수로 둔다
            res.error = f"검수 실패 — {type(e).__name__}: {e}"[:300]
            break
        if res.verification.passed:
            break
        fix_hint = res.verification.fix_hint
    return res


def generate_scenes(material: ConfirmedMaterial, photos: list[bytes],
                    creativity: str = "balanced", provocation: Optional[str] = None,
                    style: str = IMAGE_STYLE, types: tuple = ("탐색", "변형", "조합"),
                    avoid_channels: tuple = (), exclude_titles: tuple = ()) -> dict:
    mode = CREATIVITY[creativity]
    cases = select_cases(material, load_cases())
    voices = imagine_children(material, mode["voices"], provocation) if mode["voices"] else []
    ideas = ideate(material, cases, voices, mode["min_from"])
    scores = score(ideas, material, cases)
    picks = pick_best(ideas, scores, mode["w_surprise"], types=types,
                      avoid_channels=avoid_channels, exclude_titles=exclude_titles)
    return {"voices": voices, "ideas": ideas, "scores": scores,
            "scenes": render_picks(picks, material, photos, voices, style)}


def render_picks(picks: list[TypePick], material: ConfirmedMaterial, photos: list[bytes],
                 voices: list[ChildVoice] = (), style: str = IMAGE_STYLE) -> list[SceneResult]:
    """⑤ 브리프 → ⑥ 렌더링 → ⑦ 검수를 장면마다 병렬로 돌린다."""
    with ThreadPoolExecutor(max_workers=3) as ex:
        def run(p):
            SCENE.set(p.type)
            return make_scene(p, material, photos, voices, style)
        ctx = contextvars.copy_context()  # 스레드마다 TIMINGS 리스트를 공유하도록 복사해서 실행
        return list(ex.map(lambda p: ctx.copy().run(run, p), picks))


# ── 원스텝: 소재 입력 → 이미지 (사용자 확인 단계 생략) ─────────────
def auto_confirm(analysis: MaterialAnalysis, user_input: UserMaterialInput) -> ConfirmedMaterial:
    """② 사용자 확인을 코드로 대신한다: 사용자 입력은 모두, AI 추정은 confidence가 low가 아닌 것만 채택."""
    features = [ConfirmedFeature(label=f.label, detail=f.detail, origin="user")
                for f in analysis.user_provided]
    features += [ConfirmedFeature(label=f.label, detail=f.detail, origin="ai_confirmed")
                 for f in analysis.ai_estimated if f.confidence != "low"]
    constraints = [c.strip() for c in re.split(r"[,\n;/]", user_input.constraints or "") if c.strip()]
    return ConfirmedMaterial(name=user_input.name, features=features,
                             unverifiable=[u.item for u in analysis.unverifiable],
                             constraints=constraints, interest=user_input.interest)


def _start_timings() -> list:
    timings: list = []
    TIMINGS.set(timings)
    _T0.set(time.time())
    return timings


def generate_from_input(photos: list[bytes], user_input: UserMaterialInput,
                        creativity: str = "balanced", provocation: Optional[str] = None,
                        style: str = IMAGE_STYLE) -> dict:
    """소재 사진(선택) + 입력 → 텍스트 모델(분석·아이 시점·발산·채점·브리프) → 이미지 모델(장면 3장)."""
    timings = _start_timings()
    analysis = analyze_material(photos, user_input)
    material = auto_confirm(analysis, user_input)
    result = generate_scenes(material, photos, creativity, provocation, style)
    return {"analysis": analysis, "material": material, **result, "timings": timings}


def regenerate_types(material: ConfirmedMaterial, photos: list[bytes], types: tuple,
                     avoid_channels: tuple = (), exclude_titles: tuple = (),
                     creativity: str = "balanced", provocation: Optional[str] = None,
                     style: str = IMAGE_STYLE, saved: Optional[dict] = None) -> dict:
    """이전 실행의 확인된 소재 정보로 지정한 유형의 장면을 새 아이디어로 만든다(① 분석은 건너뜀).

    saved={"voices","ideas","scores"}(이전 실행의 후보 12개와 점수)를 주면 먼저 그 후보 중
    아직 쓰지 않은 다음 순위 후보를 골라 ②.5~④를 건너뛴다(브리프·렌더링·검수만, 약 1~2분).
    남은 후보가 없으면 아이 시점 → 발산 → 채점을 새로 돌린다.
    어느 쪽이든 남겨 둘 장면과 채널이 겹치지 않게 하고, 이미 쓴 제목은 다시 고르지 않는다."""
    timings = _start_timings()
    if saved and saved.get("ideas") and saved.get("scores"):
        picks = pick_best(saved["ideas"], saved["scores"], CREATIVITY[creativity]["w_surprise"], types=types,
                          avoid_channels=avoid_channels, exclude_titles=exclude_titles)
        if all(p.idea for p in picks):
            scenes = render_picks(picks, material, photos, saved["voices"], style)
            return {"material": material, "voices": saved["voices"], "ideas": saved["ideas"],
                    "scores": saved["scores"], "scenes": scenes, "timings": timings, "reused_candidates": True}
    result = generate_scenes(material, photos, creativity, provocation, style,
                             types=types, avoid_channels=avoid_channels, exclude_titles=exclude_titles)
    return {"material": material, **result, "timings": timings, "reused_candidates": False}


def rerender(material: ConfirmedMaterial, photos: list[bytes], picks: list[TypePick],
             saved: dict, style: str = IMAGE_STYLE) -> dict:
    """아이디어는 그대로 두고 그림만 다시 그린다: ⑤ 브리프 → ⑥ 렌더링 → ⑦ 검수."""
    timings = _start_timings()
    scenes = render_picks(picks, material, photos, saved["voices"], style)
    return {"material": material, **saved, "scenes": scenes, "timings": timings}
