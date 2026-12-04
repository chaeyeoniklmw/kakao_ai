"""각 단계의 입력·출력 스키마.

Gemini 구조화 출력(response_schema)에 그대로 넘기는 모델이므로
dict[str, Any] 같은 자유 형식 필드는 쓰지 않는다 (스키마 변환이 불안정함).
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

PlayType = Literal["탐색", "변형", "조합"]
# 감각 채널: 세 장면이 서로 다른 채널을 쓰도록 선택 단계에서 강제한다 (pipeline.pick_best)
Channel = Literal["소리", "빛", "그림자", "흔적·찍기", "숨김·드러냄", "몸·움직임",
                  "공간 만들기", "이어 만드는 구조", "대형 공동작업"]
Confidence = Literal["high", "medium", "low"]


# ── 0. 사례 DB ──────────────────────────────────────────────
class CaseMaterial(BaseModel):
    name: str
    supplied_form: Optional[str] = Field(None, description="아이들에게 제공된 형태 (예: 재단한 소형 롤)")
    properties: list[str] = Field(description="놀이에 쓰인 물성. 소재 이름이 아니라 성질")


class CaseContext(BaseModel):
    age: Optional[str] = None
    setting: Optional[str] = None


class CaseStage(BaseModel):
    order: int
    type: PlayType
    action: str
    property_used: list[str] = []
    trigger: Optional[str] = None
    combined_with: list[str] = []
    emergent: Optional[str] = None


class CaseMedia(BaseModel):
    file: str
    contains_child: bool
    use: Literal["분석 전용", "렌더링 참조 가능"] = "분석 전용"


class CaseCard(BaseModel):
    case_id: str
    source: Literal["teacher_record", "photo_only"]
    material: CaseMaterial
    context: CaseContext
    stages: list[CaseStage]
    transferable_patterns: list[str] = Field(description="소재 이름 없이 옮겨 쓸 수 있는 패턴 2~4개")
    tools: list[str] = []
    adult_role: Optional[str] = None
    safety_notes: list[str] = []
    team_note: Optional[str] = None
    media: list[CaseMedia] = []


# ── 1. 소재 분석 ────────────────────────────────────────────
# 칩(복수 선택)에서 정보가 없는 값. 특성으로 넘기지 않고, "모름"은 AI가 사진에서 추정할 항목으로 표시한다.
UNKNOWN_CHIPS = {"모름", "잘 모름", "모르겠음"}
EMPTY_CHIPS = {"기타", ""}


def _chips(values) -> list[str]:
    """칩 값 정리: 문자열이면 쉼표로 나누고, 공백·중복을 없앤다. Spring이 'a,b'로 보내도, 같은 키를 반복해 보내도 된다."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for v in values:
        for part in str(v).split(","):
            part = part.strip()
            if part.startswith("기타:") or part.startswith("기타 :"):  # "기타: 직접 입력한 값" 형식 허용
                part = part.split(":", 1)[1].strip()
            if part and part not in out:
                out.append(part)
    return out


