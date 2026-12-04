"""test_materials/ 의 소재들로 POST /generate 를 돌린다. 서버가 먼저 켜져 있어야 한다.

python run_tests.py                         # 전부, 사진 포함, balanced
python run_tests.py 01                      # 이름에 01이 들어간 소재만
python run_tests.py --no-photo              # 사진 없이 material.json 텍스트만
python run_tests.py --creativity wild       # safe | balanced | wild
python run_tests.py --provocation "이게 살아 있다면?"
python run_tests.py --style sketch
python run_tests.py --url http://127.0.0.1:8001

소재 하나에 3~7분. 결과 이미지는 outputs/<실행시각>/ 에, 요약은 outputs/test_summary.json 에 쌓인다.
"""
import argparse
import json
import time
from pathlib import Path

import httpx

BASE = Path(__file__).parent
MATERIALS = BASE / "test_materials"

ap = argparse.ArgumentParser()
ap.add_argument("only", nargs="*", help="폴더 이름에 이 글자가 들어간 소재만 실행")
ap.add_argument("--url", default="http://127.0.0.1:8000")
ap.add_argument("--no-photo", action="store_true", help="사진 없이 텍스트만으로 생성")
ap.add_argument("--creativity", default="balanced", choices=["safe", "balanced", "wild"])
ap.add_argument("--provocation")
ap.add_argument("--style", choices=["clay", "clay_real", "sketch"], help="그림체 (생략하면 서버 기본값)")
args = ap.parse_args()

dirs = sorted(d for d in MATERIALS.iterdir() if (d / "material.json").exists())
if args.only:
    dirs = [d for d in dirs if any(k in d.name for k in args.only)]

summary_path = BASE / "outputs" / "test_summary.json"
summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else []

for d in dirs:
    info = json.loads((d / "material.json").read_text(encoding="utf-8"))
    form = {k: v for k, v in info.items() if v}
    form["creativity"] = args.creativity
    if args.provocation:
        form["provocation"] = args.provocation
    if args.style:
        form["style"] = args.style
    photos = [] if args.no_photo else sorted(d.glob("photo*.jpg"))
    files = [("photos", (p.name, p.read_bytes(), "image/jpeg")) for p in photos]

    print(f"\n▶ {d.name} — {info['name']} (사진 {len(photos)}장, {args.creativity})", flush=True)
    t0 = time.time()
    r = httpx.post(f"{args.url}/generate", data=form, files=files or None, timeout=900)
    if r.status_code != 200:
        print(f"  ✗ {r.status_code}: {r.text[:300]}")
        continue
    res = r.json()
    print(f"  ✓ {round(time.time() - t0)}초 · 로그 {res['log_url']}")
    tm = res.get("timing")
    if tm:
        print(f"  ⏱ 텍스트 단계 {tm['text_phase_seconds']}초 + 이미지 단계 {tm['image_phase_seconds']}초"
              f" (서버 기준 총 {tm['total_seconds']}초)")
        for st in tm["by_step"]:
            fail = f", 실패 {st['failed']}" if st["failed"] else ""
            print(f"     {st['step']:<10} {st['calls']}회 · 합계 {st['seconds']}초 · 최대 {st['max']}초{fail}")
        if tm["by_scene"]:
            print("     장면별: " + ", ".join(f"{k} {v}초" for k, v in tm["by_scene"].items()))
    for s in res["scenes"]:
        says = f" — “{s['child_says']}”" if s.get("child_says") else ""
        print(f"  [{s['type']}·{s.get('channel')}] {s['title']} — {s.get('use_shift')}{says}")
        print(f"       {s['caption']}")
        print(f"       {s['image_url']}  검수 {'통과' if s['verified'] else '미통과'} · {s['attempts']}회")
    summary.append({"material": d.name, "name": info["name"], "photos": len(photos),
                    "creativity": args.creativity, "provocation": args.provocation,
                    "run_id": res["run_id"], "seconds": res["seconds"], "timing": res.get("timing"),
                    "scenes": [{k: s.get(k) for k in ("type", "title", "channel", "use_shift", "made_thing", "child_logic",
                                                       "child_says", "verified", "image_url")}
                               for s in res["scenes"]]})
    summary_path.parent.mkdir(exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
