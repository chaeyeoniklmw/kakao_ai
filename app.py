"""FastAPI AI 서버. Spring Boot 백엔드가 이 엔드포인트를 호출한다.

실행: pip install fastapi uvicorn python-multipart google-genai pydantic
      uvicorn app:app --port 8000
"""
from __future__ import annotations

import base64
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import pipeline
from schemas import CaseCard, ConfirmedMaterial, MaterialAnalysis, UserMaterialInput

app = FastAPI(title="자원도감 AI")

# 단계별 소요 시간을 서버 콘솔에 찍는다 (pipeline의 "jawon.timing" 로거). uvicorn 로그와 함께 보인다.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("jawon.timing")


@app.middleware("http")
async def add_process_time(request: Request, call_next):
    """모든 요청의 총 소요 시간을 응답 헤더 X-Process-Time(초)에 넣고 콘솔에 한 줄 남긴다."""
    if request.url.path.startswith("/outputs"):
        return await call_next(request)
    t0 = time.time()
    response = await call_next(request)
    sec = time.time() - t0
    response.headers["X-Process-Time"] = f"{sec:.1f}"
    if request.url.path not in ("/", "/docs", "/openapi.json", "/favicon.ico"):
        log.info("⏱ %s %s 총 %.1f초 (HTTP %s)", request.method, request.url.path, sec, response.status_code)
    return response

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


