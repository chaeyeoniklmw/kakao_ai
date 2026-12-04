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
import logging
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

# 단계별 thinking 수준 (low | medium | high). 창의성과 시간의 균형:
# - ②.5 아이 시점: high. 대신 ① 분석과 동시에 돌려 기다리는 시간을 겹친다 (사용자 입력 + 사진으로 바로 시작)
# - ③ 발산: medium. 유형별 3개 호출로 나눠 동시에 돌린다 (PARALLEL_IDEATE). high는 호출 하나가 130초까지
#   늘어져 전체를 붙잡았다. 엉뚱함은 아이 시점(high)과 유형별 아이 배정, 엄격한 채점이 맡는다
# - ④ 채점: medium. 유형별 4개씩만 채점하므로 low와 시간 차이가 작고, low는 흔한 놀이에도 놀라움 점수를 후하게 줬다
THINKING = {
    "voices": os.getenv("THINKING_VOICES", "high"),    # ②.5 아이 시점
    "ideate": os.getenv("THINKING_IDEATE", "medium"),  # ③ 발산
    "score":  os.getenv("THINKING_SCORE", "medium"),   # ④ 채점
}
# ③④를 유형(탐색·변형·조합)별 3개 호출로 나눠 동시에 실행한다. 0이면 예전처럼 한 번에 12개 생성·채점.
PARALLEL_IDEATE = os.getenv("PARALLEL_IDEATE", "1") != "0"      # prompts/styles/<이름>.txt — clay(기본) | sketch

# 그림체가 clay일 때 놀이 유형별 고정 배경색: 글을 읽지 않아도 세 장면의 유형이 구분된다.
# 빛·그림자 채널은 어두운 공간이 필요해 예외로 dim room.
BACKDROPS = {"탐색": "pale lavender backdrop", "변형": "soft peach backdrop", "조합": "soft butter-yellow backdrop"}
DIM_CHANNELS = {"빛", "그림자"}

N_PER_TYPE = 4            # ③ 유형당 후보 수 → 총 12개
TYPE_PREFIX = {"탐색": "E", "변형": "T", "조합": "C"}  # 아이디어 id 접두어

# 창의성 모드: API의 creativity 값으로 고른다.
#   voices        ②.5 아이 시점 발산에서 만들 아이 수 (0이면 단계 생략)
#   min_from      ③ 유형마다 아이 관찰 기록에서 출발해야 하는 아이디어 수
#   w_surprise    ④ surprise(아이의 논리) 점수 가중치
CREATIVITY = {
    "safe":     {"voices": 0, "min_from": 0, "w_surprise": 0},  # 검증된 패턴 위주, 가장 빠름
    "balanced": {"voices": 6, "min_from": 2, "w_surprise": 2},  # 기본값. 유형마다 아이 2명씩 맡는다
    "wild":     {"voices": 9, "min_from": 3, "w_surprise": 4},  # 어른이 상상 못한 놀이를 적극 선택. 유형마다 3명
}
MAX_RENDER_RETRY = int(os.getenv("MAX_RENDER_RETRY", "1"))  # ⑦ 검수 실패 시 재생성 횟수 (1회 = 약 30~40초 추가)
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
log_time = logging.getLogger("jawon.timing")  # 서버 콘솔에 단계별 소요 시간을 실시간으로 찍는다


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
                sec = round(time.time() - start, 1)
                log = TIMINGS.get()
                rel = round(start - _T0.get(), 1) if log is not None else None
                if log is not None:
                    with _LOCK:
                        log.append({"step": step, "scene": SCENE.get(), "ok": ok,
                                    "start": rel, "seconds": sec})
                scene = f"[{SCENE.get()}] " if SCENE.get() else ""
                at = f" (요청 시작 후 +{rel}초에 시작)" if rel is not None else ""
                log_time.info("⏱ %s%s %.1f초%s%s", scene, step, sec, "" if ok else " ✗실패", at)
        return wrapper
    return deco


SCENE_STEPS = {"⑤ 브리프", "⑥ 렌더링", "⑦ 검수"}  # 장면(이미지) 단계. 나머지는 그림 전 텍스트 단계


def start_timing() -> list:
    """요청 하나의 시간 측정을 시작한다. 반환된 리스트에 @timed 단계가 끝날 때마다 한 줄씩 쌓인다."""
    timings: list = []
    TIMINGS.set(timings)
    _T0.set(time.time())
    return timings


