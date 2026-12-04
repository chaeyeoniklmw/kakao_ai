"""FastAPI AI 서버. Spring Boot 백엔드가 이 엔드포인트를 호출한다.

실행: pip install fastapi uvicorn python-multipart google-genai pydantic
      uvicorn app:app --port 8000
"""
from __future__ import annotations

import base64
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

import pipeline
from schemas import (CaseCard, ConfirmedMaterial, MaterialAnalysis, MaterialKind, PropertyKind, ShapeKind,
                     UserMaterialInput)

app = FastAPI(title="자원도감 AI")

BASE = Path(__file__).parent
OUTPUTS = BASE / "outputs"  # /generate 결과(이미지 + 전체 로그)를 실행마다 폴더로 저장
OUTPUTS.mkdir(exist_ok=True)
app.mount("/outputs", StaticFiles(directory=OUTPUTS), name="outputs")


@app.get("/", include_in_schema=False)
def index():
    """테스트용 웹 화면: 소재 입력 → 놀이 장면 이미지 3장."""
    return FileResponse(BASE / "static" / "index.html")


ALLOWED = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}


async def read_photos(files: list[UploadFile]) -> list[bytes]:
    out = []
    for f in files:
        if f.content_type not in ALLOWED:
            raise HTTPException(400, f"지원하지 않는 형식: {f.content_type}")
        out.append(await f.read())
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
    try:
        result = await run_in_threadpool(pipeline.generate_from_input, data, user, creativity, provocation, style)
    except Exception as e:  # 게이트웨이 타임아웃 등을 그대로 보여 줌
        raise HTTPException(502, f"{type(e).__name__}: {e}") from e
    return save_run(request, t0, data, user, creativity, provocation, style, result,
                    analysis=result["analysis"].model_dump(), regenerated_from=regenerated_from)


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
             kept: Optional[tuple[Path, list[dict]]] = None) -> dict:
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

    log = {
        "run_id": run_id,
        "regenerated_from": regenerated_from,
        "regenerated_types": regenerated_types,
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
    }
    (out / "result.json").write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")

    public = [{k: v for k, v in sc.items() if k not in ("image_prompt", "verification")} for sc in full]
    return {"run_id": run_id, "regenerated_from": regenerated_from, "regenerated_types": regenerated_types,
            "seconds": log["seconds"], "photos": len(data), "creativity": creativity, "style": style,
            "scenes": public,
            "log_url": f"{base_url}/outputs/{run_id}/result.json"}


def load_run(run_id: str) -> tuple[Path, dict, list[bytes]]:
    src = OUTPUTS / run_id
    if "/" in run_id or ".." in run_id or not (src / "result.json").is_file():
        raise HTTPException(404, f"실행 기록을 찾을 수 없습니다: {run_id}")
    prev = json.loads((src / "result.json").read_text(encoding="utf-8"))
    data = [p.read_bytes() for p in sorted(src.glob("input_*.jpg"), key=lambda p: int(p.stem.split("_")[1]))]
    return src, prev, data


@app.post("/regenerate/{run_id}", tags=["생성"])
async def regenerate(request: Request, run_id: str):
    """**재생성(전체): 같은 입력으로 장면 3장을 모두 다시 만들기.** 이전 실행(`run_id`)에 저장된 입력값·사진으로 모델 전체(분석 → … → 렌더링 → 검수)를
    처음부터 다시 돌린다. 결과는 매번 새로 생성되며(캐시 없음), 새 `run_id` 폴더에 저장된다. 원래 결과는 그대로 남는다."""
    _, prev, data = load_run(run_id)
    user = UserMaterialInput(**prev.get("input", {}))
    return await run_and_save(request, data, user, prev.get("creativity", "balanced"), prev.get("provocation"),
                              prev.get("style", pipeline.IMAGE_STYLE), regenerated_from=run_id)


@app.post("/regenerate/{run_id}/{play_type}", tags=["생성"])
async def regenerate_one(request: Request, run_id: str, play_type: Literal["탐색", "변형", "조합"]):
    """**재생성(유형별): 탐색·변형·조합 중 한 장면만 다시 만들기.** 이전 실행(`run_id`)에서 `play_type`(탐색·변형·조합) 장면 하나만 새로 만들고,
    나머지 두 장면은 그대로 둔다. 이전 실행의 확인된 소재 정보를 다시 써서 ① 분석은 건너뛰고,
    아이 시점 → 발산 → 채점을 새로 돌린 뒤 그 유형만 렌더링·검수한다.
    새 장면은 남겨 둔 두 장면과 감각 채널이 겹치지 않고, 이전과 같은 제목은 고르지 않는다.
    결과(장면 3개)는 새 `run_id` 폴더에 저장되며 원래 결과는 그대로 남는다."""
    src, prev, data = load_run(run_id)
    if "confirmed_material" not in prev:
        raise HTTPException(409, "이 실행 기록에는 확인된 소재 정보가 없어 한 유형만 다시 만들 수 없습니다. 전체 다시 만들기를 쓰세요.")
    user = UserMaterialInput(**prev.get("input", {}))
    creativity = prev.get("creativity", "balanced")
    style = prev.get("style", pipeline.IMAGE_STYLE)
    material = ConfirmedMaterial(**prev["confirmed_material"])
    old = prev.get("scenes", [])
    kept = [sc for sc in old if sc.get("type") != play_type]
    avoid = tuple(sc["channel"] for sc in kept if sc.get("channel"))
    exclude = tuple(sc["title"] for sc in old if sc.get("type") == play_type and sc.get("title"))
    t0 = time.time()
    try:
        result = await run_in_threadpool(pipeline.regenerate_types, material, data, (play_type,), avoid, exclude,
                                         creativity, prev.get("provocation"), style)
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}") from e
    return save_run(request, t0, data, user, creativity, prev.get("provocation"), style, result,
                    analysis=prev.get("analysis"), regenerated_from=run_id, regenerated_types=[play_type],
                    kept=(src, kept))


@app.post("/analyze", response_model=MaterialAnalysis, tags=["단계별 (백엔드 연동용)"])
async def analyze(photos: list[UploadFile] = File(...), user_input: str = Form("{}")):
    """① 사진 1~5장 + 사용자 입력(JSON 문자열) → 세 그룹 분석 결과(AI 초안).
    백엔드는 이 응답을 'AI 초안'으로 그대로 저장하고, 사용자 수정본은 별도로 저장한다."""
    data = await read_photos(photos)
    return pipeline.analyze_material(data, UserMaterialInput(**json.loads(user_input)))


@app.post("/scenes", tags=["단계별 (백엔드 연동용)"])
async def scenes(photos: list[UploadFile] = File(...), confirmed: str = Form(...)):
    """③~⑦ 사용자가 확인한 소재(JSON) + 같은 소재 사진 → 유형별 장면 3개."""
    material = ConfirmedMaterial(**json.loads(confirmed))
    data = await read_photos(photos)
    result = pipeline.generate_scenes(material, data)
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
    return pipeline.extract_case(case_id, record_text, data, team_note)