class UserMaterialInput(BaseModel):
    """사용자가 소재 입력 화면에서 넣는 정보 (화면: 2. 소재 입력).

    화면 항목 → 필드
      소재 이름 → name / 기존 쓰임 → prior_use / 재질(칩) → material_types / 형태(칩) → shapes
      크기 및 두께 → size / 색상 → color / 물성 및 특징(칩) → properties
      알아보고 싶은 활용 → interest / 기타 특이사항 및 제약 → constraints
    칩 값 "모름"은 특성이 아니라 'AI가 추정할 항목'으로, "기타"만 단독으로 오면 무시한다.
    description·quantity·industry·memo·material_type은 이전 화면 호환용(선택)."""
    name: Optional[str] = None
    prior_use: Optional[str] = Field(None, description="기존 쓰임 (예: 원단을 감는 데 사용했어요). use_shift의 '원래 쓰임'이 된다")
    material_types: list[str] = Field(default_factory=list, description="재질 칩 (복수): 종이·판지, 섬유·원단, 목재, 플라스틱, 금속, 유리, 고무, 스펀지·폼, 복합소재, 기타, 모름")
    shapes: list[str] = Field(default_factory=list, description="형태 칩 (복수): 판·판재형, 시트·원단형, 원통·관형, 블록형, 조각형, 실·끈형, 비정형, 기타, 모름")
    size: Optional[str] = Field(None, description="크기 및 두께 (예: 지름 약 8cm, 길이 30~60cm, 두께 약 3mm)")
    color: Optional[str] = Field(None, description="색상 (예: 갈색)")
    properties: list[str] = Field(default_factory=list, description="물성 및 특징 칩 (복수): 잘 휘어져요, 잘 늘어나요, 부드러워요, 속이 비어있어요, 거칠거칠해요, 가벼워요, 서로 끼울 수 있어요, 쌓을 수 있어요, 단단해요, 빛이 통과해요, 기타, 모름")
    interest: Optional[str] = Field(None, description="알아보고 싶은 활용 (예: 유아 놀이 프로그램, 단체 프로그램)")
    constraints: Optional[str] = Field(None, description="기타 특이사항 및 제약 (예: 자르면 가루가 날림, 절단면이 거칠 수 있음)")
    # 이전 화면 호환 (선택)
    description: Optional[str] = Field(None, description="생김새 설명 (이전 화면). 색·모양·질감")
    quantity: Optional[str] = None
    industry: Optional[str] = None
    material_type: Optional[str] = None
    memo: Optional[str] = None

    @field_validator("material_types", "shapes", "properties", mode="before")
    @classmethod
    def _clean_chips(cls, v):
        return _chips(v)

    def unknown_items(self) -> list[str]:
        """사용자가 '모름'을 고른 항목 이름."""
        return [label for label, vals in (("재질", self.material_types), ("형태", self.shapes),
                                          ("물성 및 특징", self.properties))
                if any(x in UNKNOWN_CHIPS for x in vals)]

    def has_material_info(self) -> bool:
        """사진 없이도 소재를 그릴 근거가 있는가."""
        return bool(self.name or self.description or self.color or self.shapes or self.properties)

    def for_prompt(self) -> dict:
        """① 분석에 넘기는 형태: 화면의 한국어 항목 이름으로, 빈 값과 '모름'·'기타'는 뺀다."""
        known = lambda vals: [x for x in vals if x not in UNKNOWN_CHIPS | EMPTY_CHIPS]
        material = known(self.material_types) + ([self.material_type] if self.material_type else [])
        d = {
            "소재 이름": self.name,
            "기존 쓰임": self.prior_use,
            "재질": material,
            "형태": known(self.shapes),
            "크기 및 두께": self.size,
            "색상": self.color,
            "물성 및 특징": known(self.properties),
            "수량": self.quantity,
            "업종": self.industry,
            "생김새 설명": self.description,
            "알아보고 싶은 활용": self.interest,
            "기타 특이사항 및 제약": self.constraints,
            "메모": self.memo,
            "사용자가 모름을 고른 항목 (사진에서 추정할 것)": self.unknown_items(),
        }
        return {k: v for k, v in d.items() if v}


class Feature(BaseModel):
    category: Literal["형태", "물성", "표면", "수량·반복성"]
    label: str = Field(description="짧은 특성 이름 (예: 서로 끼워짐)")
    detail: str


class EstimatedFeature(Feature):
    confidence: Confidence
    evidence: str = Field(description="사진에서 무엇을 보고 추정했는지")


class UnverifiableItem(BaseModel):
    item: str = Field(description="예: 강도, 코팅·마감재, 위생 상태")
    why_check: str


class MaterialAnalysis(BaseModel):
    user_provided: list[Feature]
    ai_estimated: list[EstimatedFeature]
    unverifiable: list[UnverifiableItem]
    notes: Optional[str] = None


# ── 2. 사용자 확인 결과 (프롬프트 없음, 백엔드가 만들어서 넘김) ──
class ConfirmedFeature(BaseModel):
    label: str
    detail: str
    origin: Literal["user", "ai_confirmed", "ai_edited"]


class ConfirmedMaterial(BaseModel):
    name: Optional[str] = None
    prior_use: Optional[str] = Field(None, description="기업이 입력한 기존 쓰임. use_shift의 '원래 쓰임' 쪽 근거")
    features: list[ConfirmedFeature]
    unverifiable: list[str] = Field(description="실물 확인 전까지 전제로 쓰면 안 되는 항목")
    constraints: list[str] = Field(default_factory=list, description="기업이 입력한 알려진 제약. 어기는 활동은 만들지 않는다")
    interest: Optional[str] = Field(None, description="기업이 알아보고 싶은 활용. 인원·규모 결정에 반영")


# ── 2.5 아이 시점 발산 (creativity != safe) ───────────────────
ChildLogic = Literal["의인화", "다른 물건으로 보기", "규모 뒤집기", "몸을 재료로", "규칙·게임 만들기",
                     "물리 실험", "수집·분류", "엉뚱한 결합", "이야기·역할", "무너뜨리고 다시"]