def summarize_timings(timings: list, total: float) -> dict:
    """단계별 기록을 읽기 쉬운 요약으로 만든다.
    - text_phase_seconds: 그림 전 텍스트 단계(①~④, ③④는 유형별 병렬)가 끝난 시점
    - image_phase_seconds: 그 뒤 장면 3개(⑤⑥⑦, 병렬)가 끝날 때까지
    - by_step: 단계별 호출 수·합계·최대 (장면 3개는 병렬이라 합계가 실제 경과보다 클 수 있음)
    - by_scene: 장면(유형)별 실제 경과 시간"""
    steps: dict = {}
    for t in timings:
        s = steps.setdefault(t["step"], {"step": t["step"], "calls": 0, "seconds": 0.0, "max": 0.0, "failed": 0})
        s["calls"] += 1
        s["seconds"] = round(s["seconds"] + t["seconds"], 1)
        s["max"] = max(s["max"], t["seconds"])
        s["failed"] += 0 if t["ok"] else 1
    common = [t["start"] + t["seconds"] for t in timings if t["step"] not in SCENE_STEPS]
    text_end = round(max(common), 1) if common else 0.0
    scenes: dict = {}
    for t in timings:
        if t["scene"] and t["step"] in SCENE_STEPS:
            sc = scenes.setdefault(t["scene"], {"first": t["start"], "end": 0.0})
            sc["first"] = min(sc["first"], t["start"])
            sc["end"] = max(sc["end"], t["start"] + t["seconds"])
    return {
        "total_seconds": round(total, 1),
        "text_phase_seconds": text_end,
        "image_phase_seconds": round(max(total - text_end, 0), 1) if scenes else 0.0,
        "by_step": list(steps.values()),
        "by_scene": {k: round(v["end"] - v["first"], 1) for k, v in scenes.items()},
    }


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
    if not photos and not user_input.has_material_info():
        raise ValueError("사진이 없으면 소재 이름, 색상, 형태, 물성 중 하나는 입력해야 합니다")
    contents: list = [block("user_input", user_input.for_prompt() or "입력 없음")]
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
def imagine_children(material, n: int, provocation: Optional[str] = None,
                     photos: list[bytes] = ()) -> list[ChildVoice]:
    """서로 다른 기질의 아이 n명이 소재를 처음 만나는 장면을 관찰 기록처럼 상상한다.
    어른 기획자의 '용도' 중심 발상을 깨기 위해 ③ 발산과 별도 호출로 분리한다.
    material이 UserMaterialInput이면 ① 분석을 기다리지 않고 사용자 입력 + 사진(대표 1장)으로 바로 시작한다."""
    if isinstance(material, UserMaterialInput):
        contents = [block("material_input", material.for_prompt())]
        if photos:
            contents += ["[소재 사진]", img_part(photos[0])]
    else:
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
           voices: list[ChildVoice] = (), min_from_voices: int = 0,
           play_type: Optional[str] = None, assigned: list[str] = ()) -> list[Idea]:
    """play_type을 주면 그 유형만 N_PER_TYPE개 만든다 (유형별 병렬 실행용). None이면 세 유형 모두.
    assigned: 이 유형이 출발점으로 맡은 아이 기록 id. 유형마다 다른 아이를 맡겨 세 유형이 같은 발상에 몰리지 않게 한다."""
    contents = [
        block("confirmed_material", material.model_dump()),
        block("case_library", [c.model_dump(exclude={"media"}) for c in cases]),
    ]
    if voices:
        contents.append(block("child_voices", [v.model_dump() for v in voices]))
    if assigned:
        contents.append(block("assigned_voices", list(assigned)))
    if play_type:
        contents.append(block("target_type", play_type))
        contents.append(f"{play_type} 유형의 아이디어만 정확히 {N_PER_TYPE}개 만들어라. 다른 유형은 만들지 않는다.")
        n_total = N_PER_TYPE
    else:
        contents.append(f"탐색, 변형, 조합 유형마다 정확히 {N_PER_TYPE}개씩, 총 {N_PER_TYPE * 3}개의 아이디어를 만들어라.")
        n_total = N_PER_TYPE * 3
    system = load_prompt("03_ideate.md", N_PER_TYPE=N_PER_TYPE, N_TOTAL=n_total,
                         MIN_FROM_VOICES=min_from_voices)
    result: IdeaSet = call_json(system, contents, IdeaSet, thinking=THINKING["ideate"], model=IDEA_MODEL)
    ideas = result.ideas
    if play_type:  # 유형 꼬리표와 id를 코드로 맞춘다 (병렬 호출끼리 id가 겹치지 않게)
        prefix = TYPE_PREFIX[play_type]
        ideas = [i.model_copy(update={"type": play_type, "id": f"{prefix}{n}"})
                 for n, i in enumerate(ideas[:N_PER_TYPE], 1)]
    return ideas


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


