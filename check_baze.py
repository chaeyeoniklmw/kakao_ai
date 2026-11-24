"""BAZE 게이트웨이 연결 확인.

python check_baze.py           # 키 확인 + 모델 목록 + 텍스트 호출 + 구조화 출력
python check_baze.py --image   # 위 + 이미지 1장 생성 (크레딧 차감)
"""
import sys

from pydantic import BaseModel

import pipeline as P


def step(name):
    print(f"\n▶ {name}")


step("1. 키 확인 + Gemini 모델 목록")
r = P.http.get(f"{P.BAZE_BASE}/gemini/v1beta/models")
if r.status_code == 401:
    sys.exit("  ✗ 401: 키가 잘못됐거나 다른 BAZE 배포의 키입니다. .env의 BAZE_API_KEY를 확인하세요.")
r.raise_for_status()
names = [m.get("name", "").removeprefix("models/") for m in r.json().get("models", [])]
print("  사용 가능:", ", ".join(n for n in names if "gemini" in n) or r.text[:300])
for label, m in [("TEXT_MODEL", P.TEXT_MODEL), ("IDEA_MODEL", P.IDEA_MODEL)]:
    if names and m not in names:
        print(f"  ⚠ {label}={m} 이 목록에 없습니다. .env에서 위 이름 중 하나로 바꾸세요.")

step(f"2. 텍스트 호출 ({P.TEXT_MODEL})")
resp = P.client.models.generate_content(model=P.TEXT_MODEL, contents="'연결 성공'이라고만 답해")
print("  응답:", resp.text)

step("3. 구조화 출력 (responseSchema 패스스루)")
class Ping(BaseModel):
    ok: bool
    word: str
out = P.call_json("요청한 JSON만 출력한다.", ["ok=true, word='자원'으로 채워라."], Ping, thinking="low")
print("  파싱 결과:", out)

if "--image" in sys.argv:
    step(f"4. 이미지 생성 ({P.IMAGE_MODEL})")
    img, mime = P.render("Create a simple ink line illustration of a stack of wooden blocks on a table.", [])
    ext = "png" if "png" in mime else "jpg"
    open(f"check_image.{ext}", "wb").write(img)
    print(f"  ✓ check_image.{ext} 저장 ({len(img)//1024}KB)")

print("\n✓ 모든 확인 완료")