class ChildVoice(BaseModel):
    id: str = Field(description="V1, V2 ...")
    child: str = Field(description="나이와 기질 (예: 7세, 몸으로 먼저 해 보는 아이)")
    says: str = Field(description="소재를 처음 보고 아이가 실제로 할 법한 말 (예: '이거 구름 침대야!')")
    first_action: str = Field(description="말보다 먼저 몸이 하는 행동")
    twist: str = Field(description="어른이 의도한 쓰임에서 벗어나는 지점")
    grows_into: str = Field(description="친구가 합류하거나 시간이 지나면 놀이가 어떻게 커지는가")
    logic: ChildLogic


class ChildVoiceSet(BaseModel):
    voices: list[ChildVoice]


# ── 3. 아이디어 발산 ────────────────────────────────────────
class InspiredBy(BaseModel):
    case_id: str
    pattern: str


class Idea(BaseModel):
    id: str = Field(description="예: E1, T2, C3 (유형 첫 글자 + 번호)")
    type: PlayType
    title: str
    action_verb: str
    space: Literal["손 위", "책상 위", "바닥 전체", "주변 구조물"]
    group: Literal["혼자", "둘이", "여럿이"]
    features_used: list[str]
    channel: Channel = Field(description="이 놀이가 쓰는 감각 채널")
    use_shift: str = Field(description="'원래 쓰임 → 새 쓰임' 한 줄, 양쪽 각각 15자 이내. 왼쪽은 기업의 말(공정·부자재), 오른쪽은 아이의 말 (예: 원단을 감던 심 → 소리를 전하는 통로)")
    from_voice: Optional[str] = Field(None, description="이 아이디어가 출발한 child_voices의 id. 없으면 null")
    child_logic: Optional[ChildLogic] = Field(None, description="아이디어에 담긴 아이의 논리. 없으면 null")
    made_thing: Optional[str] = Field(None, description="아이들이 만들어 낸 것에 스스로 붙인 이름 (예: 비밀기지, 자전거, 배). 없으면 null")
    other_materials: list[str] = Field(default_factory=list, description="함께 쓴 다른 재료·주변 물건 (예: 끈, 막대, 의자, 바퀴)")
    scene_description: str = Field(description="그림 한 장으로 그릴 수 있는 한 순간")
    next_play: str
    check_before_use: list[str]
    inspired_by: Optional[InspiredBy] = None


class IdeaSet(BaseModel):
    ideas: list[Idea]


# ── 4. 선별 ────────────────────────────────────────────────
class Score(BaseModel):
    """모델이 채점만 한다. 합계와 선택은 pipeline.pick_best()가 코드로 계산."""
    idea_id: str
    material_specificity: int = Field(ge=1, le=5)
    imagination: int = Field(ge=1, le=5, description="쓰임의 거리: use_shift의 원래 쓰임과 새 쓰임이 얼마나 먼가")
    feasible: bool = Field(description="교사가 특수 장비 없이 흔한 교구·재료로 할 수 있는가")
    violates_constraint: bool = Field(description="알려진 제약(constraints)을 어기는가")
    surprise: int = Field(ge=1, le=5, description="어른 기획자의 체크리스트에서는 나오기 어려운 아이의 논리가 살아 있는가")
    openness: int = Field(ge=1, le=5)
    type_fit: int = Field(ge=1, le=5)
    visualizability: int = Field(ge=1, le=5)
    care_noted: int = Field(ge=1, le=5)
    case_copy: bool
    reason: str
    improvement: Optional[str] = None


class ScoreSheet(BaseModel):
    scores: list[Score]


class TypePick(BaseModel):
    type: PlayType
    idea: Optional[Idea]
    total: Optional[float]
    reason: str
    improvement: Optional[str] = None


# ── 5. 이미지 브리프 ────────────────────────────────────────
class ImageBrief(BaseModel):
    material_look: str = Field(description="English. 소재의 겉모습(색, 모양, 크기, 질감, 두께)을 1~2문장으로. 확인된 특성만 사용")
    scene: str
    composition: str
    caption_ko: str


# ── 7. 검수 ────────────────────────────────────────────────
class CheckResult(BaseModel):
    name: Literal["material_fidelity", "scene_match", "use_shift_readable", "constraint_respected",
                  "safe_depiction", "no_identifiable_person", "no_text_artifacts"]
    passed: bool
    issue: Optional[str] = None


class Verification(BaseModel):
    checks: list[CheckResult]
    passed: bool
    fix_hint: Optional[str] = None
