"""생성 모니터 (별도 서버). 메인 AI 서버(app.py)가 outputs/에 저장한 실행 기록을 읽어서 보여 준다.

메인 서버 코드는 건드리지 않고, 같은 outputs 폴더만 읽는다(쓰기 없음).

실행 (레포 루트에서):
    uvicorn monitor.app:app --port 8001
    → http://localhost:8001

outputs 폴더 위치가 다르면 환경 변수로 지정:
    OUTPUTS_DIR=/path/to/outputs uvicorn monitor.app:app --port 8001
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).parent
OUTPUTS = Path(os.getenv("OUTPUTS_DIR", HERE.parent / "outputs")).resolve()
OUTPUTS.mkdir(exist_ok=True)

app = FastAPI(title="자원도감 AI 생성 모니터")
app.mount("/outputs", StaticFiles(directory=OUTPUTS), name="outputs")  # 결과 이미지·입력 사진


@app.get("/", include_in_schema=False)
def index():
    """모니터 화면. 15초마다 /api/runs를 다시 불러 새 실행을 자동으로 반영한다."""
    return FileResponse(HERE / "static" / "index.html")


@app.get("/api/runs")
def list_runs(request: Request, limit: int = 100):
    """저장된 실행 기록 요약(최신순)."""
    base_url = str(request.base_url).rstrip("/")
    runs = []
    for f in sorted(OUTPUTS.glob("*/result.json"), reverse=True)[:limit]:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue  # 쓰는 중이거나 깨진 기록은 건너뜀
        rid = f.parent.name
        runs.append({
            "run_id": rid,
            "regenerated_from": r.get("regenerated_from"),
            "seconds": r.get("seconds"),
            "material": (r.get("input") or {}).get("name"),
            "input": r.get("input"),
            "creativity": r.get("creativity"),
            "style": r.get("style"),
            "photo_url": f"{base_url}/outputs/{rid}/input_1.jpg" if (f.parent / "input_1.jpg").exists() else None,
            "timings": r.get("timings", []),
            "scenes": [{k: sc.get(k) for k in ("type", "channel", "title", "use_shift", "child_says", "caption",
                                                "verified", "attempts", "error")}
                       | {"image_url": next((f"{base_url}/outputs/{rid}/{im.name}"
                                             for im in f.parent.glob(f"{sc.get('type')}.*")), None)}
                       for sc in r.get("scenes", [])],
        })
    return runs
