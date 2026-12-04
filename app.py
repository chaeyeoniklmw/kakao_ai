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

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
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


# ── 소재 입력 폼 (화면 "2. 소재 입력"과 같은 항목) ─────────────────────
STYLE_DESC = "그림체. clay_real(기본): 클레이 + 현실적인 아이 비율·크기 / clay: 작은 클레이 인형 / sketch: 교사 기록 드로잉"
CHIP_NOTE = " 여러 개는 같은 키를 반복하거나 쉼표로 구분. '모름'은 AI가 사진에서 추정, '기타: 직접입력' 형식 가능"


class GenerateForm:
    """/generate 입력 (parse_form이 폼에서 만든다)."""

    def __init__(self, photos, user: UserMaterialInput, style: str, creativity: str, provocation: Optional[str]):
        self.photos = [p for p in photos if p.filename]  # Swagger에서 빈 파일 칸이 넘어오는 경우 제외
        self.user, self.style, self.creativity, self.provocation = user, style, creativity, provocation


def parse_form(
        photos: list[UploadFile] = File(default=[], description="소재 사진 0~5장 (선택). 첫 장이 대표 사진, 이미지 참조는 앞 3장"),
        name: Optional[str] = Form(None, description="소재 이름 (예: 종이관)"),
        prior_use: Optional[str] = Form(None, description="기존 쓰임 (예: 원단을 감는 데 사용했어요). 아이디어의 '원래 쓰임 → 새 쓰임'에서 원래 쓰임이 된다"),
        material_types: list[str] = Form(default=[], description="재질 (복수 선택): 종이·판지, 섬유·원단, 목재, 플라스틱, 금속, 유리, 고무, 스펀지·폼, 복합소재, 기타, 모름." + CHIP_NOTE),
        shapes: list[str] = Form(default=[], description="형태 (복수 선택): 판·판재형, 시트·원단형, 원통·관형, 블록형, 조각형, 실·끈형, 비정형, 기타, 모름." + CHIP_NOTE),
        size: Optional[str] = Form(None, description="크기 및 두께 (예: 지름 약 8cm, 길이 30~60cm, 두께 약 3mm)"),
        color: Optional[str] = Form(None, description="색상 (예: 갈색)"),
        properties: list[str] = Form(default=[], description="물성 및 특징 (복수 선택): 잘 휘어져요, 잘 늘어나요, 부드러워요, 속이 비어있어요, 거칠거칠해요, 가벼워요, 서로 끼울 수 있어요, 쌓을 수 있어요, 단단해요, 빛이 통과해요, 기타, 모름." + CHIP_NOTE),
        interest: Optional[str] = Form(None, description="알아보고 싶은 활용 (예: 유아 놀이 프로그램). 조합 장면의 인원·규모에 반영"),
        constraints: Optional[str] = Form(None, description="기타 특이사항 및 제약. 쉼표·줄바꿈으로 여러 개 (예: 자르면 가루가 날림). 제약을 어기는 활동은 제외"),
        style: Literal["clay", "clay_real", "sketch"] = Form(pipeline.IMAGE_STYLE, description=STYLE_DESC),
        creativity: Literal["safe", "balanced", "wild"] = Form(
            "balanced", description="safe: 검증된 패턴 위주(가장 빠름) / balanced: 아이 시점 4명 / wild: 아이 시점 6명 + 놀라움 점수 가중"),
        provocation: Optional[str] = Form(None, description="교사가 아이들에게 던지는 질문 (예: 이 원단이 살아 있다면?)"),
        # 이전 화면 호환 (선택)
        description: Optional[str] = Form(None, description="(이전 화면) 생김새 설명"),
        quantity: Optional[str] = Form(None, description="(이전 화면) 수량"),
        material_type: Optional[str] = Form(None, description="(이전 화면) 재질 한 줄"),
        industry: Optional[str] = Form(None, description="(이전 화면) 업종"),
        memo: Optional[str] = Form(None, description="(이전 화면) 메모"),
) -> GenerateForm:
    user = UserMaterialInput(
        name=name, prior_use=prior_use, material_types=material_types, shapes=shapes, size=size,
        color=color, properties=properties, interest=interest, constraints=constraints,
        description=description, quantity=quantity, material_type=material_type, industry=industry, memo=memo)
    return GenerateForm(photos, user, style, creativity, provocation)