@app.post("/generate", tags=["결과 테스트"])
async def generate(
    request: Request,
    photos: list[UploadFile] = File(default=[], description="소재 사진 0~5장 (선택). 첫 장이 대표 사진, 이미지 참조는 앞 3장"),
    name: Optional[str] = Form(None, description="소재 이름 (예: 기저귀 제조공정 원단). 사진이 없으면 이름이나 생김새 설명 중 하나는 필수"),
    description: Optional[str] = Form(None, description="생김새 설명: 색, 모양, 질감, 두께 (예: 흰색 얇은 부직포, 살짝 늘어남, 폭 40cm 롤). 사진이 없을 때 이미지의 근거"),
    quantity: Optional[str] = Form(None, description="수량 (예: 대형 롤 3개)"),
    size: Optional[str] = Form(None, description="크기 (예: 폭 1.5m)"),
    material_type: Optional[str] = Form(None, description="재질 (예: 부직포)"),
    industry: Optional[str] = Form(None, description="업종"),
    constraints: Optional[str] = Form(None, description="알려진 제약. 쉼표로 여러 개 (예: 자르면 가루가 날림, 절단면이 거칠 수 있음). 어기는 활동은 제외"),
    interest: Optional[str] = Form(None, description="알아보고 싶은 활용 (예: 단체 프로그램). 조합 장면의 인원·규모에 반영"),
    memo: Optional[str] = Form(None, description="메모"),
    style: Literal["clay", "clay_real", "sketch"] = Form(pipeline.IMAGE_STYLE, description="그림체. clay_real(기본): 클레이 + 현실적인 아이 비율·크기 / clay: 작은 클레이 인형 / sketch: 교사 기록 드로잉. 셋 다 유형별 배경색 고정"),
    creativity: Literal["safe", "balanced", "wild"] = Form(
        "balanced", description="safe: 검증된 패턴 위주(빠름) / balanced: 아이 시점 4명 / wild: 아이 시점 6명 + 놀라움 점수 가중"),
    provocation: Optional[str] = Form(
        None, description="교사가 아이들에게 던지는 질문 (예: 이 원단이 살아 있다면?). 아이 시점 단계에 전달"),
):
    """**소재 입력 → 놀이 장면 이미지 3장(탐색·변형·조합)을 한 번에.**

    내부 흐름: 텍스트 모델(분석 → 자동 확인 → 아이디어 발산 → 채점 → 브리프) → 이미지 모델(렌더링 → 검수).
    사진은 선택이다. 없으면 이름·생김새 설명만으로 그린다.
    `creativity`가 safe가 아니면, 아이디어 발산 전에 '아이 시점 발산' 단계에서 서로 다른 기질의 아이들이
    소재를 처음 만나는 장면을 상상하고, 그 관찰에서 출발한 아이디어와 '놀라움' 점수를 선택에 반영한다.
    3~5분 걸린다. 결과 이미지와 전체 로그(result.json)는 `outputs/<실행시각>/`에 저장되고,
    응답의 `image_url`을 브라우저에서 열면 바로 볼 수 있다."""
    data = await read_photos([p for p in photos if p.filename])  # Swagger에서 빈 파일 칸이 넘어오는 경우 제외
    user = UserMaterialInput(name=name, description=description, quantity=quantity, size=size,
                             material_type=material_type, industry=industry, memo=memo,
                             constraints=constraints, interest=interest)
    if not data and not (name or description):
        raise HTTPException(400, "사진이 없으면 name이나 description 중 하나는 입력해야 합니다.")
    t0 = time.time()
    log.info("▶ /generate 시작: %s (사진 %d장, %s, %s)", name or "(이름 없음)", len(data), creativity, style)
    try:
        result = await run_in_threadpool(pipeline.generate_from_input, data, user, creativity, provocation, style)
    except Exception as e:  # 게이트웨이 타임아웃 등을 그대로 보여 줌
        raise HTTPException(502, f"{type(e).__name__}: {e}") from e

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = OUTPUTS / run_id
    out.mkdir()
    for i, p in enumerate(data, 1):
        (out / f"input_{i}.jpg").write_bytes(p)

    base_url = str(request.base_url).rstrip("/")
    voices = {v.id: v for v in result["voices"]}
    w = pipeline.CREATIVITY[creativity]["w_surprise"]
    scenes = []
    for s in result["scenes"]:
        url = None
        if s.image:
            ext = "png" if "png" in (s.image_mime or "") else "jpg"
            fname = f"{s.pick.type}.{ext}"
            (out / fname).write_bytes(s.image)
            url = f"{base_url}/outputs/{run_id}/{fname}"
        idea = s.pick.idea
        scenes.append({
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
        })

    timing = pipeline.summarize_timings(result.get("timings", []), time.time() - t0)
    log.info("■ /generate 완료 %.1f초 = 텍스트 단계 %.1f초 + 이미지 단계 %.1f초 | 장면별 %s",
             timing["total_seconds"], timing["text_phase_seconds"], timing["image_phase_seconds"],
             ", ".join(f"{k} {v}초" for k, v in timing["by_scene"].items()) or "-")
    record = {
        "run_id": run_id,
        "seconds": round(time.time() - t0),
        "input": user.model_dump(exclude_none=True),
        "photos": len(data),
        "creativity": creativity,
        "provocation": provocation,
        "style": style,
        "thinking": pipeline.THINKING,
        "timing_summary": timing,
        "timings": result.get("timings", []),
        "child_voices": [v.model_dump() for v in result["voices"]],
        "analysis": result["analysis"].model_dump(),
        "confirmed_material": result["material"].model_dump(),
        "ideas": [i.model_dump() for i in result["ideas"]],
        "scores": [{**s.model_dump(), "total": pipeline.total_of(s, w)} for s in result["scores"]],
        "scenes": [{**sc, "image_prompt": s.prompt,
                    "verification": s.verification.model_dump() if s.verification else None}
                   for sc, s in zip(scenes, result["scenes"])],
    }
    (out / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")

    return {"run_id": run_id, "seconds": record["seconds"], "photos": len(data), "creativity": creativity,
            "style": style,
            "timing": timing,  # 단계별·장면별 소요 시간 요약 (원본 기록은 result.json의 timings)
            "scenes": scenes,
            "log_url": f"{base_url}/outputs/{run_id}/result.json"}


@app.post("/analyze", response_model=MaterialAnalysis)
async def analyze(photos: list[UploadFile] = File(...), user_input: str = Form("{}")):
    """① 사진 1~5장 + 사용자 입력(JSON 문자열) → 세 그룹 분석 결과(AI 초안).
    백엔드는 이 응답을 'AI 초안'으로 그대로 저장하고, 사용자 수정본은 별도로 저장한다."""
    data = await read_photos(photos)
    return pipeline.analyze_material(data, UserMaterialInput(**json.loads(user_input)))


@app.post("/scenes")
async def scenes(photos: list[UploadFile] = File(...), confirmed: str = Form(...)):
    """③~⑦ 사용자가 확인한 소재(JSON) + 같은 소재 사진 → 유형별 장면 3개."""
    material = ConfirmedMaterial(**json.loads(confirmed))
    data = await read_photos(photos)
    t0 = time.time()
    timings = pipeline.start_timing()
    result = pipeline.generate_scenes(material, data)
    return {
        "timing": pipeline.summarize_timings(timings, time.time() - t0),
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


@app.post("/cases/extract", response_model=CaseCard)
async def extract(case_id: str = Form(...), record_text: str = Form(None),
                  team_note: str = Form(None), photos: list[UploadFile] = File(default=[])):
    """⓪ 관리자용: 사례 자료 → CaseCard 초안. 팀 검수 후 data/case_cards.json(또는 DB)에 저장."""
    data = [(f.filename, await f.read()) for f in photos]
    return pipeline.extract_case(case_id, record_text, data, team_note)