def eligible(ideas: list[Idea], scores: list[Score], play_type: str, w_surprise: int) -> list[tuple]:
    """선택 조건을 통과한 (아이디어, 점수)를 합계 높은 순으로."""
    by_id = {s.idea_id: s for s in scores}
    cands = [(i, by_id[i.id]) for i in ideas
             if i.type == play_type and i.id in by_id and by_id[i.id].type_fit > 1
             and by_id[i.id].feasible and not by_id[i.id].violates_constraint
             and total_of(by_id[i.id], w_surprise) >= MIN_TOTAL]
    cands.sort(key=lambda p: (total_of(p[1], w_surprise), p[1].material_specificity), reverse=True)
    return cands


def backups_for(picks: list[TypePick], ideas: list[Idea], scores: list[Score], w_surprise: int) -> dict:
    """유형별 예비 후보: 이미지 모델이 그림을 거부하면 같은 유형의 다음 순위로 바꿔 그린다.
    다른 두 장면과 감각 채널이 겹치지 않는 것만."""
    out = {}
    for p in picks:
        others = {q.idea.channel for q in picks if q is not p and q.idea}
        out[p.type] = [TypePick(type=p.type, idea=i, total=total_of(sc, w_surprise), reason=sc.reason,
                                improvement=sc.improvement)
                       for i, sc in eligible(ideas, scores, p.type, w_surprise)
                       if (p.idea is None or i.id != p.idea.id) and i.channel not in others]
    return out


def pick_best(ideas: list[Idea], scores: list[Score], w_surprise: int = 2,
              top_k: int = 4) -> list[TypePick]:
    """유형별 1개씩 고르되, 세 장면의 감각 채널이 서로 다르도록 조합 전체의 합계를 최대화한다.
    feasible=False(특수 장비 필요)나 violates_constraint=True(알려진 제약 위반)는 제외."""
    types = ("탐색", "변형", "조합")
    pools = [eligible(ideas, scores, t, w_surprise)[:top_k] or [None] for t in types]

    def combo_key(combo):
        chosen = [c for c in combo if c]
        distinct = len({c[0].channel for c in chosen}) == len(chosen)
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
               voices: list[ChildVoice] = (), style: str = IMAGE_STYLE,
               backups: list[TypePick] = ()) -> SceneResult:
    res = SceneResult(pick=pick)
    if pick.idea is None:
        return res
    backups = list(backups)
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
            # 같은 장면을 다시 그려도 대개 또 막히므로, 같은 유형의 다음 순위 아이디어로 바꿔 그린다.
            # 예비 후보가 없으면 표현만 바꿔 다시 시도한다. 끝내 실패해도 다른 장면은 정상 반환한다.
            res.error = f"{type(e).__name__}: {e}"[:300]
            if backups:
                pick = backups.pop(0)
                res.pick = pick
                voice = next((v for v in voices if v.id == pick.idea.from_voice), None)
                fix_hint = None
                log_time.info("↪ [%s] 그림 생성 거부 → 다음 후보로 교체: %s", pick.type, pick.idea.title)
            else:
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


def _ideate_and_score(material, cases, voices, min_from, play_type, assigned):
    """유형 하나의 ③ 발산 → ④ 채점. 세 유형이 동시에 돈다."""
    SCENE.set(play_type)
    ideas = ideate(material, cases, voices, min_from, play_type, assigned)
    return ideas, score(ideas, material, cases)


def assign_voices(voices: list[ChildVoice]) -> dict:
    """아이 기록을 유형별로 나눠 맡긴다 (V1→탐색, V2→변형, V3→조합, V4→탐색 ...).
    병렬 호출은 서로를 볼 수 없어, 나누지 않으면 세 유형이 가장 눈에 띄는 아이 한 명에게 몰린다."""
    types = list(TYPE_PREFIX)
    return {t: [v.id for v in voices[k::3]] for k, t in enumerate(types)}