class Run:
    """요청 한 건의 결과 폴더 저장과 응답 변환."""

    def __init__(self, request: Request, form: GenerateForm, data: list[bytes]):
        self.form, self.data, self.t0 = form, data, time.time()
        self.run_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-4]
        self.out = OUTPUTS / self.run_id
        self.out.mkdir()
        for i, p in enumerate(data, 1):
            (self.out / f"input_{i}.jpg").write_bytes(p)
        self.base_url = str(request.base_url).rstrip("/")
        self.voices: dict = {}

    def scene_payload(self, s) -> dict:
        url = None
        if s.image:
            ext = "png" if "png" in (s.image_mime or "") else "jpg"
            fname = f"{s.pick.type}.{ext}"
            (self.out / fname).write_bytes(s.image)
            url = f"{self.base_url}/outputs/{self.run_id}/{fname}"
        idea = s.pick.idea
        return {
            "type": s.pick.type,
            "title": idea.title if idea else None,
            "use_shift": idea.use_shift if idea else None,
            "channel": idea.channel if idea else None,
            "made_thing": idea.made_thing if idea else None,
            "child_logic": idea.child_logic if idea else None,
            "child_says": self.voices[idea.from_voice].says if idea and idea.from_voice in self.voices else None,
            "caption": (s.brief.caption_ko if s.brief else
                        "이미지를 만들지 못했습니다. 다시 시도해 주세요." if s.error else s.pick.reason),
            "image_url": url,
            "verified": s.verification.passed if s.verification else None,
            "attempts": s.attempts,
            "error": s.error,
            "next_play": idea.next_play if idea else None,
            "check_before_use": idea.check_before_use if idea else [],
        }

    def finish(self, result: dict) -> dict:
        """result.json을 저장하고 최종 응답을 만든다."""
        f = self.form
        self.voices = {v.id: v for v in result["voices"]}
        scenes = [self.scene_payload(s) for s in result["scenes"]]
        w = pipeline.CREATIVITY[f.creativity]["w_surprise"]
        timing = pipeline.summarize_timings(result.get("timings", []), time.time() - self.t0)
        log.info("■ /generate 완료 %.1f초 = 텍스트 단계 %.1f초 + 이미지 단계 %.1f초 | 장면별 %s",
                 timing["total_seconds"], timing["text_phase_seconds"], timing["image_phase_seconds"],
                 ", ".join(f"{k} {v}초" for k, v in timing["by_scene"].items()) or "-")
        record = {
            "run_id": self.run_id,
            "seconds": round(time.time() - self.t0),
            "input": f.user.model_dump(exclude_none=True, exclude_defaults=True),
            "photos": len(self.data),
            "creativity": f.creativity,
            "provocation": f.provocation,
            "style": f.style,
            "thinking": pipeline.THINKING,
            "parallel_ideate": pipeline.PARALLEL_IDEATE,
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
        (self.out / "result.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"run_id": self.run_id, "seconds": record["seconds"], "photos": len(self.data),
                "creativity": f.creativity, "style": f.style,
                "timing": timing,  # 단계별·장면별 소요 시간 요약 (원본 기록은 result.json의 timings)
                "scenes": scenes,
                "log_url": f"{self.base_url}/outputs/{self.run_id}/result.json"}


async def start_run(request: Request, form: GenerateForm) -> Run:
    data = await read_photos(form.photos)
    if len(data) > 5:
        raise HTTPException(400, "소재 사진은 최대 5장입니다.")
    if not data and not form.user.has_material_info():
        raise HTTPException(400, "사진이 없으면 소재 이름, 색상, 형태, 물성 중 하나는 입력해야 합니다.")
    log.info("▶ %s 시작: %s (사진 %d장, %s, %s)", request.url.path, form.user.name or "(이름 없음)",
             len(data), form.creativity, form.style)
    return Run(request, form, data)


@app.post("/generate", tags=["결과 테스트"])
async def generate(request: Request, form: GenerateForm = Depends(parse_form)):
    """**소재 입력 → 놀이 장면 이미지 3장(탐색·변형·조합)을 한 번에.**

    내부 흐름: ① 분석 → ② 자동 확인 → ②.5 아이 시점 → ③ 발산·④ 채점(유형별 3개 동시) → ⑤~⑦ 장면 3개 동시.
    사진은 선택이다. 없으면 이름·색상·형태·물성만으로 그린다. 목표 2~3분.
    결과 이미지와 전체 로그(result.json)는 `outputs/<run_id>/`에 저장된다."""
    run = await start_run(request, form)
    f = form
    try:
        result = await run_in_threadpool(pipeline.generate_from_input, run.data, f.user,
                                         f.creativity, f.provocation, f.style)
    except Exception as e:  # 게이트웨이 타임아웃 등을 그대로 보여 줌
        raise HTTPException(502, f"{type(e).__name__}: {e}") from e
    return run.finish(result)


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
