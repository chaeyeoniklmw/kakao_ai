"""FastAPI AI 서버. Spring Boot 백엔드가 이 엔드포인트를 호출한다.

실행: pip install fastapi uvicorn python-multipart google-genai pydantic
      uvicorn app:app --port 8000
"""
from __future__ import annotations

import base64
import io
import json
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps

import pipeline
from schemas import (CaseCard, ChildVoice, ConfirmedMaterial, Idea, MaterialAnalysis, MaterialKind, PropertyKind,
                     Score, ShapeKind, TypePick, UserMaterialInput)

app = FastAPI(title="자원도감 AI")


def _openapi():
    """Swagger UI는 OAS 3.1 스키마의 파일 배열(contentMediaType)을 파일 선택기로 그리지 않는다.
    문서를 3.0 표기(format: binary)로 바꿔 /docs에서 사진을 바로 올릴 수 있게 한다. 요청 처리에는 영향 없음."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes, openapi_version="3.0.3")

    def walk(node):
        if isinstance(node, dict):
            if node.get("contentMediaType") == "application/octet-stream":
                node.pop("contentMediaType")
                node["format"] = "binary"
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(schema)
    app.openapi_schema = schema
    return schema


app.openapi = _openapi

BASE = Path(__file__).parent
OUTPUTS = BASE / "outputs"  # /generate 결과(이미지 + 전체 로그)를 실행마다 폴더로 저장
OUTPUTS.mkdir(exist_ok=True)
app.mount("/outputs", StaticFiles(directory=OUTPUTS), name="outputs")


@app.get("/", include_in_schema=False)
def index():
    """테스트용 웹 화면: 소재 입력 → 놀이 장면 이미지 3장."""
    return FileResponse(BASE / "static" / "index.html")


ALLOWED = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
MAX_SIDE = 2000  # 긴 변 상한(px). 큰 원본은 요청 크기·전송 시간만 늘리고 결과는 같다

try:  # HEIC/HEIF(아이폰 사진) 디코더. 없으면 HEIC만 400으로 거절된다
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass


def normalize_photo(raw: bytes) -> bytes:
    """업로드 사진을 하나의 형식으로 맞춘다: EXIF 방향 보정 → 긴 변 2000px 이하 → RGB JPEG.
    파이프라인·저장 파일(input_N.jpg)·재생성이 모두 JPEG를 전제로 하므로 여기서 한 번만 변환한다."""
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode != "RGB":
            im = im.convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        return buf.getvalue()


async def read_photos(files: list[UploadFile]) -> list[bytes]:
    out = []
    for f in files:
        if f.content_type not in ALLOWED:
            raise HTTPException(400, f"지원하지 않는 형식: {f.content_type}")
        raw = await f.read()
        try:
            out.append(await run_in_threadpool(normalize_photo, raw))
        except Exception as e:  # 손상 파일, HEIC 디코더 없음 등
            raise HTTPException(400, f"이미지를 읽을 수 없습니다 ({f.filename}): {type(e).__name__}") from e
    return out


@app.post("/generate", tags=["생성"])
async def generate(
    request: Request,
    photos: list[UploadFile] = File(default=[], description="1. 사진 등록: 소재 사진 0~5장. 첫 장이 대표 사진, 이미지 참조는 앞 3장"),
    name: str = Form(..., description="소재 이름 (예: 종이관)"),
    original_use: str = Form(..., description="기존 쓰임 (예: 원단을 감는 데 사용했어요)"),
    material_type: list[MaterialKind] = Form(..., description="재질 (복수 선택 가능)"),
    shape: list[ShapeKind] = Form(..., description="형태 (복수 선택 가능)"),
    size: str = Form(..., description="크기 및 두께 (예: 지름 약 8cm, 길이 30~60cm, 두께 약 3mm)"),
    color: str = Form(..., description="색상 (예: 갈색)"),
    properties: list[PropertyKind] = Form(..., description="물성 및 특징 (복수 선택 가능)"),
    interest: str = Form(..., description="알아보고 싶은 활용 (예: 유아 놀이 프로그램). 조합 장면의 인원·규모에 반영"),
    constraints: str = Form(..., description="기타 특이사항 및 제약 (예: 자르면 가루가 날림). 쉼표로 여러 개, 어기는 활동은 제외. 없으면 '없음'"),
    style: Literal["clay", "clay_real", "sketch"] = Form(pipeline.IMAGE_STYLE, description="(고급) 그림체. 기본 clay_real"),
    creativity: Literal["safe", "balanced", "wild"] = Form("balanced", description="(고급) safe: 빠름 / balanced: 아이 시점 4명(기본) / wild: 6명 + 놀라움 가중"),
    provocation: Optional[str] = Form(None, description="(고급) 교사가 아이들에게 던지는 질문 (예: 이 원단이 살아 있다면?)"),
):
    """**생성: 소재 입력 → 놀이 장면 이미지 3장(탐색·변형·조합).**

    입력은 소재 입력 화면과 같다 (사진 등록 + 소재 이름·기존 쓰임·재질·형태·크기 및 두께·색상·물성 및 특징·
    알아보고 싶은 활용·기타 특이사항 및 제약). 재질·형태·물성은 같은 키를 여러 번 보내 복수 선택한다.
    내부 흐름: 텍스트 모델(분석 → 아이 시점 → 아이디어 발산 → 채점 → 브리프) → 이미지 모델(렌더링 → 검수). 3~5분.
    결과는 `outputs/<run_id>/`에 저장되고, 응답의 `run_id`로 다시 만들기를 요청한다."""
    data = await read_photos([p for p in photos if p.filename])  # Swagger에서 빈 파일 칸이 넘어오는 경우 제외
    user = UserMaterialInput(name=name, original_use=original_use, material_type=list(material_type),
                             shape=list(shape), size=size, color=color, properties=list(properties),
                             interest=interest, constraints=None if constraints.strip() in ("", "없음") else constraints)
    return await run_and_save(request, data, user, creativity, provocation, style)


async def run_and_save(request: Request, data: list[bytes], user: UserMaterialInput, creativity: str,
                       provocation: Optional[str], style: str, regenerated_from: Optional[str] = None) -> dict:
    """모델을 처음부터 끝까지 한 번 돌리고, 결과를 outputs/<run_id>/에 새 폴더로 저장한다."""
    t0 = time.time()
    result = await call(pipeline.generate_from_input, data, user, creativity, provocation, style)
    return save_run(request, t0, data, user, creativity, provocation, style, result,
                    analysis=result["analysis"].model_dump(), regenerated_from=regenerated_from,
                    mode="full" if regenerated_from else None)


def scene_dict(s, voices: dict, url: Optional[str]) -> dict:
    """파이프라인의 장면 결과(SceneResult)를 API 응답용 dict로 바꾼다."""
    idea = s.pick.idea
    return {
        "type": s.pick.type,
        "title": idea.title if idea else None,
        "use_shift": idea.use_shift if idea else None,
        "channel": idea.channel if idea else None,
        "made_thing": idea.made_thing if idea else None,
        "child_logic": idea.child_logic if idea else None,
        "child_says": voices[idea.from_voice].says if idea and idea.from_voice in voices else None,
        "caption": (s.brief.caption_ko if s.brief else
                    "이미지를 만들지 못했습니다. 다시 시도해 주세요." if s.error else s.pick.reason),
        "image_url": url,
        "verified": s.verification.passed if s.verification else None,
        "attempts": s.attempts,
        "error": s.error,
        "next_play": idea.next_play if idea else None,
        "check_before_use": idea.check_before_use if idea else [],
    }


def save_run(request: Request, t0: float, data: list[bytes], user: UserMaterialInput, creativity: str,
             provocation: Optional[str], style: str, result: dict, analysis: Optional[dict],
             regenerated_from: Optional[str] = None, regenerated_types: Optional[list[str]] = None,
             kept: Optional[tuple[Path, list[dict]]] = None, prev_used: Optional[dict] = None,
             mode: Optional[str] = None) -> dict:
    """결과를 outputs/<run_id>/에 새 폴더로 저장한다.
    kept=(이전 폴더, 이전 장면 dict 목록)이면 그 장면은 이미지를 복사해 그대로 남긴다(유형별 다시 만들기)."""
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]  # 동시·연속 요청이 같은 초에 끝나도 겹치지 않게
    out = OUTPUTS / run_id
    out.mkdir()
    for i, p in enumerate(data, 1):
        (out / f"input_{i}.jpg").write_bytes(p)

    base_url = str(request.base_url).rstrip("/")
    voices = {v.id: v for v in result["voices"]}
    w = pipeline.CREATIVITY[creativity]["w_surprise"]
    full = []  # result.json에 남길 장면 (이미지 프롬프트·검수 내역 포함)
    for s in result["scenes"]:
        url = None
        if s.image:
            ext = "png" if "png" in (s.image_mime or "") else "jpg"
            fname = f"{s.pick.type}.{ext}"
            (out / fname).write_bytes(s.image)
            url = f"{base_url}/outputs/{run_id}/{fname}"
        full.append({**scene_dict(s, voices, url), "image_prompt": s.prompt,
                     "verification": s.verification.model_dump() if s.verification else None})
    if kept:
        src_dir, old_scenes = kept
        for sc in old_scenes:
            sc = dict(sc)
            img = next(src_dir.glob(f"{sc['type']}.*"), None)
            if img:
                shutil.copy(img, out / img.name)
                sc["image_url"] = f"{base_url}/outputs/{run_id}/{img.name}"
            sc["kept_from"] = src_dir.name
            full.append(sc)
    order = {"탐색": 0, "변형": 1, "조합": 2}
    full.sort(key=lambda sc: order.get(sc["type"], 9))
    used = {t: list(v) for t, v in (prev_used or {}).items()}
    for sc in full:
        if sc.get("title") and sc["title"] not in used.setdefault(sc["type"], []):
            used[sc["type"]].append(sc["title"])

    log = {
        "run_id": run_id,
        "regenerated_from": regenerated_from,
        "regenerated_types": regenerated_types,
        "mode": mode,
        "seconds": round(time.time() - t0),
        "input": user.model_dump(exclude_none=True),
        "photos": len(data),
        "creativity": creativity,
        "provocation": provocation,
        "style": style,
        "thinking": pipeline.THINKING,
        "timings": result.get("timings", []),
        "child_voices": [v.model_dump() for v in result["voices"]],
        "analysis": analysis,
        "confirmed_material": result["material"].model_dump(),
        "ideas": [i.model_dump() for i in result["ideas"]],
        "scores": [{**s.model_dump(), "total": pipeline.total_of(s, w)} for s in result["scores"]],
        "scenes": full,
        "used_titles": used,
    }
    (out / "result.json").write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")

    public = [{k: v for k, v in sc.items() if k not in ("image_prompt", "verification")} for sc in full]
    return {"run_id": run_id, "regenerated_from": regenerated_from, "regenerated_types": regenerated_types,
            "mode": mode, "seconds": log["seconds"], "photos": len(data), "creativity": creativity, "style": style,
            "scenes": public,
            "log_url": f"{base_url}/outputs/{run_id}/result.json"}


def load_run(run_id: str) -> tuple[Path, dict, list[bytes]]:
    src = OUTPUTS / run_id
    if "/" in run_id or ".." in run_id or not (src / "result.json").is_file():
        raise HTTPException(404, f"실행 기록을 찾을 수 없습니다: {run_id}")
    prev = json.loads((src / "result.json").read_text(encoding="utf-8"))
    data = [p.read_bytes() for p in sorted(src.glob("input_*.jpg"), key=lambda p: int(p.stem.split("_")[1]))]
    return src, prev, data


def saved_material(prev: dict) -> Optional[ConfirmedMaterial]:
    return ConfirmedMaterial(**prev["confirmed_material"]) if prev.get("confirmed_material") else None


def saved_candidates(prev: dict) -> dict:
    """이전 실행에 저장된 아이 시점·후보 12개·점수를 모델 객체로 되살린다."""
    return {"voices": [ChildVoice(**v) for v in prev.get("child_voices", [])],
            "ideas": [Idea(**i) for i in prev.get("ideas", [])],
            "scores": [Score(**sc) for sc in prev.get("scores", [])]}


def used_titles(prev: dict) -> dict[str, list[str]]:
    """이 실행 줄기에서 유형별로 이미 쓴 제목 (유형별 재생성을 여러 번 해도 같은 후보로 돌아가지 않게)."""
    used = {t: list(v) for t, v in (prev.get("used_titles") or {}).items()}
    for sc in prev.get("scenes", []):
        if sc.get("title") and sc["title"] not in used.setdefault(sc["type"], []):
            used[sc["type"]].append(sc["title"])
    return used


async def call(fn, *args, **kwargs):
    """동기 모델 호출을 스레드 풀에서 실행한다(서버의 다른 요청이 막히지 않게). 게이트웨이 오류는 502로."""
    try:
        return await run_in_threadpool(fn, *args, **kwargs)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}") from e


def prev_settings(prev: dict) -> tuple[UserMaterialInput, str, Optional[str], str]:
    return (UserMaterialInput(**prev.get("input", {})), prev.get("creativity", "balanced"),
            prev.get("provocation"), prev.get("style", pipeline.IMAGE_STYLE))


@app.post("/regenerate/{run_id}", tags=["생성"])
async def regenerate(request: Request, run_id: str):
    """**재생성(전체): 같은 입력으로 장면 3장을 새 아이디어로 다시 만들기.**

    이전 실행(`run_id`)의 입력값·사진을 쓴다. ① 분석은 이전 결과(확인된 소재 정보)를 재사용하고,
    ②.5 아이 시점 → ③ 발산 → ④ 채점 → ⑤~⑦ 렌더링·검수를 새로 돌린다. 결과는 새 `run_id` 폴더에 저장되고
    원래 결과는 그대로 남는다. (확인된 소재 정보가 없는 예전 기록은 ① 분석부터 돌린다)"""
    _, prev, data = load_run(run_id)
    user, creativity, provocation, style = prev_settings(prev)
    material = saved_material(prev)
    if material is None:
        return await run_and_save(request, data, user, creativity, provocation, style, regenerated_from=run_id)
    t0 = time.time()
    result = await call(pipeline.regenerate_types, material, data, ("탐색", "변형", "조합"),
                        creativity=creativity, provocation=provocation, style=style)
    return save_run(request, t0, data, user, creativity, provocation, style, result,
                    analysis=prev.get("analysis"), regenerated_from=run_id, regenerated_types=["탐색", "변형", "조합"],
                    mode="new_ideas")


@app.post("/regenerate/{run_id}/{play_type}", tags=["생성"])
async def regenerate_one(request: Request, run_id: str, play_type: Literal["탐색", "변형", "조합"],
                         additional_prompt: Optional[str] = None):
    """**재생성(유형별): 한 장면만 다른 아이디어로 바꾸기.** 나머지 두 장면은 그대로 둔다.

    이전 실행에 저장된 후보 12개와 점수에서 그 유형의 다음 순위 후보를 골라 ⑤ 브리프 → ⑥ 렌더링 → ⑦ 검수만 돌린다
    (약 1~2분). 새 장면은 남은 두 장면과 감각 채널이 겹치지 않고, 이 실행 줄기에서 이미 쓴 제목은 고르지 않는다.
    쓸 수 있는 후보가 다 떨어지면 아이 시점 → 발산 → 채점을 새로 돌린다(4~5분)."""
    src, prev, data = load_run(run_id)
    material = saved_material(prev)
    if material is None:
        raise HTTPException(409, "이 실행 기록에는 확인된 소재 정보가 없어 한 유형만 다시 만들 수 없습니다. 전체 재생성을 쓰세요.")
    user, creativity, provocation, style = prev_settings(prev)
    extra = (additional_prompt or "").strip()
    if extra:
        prompt_note = "재생성 추가 조건: " + extra
        provocation = "\n".join(part for part in (provocation, prompt_note) if part)
    kept = [sc for sc in prev.get("scenes", []) if sc.get("type") != play_type]
    used = used_titles(prev)
    t0 = time.time()
    result = await call(pipeline.regenerate_types, material, data, (play_type,),
                        avoid_channels=tuple(sc["channel"] for sc in kept if sc.get("channel")),
                        exclude_titles=tuple(used.get(play_type, [])),
                        creativity=creativity, provocation=provocation, style=style, saved=None if extra else saved_candidates(prev))
    return save_run(request, t0, data, user, creativity, provocation, style, result,
                    analysis=prev.get("analysis"), regenerated_from=run_id, regenerated_types=[play_type],
                    kept=(src, kept), prev_used=used,
                    mode="next_candidate" if result.get("reused_candidates") else "new_ideas")


async def rerender_run(request: Request, run_id: str, types: tuple):
    src, prev, data = load_run(run_id)
    material = saved_material(prev)
    cands = saved_candidates(prev)
    if material is None or not cands["ideas"]:
        raise HTTPException(409, "이 실행 기록에는 아이디어가 저장되어 있지 않아 그림만 다시 그릴 수 없습니다.")
    user, creativity, provocation, style = prev_settings(prev)
    by_key = {(i.type, i.title): i for i in cands["ideas"]}
    picks = []
    for sc in prev.get("scenes", []):
        idea = by_key.get((sc.get("type"), sc.get("title")))
        if sc.get("type") in types and idea:
            picks.append(TypePick(type=sc["type"], idea=idea, total=None, reason=sc.get("caption") or ""))
    if not picks:
        raise HTTPException(409, f"{', '.join(types)} 장면의 아이디어를 실행 기록에서 찾지 못했습니다.")
    done = {p.type for p in picks}
    kept = [sc for sc in prev.get("scenes", []) if sc.get("type") not in done]
    t0 = time.time()
    result = await call(pipeline.rerender, material, data, picks, cands, style)
    return save_run(request, t0, data, user, creativity, provocation, style, result,
                    analysis=prev.get("analysis"), regenerated_from=run_id, regenerated_types=sorted(done),
                    kept=(src, kept) if kept else None, prev_used=used_titles(prev), mode="rerender")


@app.post("/rerender/{run_id}", tags=["생성"])
async def rerender_all(request: Request, run_id: str):
    """**그림만 다시 그리기(전체): 세 장면의 아이디어는 그대로, 이미지만 새로.**
    ⑤ 브리프 → ⑥ 렌더링 → ⑦ 검수만 돌린다(약 1~2분). 제목·쓰임 전환·채널은 이전과 같다."""
    return await rerender_run(request, run_id, ("탐색", "변형", "조합"))


@app.post("/rerender/{run_id}/{play_type}", tags=["생성"])
async def rerender_one(request: Request, run_id: str, play_type: Literal["탐색", "변형", "조합"]):
    """**그림만 다시 그리기(유형별): 한 장면의 아이디어는 그대로 두고 그 이미지만 새로.** 나머지 두 장면은 그대로 둔다."""
    return await rerender_run(request, run_id, (play_type,))


@app.post("/analyze", response_model=MaterialAnalysis, tags=["단계별 (백엔드 연동용)"])
async def analyze(photos: list[UploadFile] = File(...), user_input: str = Form("{}")):
    """① 사진 1~5장 + 사용자 입력(JSON 문자열) → 세 그룹 분석 결과(AI 초안).
    백엔드는 이 응답을 'AI 초안'으로 그대로 저장하고, 사용자 수정본은 별도로 저장한다."""
    data = await read_photos(photos)
    return await call(pipeline.analyze_material, data, UserMaterialInput(**json.loads(user_input)))


@app.post("/scenes", tags=["단계별 (백엔드 연동용)"])
async def scenes(photos: list[UploadFile] = File(...), confirmed: str = Form(...)):
    """③~⑦ 사용자가 확인한 소재(JSON) + 같은 소재 사진 → 유형별 장면 3개."""
    material = ConfirmedMaterial(**json.loads(confirmed))
    data = await read_photos(photos)
    result = await call(pipeline.generate_scenes, material, data)
    return {
        "scenes": [
            {
                "type": s.pick.type,
                "idea": s.pick.idea.model_dump() if s.pick.idea else None,
                "reason": s.pick.reason,
                "caption": s.brief.caption_ko if s.brief else None,
                "image_base64": base64.b64encode(s.image).decode() if s.image else None,
                "image_mime": s.image_mime,
                "verified": s.verification.passed if s.verification else None,
                "attempts": s.attempts,
                "image_prompt": s.prompt,  # 디버깅·품질 검토용. 사용자 화면에는 노출하지 않음
            }
            for s in result["scenes"]
        ],
        # 품질 검토(30장 평가)용 로그: 전체 후보와 점수
        "ideas": [i.model_dump() for i in result["ideas"]],
        "scores": [s.model_dump() for s in result["scores"]],
    }


@app.post("/cases/extract", response_model=CaseCard, tags=["단계별 (백엔드 연동용)"])
async def extract(case_id: str = Form(...), record_text: str = Form(None),
                  team_note: str = Form(None), photos: list[UploadFile] = File(default=[])):
    """⓪ 관리자용: 사례 자료 → CaseCard 초안. 팀 검수 후 data/case_cards.json(또는 DB)에 저장."""
    data = [(f.filename, await f.read()) for f in photos]
    return await call(pipeline.extract_case, case_id, record_text, data, team_note)