def generate_scenes(material: ConfirmedMaterial, photos: list[bytes],
                    creativity: str = "balanced", provocation: Optional[str] = None,
                    style: str = IMAGE_STYLE, voices: Optional[list[ChildVoice]] = None) -> dict:
    """③~⑦. PARALLEL_IDEATE이면 ③④를 유형별로 동시에 돌린다. 세 유형이 모두 채점된 뒤에 pick_best가
    세 장면의 감각 채널이 겹치지 않는 조합을 고르고, ⑤~⑦은 장면 3개를 동시에 그린다.
    voices를 주면(① 분석과 동시에 미리 만든 경우) ②.5를 다시 부르지 않는다."""
    mode = CREATIVITY[creativity]
    cases = select_cases(material, load_cases())
    if voices is None:
        voices = imagine_children(material, mode["voices"], provocation) if mode["voices"] else []
    ctx = contextvars.copy_context()  # 스레드마다 TIMINGS 리스트를 공유하도록 복사해서 실행
    if PARALLEL_IDEATE:
        lanes = assign_voices(voices)
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = [ex.submit(ctx.copy().run, _ideate_and_score, material, cases, voices, mode["min_from"], t,
                              lanes[t]) for t in TYPE_PREFIX]
            parts = [f.result() for f in futs]
        ideas = [i for p in parts for i in p[0]]
        scores = [s for p in parts for s in p[1]]
    else:
        ideas = ideate(material, cases, voices, mode["min_from"])
        scores = score(ideas, material, cases)
    picks = pick_best(ideas, scores, mode["w_surprise"])

    backups = backups_for(picks, ideas, scores, mode["w_surprise"])

    def run(p):
        SCENE.set(p.type)
        return make_scene(p, material, photos, voices, style, backups.get(p.type, []))

    with ThreadPoolExecutor(max_workers=3) as ex:  # 유형 3개 병렬 렌더링
        scenes = list(ex.map(lambda p: ctx.copy().run(run, p), picks))
    return {"voices": voices, "ideas": ideas, "scores": scores, "scenes": scenes}


# ── 원스텝: 소재 입력 → 이미지 (사용자 확인 단계 생략) ─────────────
def auto_confirm(analysis: MaterialAnalysis, user_input: UserMaterialInput) -> ConfirmedMaterial:
    """② 사용자 확인을 코드로 대신한다: 사용자 입력은 모두, AI 추정은 confidence가 low가 아닌 것만 채택."""
    features = [ConfirmedFeature(label=f.label, detail=f.detail, origin="user")
                for f in analysis.user_provided]
    features += [ConfirmedFeature(label=f.label, detail=f.detail, origin="ai_confirmed")
                 for f in analysis.ai_estimated if f.confidence != "low"]
    # "/"는 "1/2", "가루/먼지"처럼 한 항목 안에서도 쓰여서 구분자로 쓰지 않는다
    constraints = [c.strip() for c in re.split(r"[,\n;]", user_input.constraints or "") if c.strip()]
    return ConfirmedMaterial(name=user_input.name, prior_use=user_input.prior_use, features=features,
                             unverifiable=[u.item for u in analysis.unverifiable],
                             constraints=constraints, interest=user_input.interest)


def generate_from_input(photos: list[bytes], user_input: UserMaterialInput,
                        creativity: str = "balanced", provocation: Optional[str] = None,
                        style: str = IMAGE_STYLE) -> dict:
    """소재 사진(선택) + 입력 → 텍스트 모델(분석·아이 시점·발산·채점·브리프) → 이미지 모델(장면 3장)."""
    timings = start_timing()
    n_voices = CREATIVITY[creativity]["voices"]
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=2) as ex:  # ① 분석과 ②.5 아이 시점을 동시에
        f_voices = (ex.submit(ctx.copy().run, imagine_children, user_input, n_voices, provocation, photos)
                    if n_voices else None)
        analysis = analyze_material(photos, user_input)
        voices = f_voices.result() if f_voices else []
    material = auto_confirm(analysis, user_input)
    result = generate_scenes(material, photos, creativity, provocation, style, voices=voices)
    return {"analysis": analysis, "material": material, **result, "timings": timings}
