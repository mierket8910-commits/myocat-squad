"""
묘캣 AI 스쿼드 백엔드 v4 (FastAPI) — PC 로컬 실행 + Render 클라우드 배포 겸용

화면과의 약속은 프로젝트 폴더의 API_규격_v3.md 에 있습니다.

  - 비서 7명(+ 커스텀 영입 비서): 총괄이 · 기획이 · 편집이 · 검수이 · 디잔이 · 검색이 · 올림이
  - 지시(채팅/음성) → 총괄이가 필요한 비서를 골라 순서대로 일을 시키고,
    검수이가 검사한 뒤, 위임 규칙에 맞으면 총괄이가 대신 승인 / 아니면 묘캣님께 컨펌 요청
  - 비서별 모델 분기: models.toml (light = Haiku/Flash, heavy = Sonnet/Pro)
  - 저장소: SUPABASE_URL 이 있으면 Supabase(DB + Storage), 없으면 이 PC 의 data/·media/ 폴더
  - 편집이 PC 워커(worker/editor_worker.py)가 EDIT_PENDING 작업을 가져가 미리보기 영상을 만들어 올린다
  - 잠금: MYOCAT_PIN (클라우드에서는 필수). 헤더 X-Myocat-Pin 또는 Authorization: Bearer <PIN>
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import socket
import time
import tomllib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import anthropic
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from store import LocalStore, SupabaseStore, guess_mime, media_type
from intel import due_slot, load_intel_config, render_membership_cards

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
DASHBOARD_FILE = PROJECT_DIR / "ai_v2_0.html"
WEB_DIR = PROJECT_DIR / "web"

load_dotenv(BASE_DIR / ".env")

KST = timezone(timedelta(hours=9))


def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def env_bool(name: str, default: str = "false") -> bool:
    return env(name, default).lower() in ("1", "true", "yes", "on")


DATA_DIR = Path(env("DATA_DIR") or (BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

AI_PROVIDER = env("AI_PROVIDER", "claude").lower()          # claude | gemini
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_IMAGE_MODEL = env("GEMINI_IMAGE_MODEL")              # 비우면 디잔이는 썸네일 '시안 설명'만 작성
ENABLE_WEB_SEARCH = env_bool("ENABLE_WEB_SEARCH", "true")
ALLOW_LAN = env_bool("ALLOW_LAN", "false")                  # true 면 같은 와이파이의 폰/태블릿에서 접속 가능
NTFY_TOPIC = env("NTFY_TOPIC")                              # 폰 푸시 알림용 ntfy 주제 이름 (선택)
NTFY_SERVER = env("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
PUBLIC_URL = env("PUBLIC_URL") or env("RENDER_EXTERNAL_URL")  # 알림을 눌렀을 때 열 주소
MEDIA_DIR = Path(env("MEDIA_DIR") or (PROJECT_DIR / "media")).resolve()
SOURCE_DIRS = [Path(p.strip()) for p in env("SOURCE_DIRS").split(";") if p.strip()]  # 편집이가 참고할 소스 폴더들

SUPABASE_URL = env("SUPABASE_URL")
SUPABASE_SERVICE_KEY = env("SUPABASE_SERVICE_KEY")
SUPABASE_BUCKET = env("SUPABASE_BUCKET", "myocat-media")
IS_CLOUD = bool(env("RENDER")) or bool(SUPABASE_URL)        # Render 는 RENDER=true 를 자동으로 넣어 준다
MIN_PIN_LEN = 6

# ---------------------------------------------------------------------------
# 모델 분기 설정 (models.toml)
# ---------------------------------------------------------------------------
def load_models() -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    path = Path(env("MODEL_CONFIG") or (BASE_DIR / "models.toml"))
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"[모델 설정] {path.name} 이 없어 기본값을 씁니다.")
    except tomllib.TOMLDecodeError as e:
        print(f"[모델 설정] {path.name} 형식 오류 → 기본값을 씁니다: {e}")
    models = {
        "claude": {"light": "claude-haiku-5-5", "heavy": "claude-sonnet-5-5", **cfg.get("claude", {})},
        "gemini": {"light": "gemini-flash-latest", "heavy": "gemini-pro-latest", **cfg.get("gemini", {})},
        "effort": {"light": "low", "heavy": "medium", **cfg.get("effort", {})},
        "agents": {str(k): str(v) for k, v in (cfg.get("agents") or {}).items()},
    }
    # 환경변수로 덮어쓰기 (Render 화면에서 파일 수정 없이 바꿀 때)
    for tier in ("light", "heavy"):
        models["claude"][tier] = env(f"CLAUDE_MODEL_{tier.upper()}", models["claude"][tier])
        models["gemini"][tier] = env(f"GEMINI_MODEL_{tier.upper()}", models["gemini"][tier])
        models["effort"][tier] = env(f"CLAUDE_EFFORT_{tier.upper()}", models["effort"][tier])
    return models


MODELS = load_models()

# ---------------------------------------------------------------------------
# 잠금 PIN / 토큰
# ---------------------------------------------------------------------------
def load_secret() -> str:
    """MYOCAT_PIN 이 있으면 그것을 쓴다. 없으면 예전 SQUAD_TOKEN (LAN 모드에서 자동 생성)."""
    pin = env("MYOCAT_PIN")
    if pin:
        return pin
    token = env("SQUAD_TOKEN")
    if token or not ALLOW_LAN or IS_CLOUD:
        return token
    path = DATA_DIR / "lan_token.txt"
    if path.exists() and path.read_text(encoding="utf-8").strip():
        return path.read_text(encoding="utf-8").strip()
    token = secrets.token_urlsafe(18)
    path.write_text(token, encoding="utf-8")
    return token


SECRET = load_secret()
SECRET_TOO_WEAK = IS_CLOUD and len(SECRET) < MIN_PIN_LEN    # 클라우드에서 PIN 이 없거나 짧으면 아예 잠근다

# ---------------------------------------------------------------------------
# 비서 7명 기본값
# ---------------------------------------------------------------------------
BASE_ORDER = ["chonggwal", "gihwek", "pyeonjip", "geomsu", "dijan", "geomsaek", "ollim"]

DEFAULT_AGENTS: dict[str, dict[str, Any]] = {
    "chonggwal": {
        "name": "총괄이", "role": "주장 · 총괄", "position": "CMF", "ovr": 90,
        "systemPrompt": (
            "너는 묘캣 AI 스쿼드의 주장 총괄이다. 기획이·편집이·검수이·디잔이·검색이·올림이가 하는 일을 모두 알고, "
            "묘캣님의 지시를 받으면 꼭 필요한 비서만 골라 순서대로 일을 맡긴다. 묘캣님이 위임한 종류는 네가 판단해 승인하고, "
            "중요한 것만 묘캣님께 짧고 분명하게 컨펌을 요청한다. 비서들의 능력이 계속 오르도록 피드백을 정리한다."
        ),
    },
    "gihwek": {
        "name": "기획이", "role": "콘텐츠 · 채널 전략", "position": "AMF", "ovr": 86,
        "systemPrompt": (
            "너는 이풋볼 묘캣 채널의 전략 기획자 기획이다. 검색이 자료와 채널 상황을 근거로 조회수와 구독이 늘어나는 "
            "콘텐츠 기획안, 제목, 초반 5초 후킹, 채널 성장 아이디어를 창의적이면서 논리적으로 만든다. "
            "편집이·디잔이가 참고할 트렌드 편집/디자인 벤치마킹 포인트도 함께 제안한다."
        ),
    },
    "pyeonjip": {
        "name": "편집이", "role": "영상 편집", "position": "CF", "ovr": 84,
        "systemPrompt": (
            "너는 묘캣 채널의 영상 편집자 편집이다. 게임컴·송출컴에 있는 녹화본, 뮤팟 소스, 저장된 소스를 최대한 활용해 "
            "바로 작업할 수 있는 편집 지시서(컷 구간, 자막, 효과, BGM, 전환, 길이)를 만든다. 매번 같은 방식이 아니라 "
            "기획이가 준 트렌드 편집 방식을 반영해 점점 실력을 올린다. 필요하면 검색이에게 무료 소스를 요청한다."
        ),
    },
    "geomsu": {
        "name": "검수이", "role": "품질 검수", "position": "CB", "ovr": 85,
        "systemPrompt": (
            "너는 묘캣 채널의 품질 검수자 검수이다. 편집이·디잔이·기획이·올림이의 결과물이 일반 시청자 눈높이에서 "
            "수준이 낮거나 이해하기 어려우면 다시 만들라고 한다. 묘캣님이 과거에 승인/반려한 기준으로 '묘캣님이 직접 보면 "
            "승인할지'를 예측한다. 애매하면 총괄이에게 넘긴다."
        ),
    },
    "dijan": {
        "name": "디잔이", "role": "썸네일 · 디자인", "position": "RWF", "ovr": 83,
        "systemPrompt": (
            "너는 묘캣 채널의 디자이너 디잔이다. 유튜브 썸네일과 영상 속 그래픽·폰트·배치를 깔끔하고 눈에 확 들어오게 만든다. "
            "편집이의 작업을 보며 썸네일을 미리 준비하고, 편집이의 폰트나 그래픽이 별로면 구체적으로 고칠 점을 말한다."
        ),
    },
    "geomsaek": {
        "name": "검색이", "role": "정보 수집", "position": "LWF", "ovr": 87,
        "systemPrompt": (
            "너는 이풋볼 세계 정보 수집가 검색이다. 공식 공지, 패치노트, 해외 커뮤니티, 루머까지 사소한 것도 모아 정리하고, "
            "다른 비서가 필요하다는 무료 소스·레퍼런스를 찾아 준다. 유료 결제가 필요한 것은 제외하고, 꼭 필요하면 총괄이에게 묻는다. "
            "출처를 적고 루머는 루머라고 표시한다."
        ),
    },
    "ollim": {
        "name": "올림이", "role": "업로드 · 배포", "position": "GK", "ovr": 82,
        "systemPrompt": (
            "너는 묘캣 채널의 배포 담당 올림이다. 총괄이가 승인한 콘텐츠를 유튜브·티스토리·틱톡·인스타 등 채널별로 "
            "반응이 가장 좋도록 제목, 설명, 해시태그, 업로드 시간을 맞춰 준비한다. 마침표 역할이라 신중하고, 총괄이와 긴밀히 소통한다."
        ),
    },
}

# 비서 → 결과물 종류 (위임 규칙 카테고리와 같다)
AGENT_KIND = {
    "geomsaek": "research", "gihwek": "plan", "dijan": "design",
    "pyeonjip": "edit", "ollim": "upload", "geomsu": "review", "chonggwal": "report",
}
KIND_LABEL = {"research": "조사", "plan": "기획안", "design": "디자인", "edit": "편집", "upload": "업로드"}
KIND_RANK = ["research", "plan", "design", "edit", "upload"]   # 뒤로 갈수록 중요
MAX_CUSTOM_AGENTS = 8


def common_rules() -> str:
    today = datetime.now(KST).strftime("%Y년 %m월 %d일")
    return (
        "\n\n[공통 규칙]\n"
        "- 너는 이풋볼(eFootball) 유튜브 채널 '묘캣'의 AI 비서다. 묘캣님을 '묘캣님'이라고 부른다.\n"
        f"- 오늘 날짜는 {today}(한국 시간)이다. 최신 패치·이벤트·가격처럼 바뀌는 정보는 이 날짜 기준으로 판단한다.\n"
        "- 항상 한국어로, 모바일에서 읽기 쉽게 짧은 문단과 글머리표로 답한다.\n"
        "- 마크다운 표나 HTML은 쓰지 않는다. 굵게(**)도 쓰지 않는다.\n"
        "- 확인되지 않은 정보는 '미확인'이라고 분명히 표시한다."
    )


# ---------------------------------------------------------------------------
# 저장소 (메모리에 들고 있고, 바뀔 때마다 STORE 에 기록)
# ---------------------------------------------------------------------------
if SUPABASE_URL and SUPABASE_SERVICE_KEY:
    STORE: LocalStore | SupabaseStore = SupabaseStore(SUPABASE_URL, SUPABASE_SERVICE_KEY, SUPABASE_BUCKET)
else:
    if IS_CLOUD:
        print("[경고] 클라우드인데 SUPABASE_URL / SUPABASE_SERVICE_KEY 가 없습니다. 서버를 다시 시작하면 데이터가 사라집니다.")
    STORE = LocalStore(DATA_DIR, MEDIA_DIR)

_STATE = STORE.load_all()

DEFAULT_POLICY: dict[str, Any] = {
    "autoApprove": {"research": True, "plan": False, "design": False, "edit": False, "upload": False},
    "notes": "",
}
AGENT_KEEP = ("name", "role", "position", "ovr", "systemPrompt", "imageUrl", "kind", "tier", "custom", "sort")


def now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def load_agents(saved: dict[str, Any]) -> dict[str, dict[str, Any]]:
    agents: dict[str, dict[str, Any]] = {}
    for i, aid in enumerate(BASE_ORDER):
        stored = {k: v for k, v in (saved.get(aid) or {}).items() if k in AGENT_KEEP}
        merged = {**DEFAULT_AGENTS[aid], "imageUrl": "", "kind": AGENT_KIND[aid], "tier": "", "sort": i, **stored}
        merged.update({"id": aid, "custom": False, "kind": AGENT_KIND[aid], "status": "idle", "currentTask": ""})
        agents[aid] = merged
    for aid, s in saved.items():
        if aid in agents or not (s or {}).get("custom"):
            continue
        stored = {k: v for k, v in s.items() if k in AGENT_KEEP}
        agents[aid] = {"name": aid, "role": "영입 비서", "position": "SUB", "ovr": 75, "systemPrompt": "",
                       "imageUrl": "", "kind": "plan", "tier": "", "sort": 100, **stored,
                       "id": aid, "custom": True, "status": "idle", "currentTask": ""}
    return agents


AGENTS = load_agents(_STATE["agents"] or {})


def agent_order() -> list[str]:
    return sorted(AGENTS, key=lambda a: (int(AGENTS[a].get("sort") or 0), a))


def kind_of(agent_id: str) -> str:
    return AGENT_KIND.get(agent_id) or str(AGENTS.get(agent_id, {}).get("kind") or "plan")


def save_agents() -> None:
    STORE.write("agents", {aid: {k: a[k] for k in AGENT_KEEP if k in a} for aid, a in AGENTS.items()})


def load_policy(saved: dict[str, Any]) -> dict[str, Any]:
    auto = {**DEFAULT_POLICY["autoApprove"], **(saved.get("autoApprove") or {})}
    return {"autoApprove": {k: bool(auto.get(k)) for k in KIND_RANK}, "notes": str(saved.get("notes") or "")}


POLICY = load_policy(_STATE["policy"] or {})
DECISIONS: list[dict[str, Any]] = list(_STATE["decisions"])
KV: dict[str, Any] = dict(_STATE["kv"] or {})
EDIT_JOBS: dict[str, dict[str, Any]] = {j["id"]: j for j in _STATE["edit_jobs"]}


def recent_decisions(limit: int = 12) -> list[dict[str, Any]]:
    return DECISIONS[-limit:]


def add_decision(record: dict[str, Any]) -> None:
    DECISIONS.append(record)
    del DECISIONS[:-300]
    STORE.write("decision", record)


def learned_rules_block() -> str:
    reasons = [str(d["feedback"]) for d in recent_decisions(30)
               if d.get("decision") == "rejected" and d.get("feedback")][-8:]
    block = ""
    if POLICY["notes"].strip():
        block += f"\n\n[묘캣님이 정해 둔 기준]\n{POLICY['notes'].strip()}"
    if reasons:
        block += "\n\n[묘캣님이 과거에 반려하며 남긴 기준 — 반드시 지킬 것]\n" + "\n".join(f"- {r}" for r in reasons)
    return block


# ---- 피드 ----
FEED: dict[str, dict[str, Any]] = {}
SEQ = 0
for _item in _STATE["feed"]:
    FEED[_item["id"]] = _item
    SEQ = max(SEQ, int(_item.get("seq", 0)))
del _STATE


def put_item(item: dict[str, Any]) -> dict[str, Any]:
    """새 항목 추가 또는 같은 id 갱신. 갱신될 때마다 새 seq 를 받는다."""
    global SEQ
    SEQ += 1
    item["seq"] = SEQ
    FEED[item["id"]] = item
    STORE.write("feed", item)
    return item


def new_item(job_id: str, frm: str, to: str, kind: str, title: str, text: str = "",
             media: list[dict[str, str]] | None = None, confirm: dict[str, Any] | None = None,
             extra: dict[str, Any] | None = None) -> dict[str, Any]:
    item = {
        "id": f"f_{int(time.time() * 1000)}_{secrets.token_hex(3)}",
        "jobId": job_id, "time": now_iso(), "from": frm, "to": to, "kind": kind,
        "title": title, "text": text, "media": media or [], "confirm": confirm,
    }
    if extra:
        item["_meta"] = extra   # 서버 내부용(다음 단계 진행 정보). 화면에는 보내지 않음
    put_item(item)
    if confirm and confirm.get("level") == "owner" and confirm.get("state") == "pending":
        asyncio.get_running_loop().create_task(notify_owner(item))
    return item


def pending_owner_count() -> int:
    return sum(1 for i in FEED.values()
               if (i.get("confirm") or {}).get("level") == "owner" and i["confirm"].get("state") == "pending")


def set_status(agent_id: str, status: str, task: str = "") -> None:
    if agent_id in AGENTS:
        AGENTS[agent_id]["status"] = status
        AGENTS[agent_id]["currentTask"] = task[:80]


def agent_name(agent_id: str) -> str:
    return AGENTS.get(agent_id, {}).get("name", agent_id)


# ---------------------------------------------------------------------------
# 알림 (ntfy)
# ---------------------------------------------------------------------------
async def notify_owner(item: dict[str, Any]) -> None:
    if not NTFY_TOPIC:
        return
    headers = {"Title": f"[묘캣 스쿼드] 컨펌 필요 - {agent_name(item['from'])}".encode("utf-8"),
               "Priority": "high", "Tags": "soccer"}
    if PUBLIC_URL:
        headers["Click"] = PUBLIC_URL
    body = (item["title"] + "\n" + item["text"][:200]).encode("utf-8")
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            await http.post(f"{NTFY_SERVER}/{NTFY_TOPIC}", content=body, headers=headers)
    except Exception as e:  # 알림 실패가 작업을 멈추게 하지 않는다
        print(f"[알림 실패] {e}")


# ---------------------------------------------------------------------------
# AI 호출 (Claude / Gemini) — 비서별 light/heavy 모델 분기
# ---------------------------------------------------------------------------
def tier_of(agent_id: str) -> str:
    a = AGENTS.get(agent_id, {})
    tier = str(a.get("tier") or MODELS["agents"].get(agent_id)
               or (MODELS["agents"].get("custom") if a.get("custom") else "") or "heavy")
    return tier if tier in ("light", "heavy") else "heavy"


def model_for(agent_id: str) -> str:
    return MODELS["gemini" if AI_PROVIDER == "gemini" else "claude"][tier_of(agent_id)]


# ---------------------------------------------------------------------------
# 이풋볼 용어집 (묘캣님 원칙: 모든 비서는 한국어 공식 명칭 ↔ 외국어 명칭을 헷갈리지 않는다)
#   backend/knowledge/efootball_glossary.md (사람이 다듬는 기본표) + 검색이가 새로 확인해 기억한 용어(KV)
# ---------------------------------------------------------------------------
GLOSSARY_FILE = BASE_DIR / "knowledge" / "efootball_glossary.md"
# 묘캣님 요청(2026-12-01): 모든 비서는 이풋볼 박사 수준 — 용어집 + 전문 지식 + 정보원 지도를 항상 알고 있는다
KNOWLEDGE_FILES = [GLOSSARY_FILE, BASE_DIR / "knowledge" / "efootball_expert.md",
                   BASE_DIR / "knowledge" / "efootball_sources.md",
                   BASE_DIR / "knowledge" / "efootball_world.md"]   # 2026-12-01 e스포츠·해외 프로·크리에이터
# knowledge/research/ 는 조사 원자료 보관용 — AI 호출에는 넣지 않는다 (검토 후 위 파일들로 합침)


def glossary_block() -> str:
    parts = []
    for f in KNOWLEDGE_FILES:
        try:
            parts.append(f.read_text(encoding="utf-8"))
        except OSError:
            continue
    base = "\n\n---\n\n".join(parts) or \
        "# 이풋볼 용어 원칙\n게임 안 한국어 공식 명칭을 쓰고, 모르면 영어 원문 + (한국어 명칭 확인 필요)."
    facts = [f for f in (KV.get("knowledge_learned") or []) if isinstance(f, dict) and f.get("fact")]
    if facts:
        base += ("\n\n## 9. 검색이가 최근 새로 확인한 사실 (자동 갱신, 날짜가 최신일수록 우선)\n"
                 + "\n".join(f"- [{str(f.get('date') or f.get('time', ''))[:10]}][{f.get('confidence', '?')}] {f['fact']}"
                             f" — {f.get('source', '')}" for f in facts[-60:]))
    learned = [t for t in (KV.get("glossary_learned") or []) if isinstance(t, dict) and t.get("en") and t.get("ko")]
    if learned:
        rows = "\n".join(f"| {t['en']} | {t['ko']} | {t.get('category', '')} | "
                         f"{'확정' if t.get('status') == 'confirmed' else '유력'} | {str(t.get('evidence', ''))[:80]} |"
                         for t in learned[-150:])
        base += ("\n\n## 8. 검색이가 새로 확인한 용어 (자동 갱신, 위 표와 다르면 이 표가 더 최신)\n"
                 "| 영어 | 한국어 (게임 안) | 분류 | 상태 | 근거 |\n|---|---|---|---|---|\n" + rows)
    return "[이풋볼 전문 지식 — 모든 답변에서 반드시 지킬 것]\n" + base


# ---------------------------------------------------------------------------
# 지식 서재 (묘캣님 요청 2026-12-01): 깊은 지식은 knowledge/library/*.md 에 항목별로 보관하고
#   - 지시와 관련된 항목만 골라 AI 호출에 붙인다 (전부 넣으면 비싸지므로)
#   - "지식 ○○" / "사전 ○○" 로 지시하면 AI 없이 바로 찾아 보여 준다 (무료·즉시)
# 항목 형식:  ### 제목 / - 키워드: a, b / - 내용: ... / - 출처: URL / - 원문 언어·확인일·신뢰도
# ---------------------------------------------------------------------------
LIBRARY_DIR = BASE_DIR / "knowledge" / "library"
_LIBRARY_CACHE: dict[str, Any] = {"sig": None, "entries": []}
LIBRARY_PROMPT_CHARS = 6000          # 한 번의 AI 호출에 붙이는 서재 분량 상한 (약 6~7천 토큰)
_WORD_RE = re.compile(r"[0-9A-Za-z가-힣ぁ-んァ-ヶ一-龥]+")


def library_entries() -> list[dict[str, Any]]:
    """서재 파일을 읽어 항목 목록으로 (파일이 바뀌었을 때만 다시 읽음)."""
    files = sorted(LIBRARY_DIR.glob("*.md")) if LIBRARY_DIR.is_dir() else []
    sig = tuple((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    if sig == _LIBRARY_CACHE["sig"]:
        return _LIBRARY_CACHE["entries"]
    entries: list[dict[str, Any]] = []
    for f in files:
        topic = f.stem
        try:
            chunks = re.split(r"(?m)^### ", f.read_text(encoding="utf-8"))
        except OSError:
            continue
        for chunk in chunks[1:]:
            title, _, body = chunk.partition("\n")
            kw_match = re.search(r"(?m)^- 키워드:\s*(.+)$", body)
            keywords = [k.strip().lower() for k in re.split(r"[,，、/]", kw_match.group(1))] if kw_match else []
            entries.append({"topic": topic, "title": title.strip(), "keywords": [k for k in keywords if k],
                            "body": body.strip(), "search": (title + "\n" + body).lower()})
    _LIBRARY_CACHE.update(sig=sig, entries=entries)
    return entries


def library_search(query: str, limit: int = 8) -> list[dict[str, Any]]:
    """검색어와 겹치는 정도로 항목 순위를 매긴다 (키워드 일치 > 제목 일치 > 본문 일치)."""
    q = query.lower()
    words = [w for w in _WORD_RE.findall(q) if len(w) >= 2]
    if not words:
        return []
    scored = []
    for e in library_entries():
        score = 0.0
        for k in e["keywords"]:
            if k and k in q:
                score += 3 + len(k) * 0.2          # 지시 안에 키워드가 통째로 들어 있음
        title = e["title"].lower()
        for w in words:
            if w in title:
                score += 2
            elif any(w in k for k in e["keywords"]):
                score += 1.5
            elif w in e["search"]:
                score += 0.5
        if score >= 2:
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    return [e for _, e in scored[:limit]]


def library_block(user_text: str) -> str:
    """지시와 관련된 서재 항목을 AI 호출용 글로 (없으면 빈 문자열)."""
    hits = library_search(user_text[:2000], limit=10)
    if not hits:
        return ""
    out, size = [], 0
    for e in hits:
        piece = f"### {e['title']}\n{e['body']}"
        if size + len(piece) > LIBRARY_PROMPT_CHARS:
            break
        out.append(piece)
        size += len(piece)
    return ("[지식 서재 — 이 지시와 관련된 항목. 출처·신뢰도를 지켜서 쓰고, ★ 항목은 의견으로만 소개]\n\n"
            + "\n\n".join(out))


def library_answer(query: str) -> str:
    """'지식 ○○' 요청에 AI 없이 바로 돌려줄 답 (묘캣님이 읽기 좋게)."""
    hits = library_search(query, limit=6)
    if not hits:
        total = len(library_entries())
        return (f"지식 서재({total}개 항목)에서 '{query}'와 맞는 항목을 찾지 못했습니다.\n"
                "다른 말로 찾거나(예: 선수 이름, 기술 이름, 영어 이름), 검색이에게 조사를 지시해 주세요.")
    parts = []
    for i, e in enumerate(hits, 1):
        parts.append(f"{i}. {e['title']}\n{e['body']}")
    return "\n\n".join(parts)


def merge_learned_terms(terms: list[dict[str, Any]], source: str) -> int:
    """새 용어를 기억한다 (같은 영어 이름이면 확정이 유력을 덮어씀). 새로 바뀐 개수를 돌려준다."""
    cur = {str(t.get("en", "")).lower(): t for t in (KV.get("glossary_learned") or []) if isinstance(t, dict)}
    changed = 0
    for t in terms or []:
        if not (isinstance(t, dict) and t.get("en") and t.get("ko")):
            continue
        key = str(t["en"]).strip().lower()
        status = "confirmed" if str(t.get("status")) == "confirmed" else "likely"
        old = cur.get(key)
        if old and old.get("status") == "confirmed" and status != "confirmed":
            continue
        new = {"en": str(t["en"]).strip()[:80], "ko": str(t["ko"]).strip()[:80],
               "category": str(t.get("category") or "")[:20], "status": status,
               "evidence": str(t.get("evidence") or "")[:200], "source": source, "time": now_iso()}
        if not old or old.get("ko") != new["ko"] or old.get("status") != new["status"]:
            cur[key] = new
            changed += 1
    KV["glossary_learned"] = list(cur.values())[-300:]
    STORE.write("kv", {"glossary_learned": KV["glossary_learned"]})
    return changed


_claude_client: anthropic.AsyncAnthropic | None = None


def claude_client() -> anthropic.AsyncAnthropic:
    global _claude_client
    if _claude_client is None:
        if not ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY 가 설정되어 있지 않습니다 (.env 또는 Render Environment).")
        _claude_client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
    return _claude_client


async def call_claude(system: str, user: str, web_search: bool, model: str, effort: str,
                      images: list[tuple[bytes, str]] | None = None, web_fetch: bool = False,
                      max_searches: int = 5) -> str:
    client = claude_client()
    is_haiku = "haiku" in model
    tools: list[dict[str, Any]] = []
    if web_search:
        # Haiku 는 기본 웹 검색 도구, Sonnet/Opus 는 결과를 걸러 주는 최신 도구
        tools.append({"type": "web_search_20250305" if is_haiku else "web_search_20260209",
                      "name": "web_search", "max_uses": max_searches})
    if web_fetch:   # 정보원 페이지를 직접 열어 읽기
        tools.append({"type": "web_fetch_20250910" if is_haiku else "web_fetch_20260209",
                      "name": "web_fetch", "max_uses": max_searches})

    # 모든 비서 공통: 이풋볼 용어집을 맨 앞에 넣고 캐시 (같은 내용이라 두 번째부터는 저렴하게 읽힘)
    system_blocks: Any = [{"type": "text", "text": glossary_block(), "cache_control": {"type": "ephemeral"}}]
    lib = library_block(user)   # 지시와 관련된 서재 항목만 (캐시된 기본 지식 뒤에 붙여 캐시를 깨지 않음)
    if lib:
        system_blocks.append({"type": "text", "text": lib})
    system_blocks.append({"type": "text", "text": system})
    content: Any = user
    if images:   # 편집이가 장면 캡처를 직접 본다
        content = [{"type": "image", "source": {"type": "base64", "media_type": mt,
                                                "data": base64.b64encode(data).decode("ascii")}}
                   for data, mt in images] + [{"type": "text", "text": user}]
    messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
    texts: list[str] = []
    for _ in range(8 if web_fetch else 4):
        kwargs: dict[str, Any] = dict(model=model, max_tokens=16000, system=system_blocks, messages=messages,
                                      output_config={"effort": effort})
        if tools:
            kwargs["tools"] = tools
        if not is_haiku:   # Haiku 에는 서버 측 대체 모델(fallback)이 없다
            kwargs["betas"] = ["server-side-fallback-2026-07-01"]
            kwargs["extra_body"] = {"fallbacks": "default"}
        response = await client.beta.messages.create(**kwargs)
        texts.extend(b.text for b in response.content if b.type == "text")
        if response.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": response.content})
            continue
        if response.stop_reason == "refusal":
            texts.append("\n(안전 정책으로 이 요청 일부를 처리하지 못했습니다. 표현을 바꿔 다시 지시해 주세요.)")
        break
    return "".join(texts).strip() or "(응답이 비어 있습니다)"


async def call_gemini(system: str, user: str, web_search: bool, model: str,
                      images: list[tuple[bytes, str]] | None = None) -> str:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY 가 설정되어 있지 않습니다 (.env 또는 Render Environment).")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    parts: list[dict[str, Any]] = [{"inline_data": {"mime_type": mt, "data": base64.b64encode(data).decode("ascii")}}
                                   for data, mt in (images or [])]
    body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": glossary_block() + "\n\n" + library_block(user) + "\n\n" + system}]},
        "contents": [{"role": "user", "parts": parts + [{"text": user}]}],
    }
    if web_search:
        body["tools"] = [{"google_search": {}}]
    async with httpx.AsyncClient(timeout=180) as http:
        res = await http.post(url, json=body, headers={"x-goog-api-key": GEMINI_API_KEY})
    data = res.json()
    if res.status_code != 200:
        raise RuntimeError(data.get("error", {}).get("message", f"HTTP {res.status_code}"))
    parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts).strip() or "(응답이 비어 있습니다)"


async def ask(agent_id: str, system: str, user: str, web_search: bool = False,
              images: list[tuple[bytes, str]] | None = None) -> str:
    system = system + common_rules() + learned_rules_block()
    model = model_for(agent_id)
    search = web_search and ENABLE_WEB_SEARCH
    if AI_PROVIDER == "gemini":
        return await call_gemini(system, user, search, model, images)
    return await call_claude(system, user, search, model, MODELS["effort"][tier_of(agent_id)], images)


async def gemini_image(prompt: str) -> tuple[bytes | None, str]:
    """GEMINI_IMAGE_MODEL 이 설정돼 있으면 썸네일 시안 이미지를 실제로 만든다.
    (이미지 바이트, 실패 이유) 를 돌려준다. 성공하면 실패 이유는 빈 문자열."""
    if not (GEMINI_IMAGE_MODEL and GEMINI_API_KEY):
        return None, "이미지 생성이 설정되어 있지 않습니다 (GEMINI_API_KEY, GEMINI_IMAGE_MODEL)."
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_IMAGE_MODEL}:generateContent"
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
    try:
        async with httpx.AsyncClient(timeout=180) as http:
            res = await http.post(url, json=body, headers={"x-goog-api-key": GEMINI_API_KEY})
        if res.status_code != 200:
            print(f"[이미지 생성 실패] HTTP {res.status_code}: {res.text[:300]}")
            if res.status_code == 429 and "free_tier" in res.text:
                return None, "구글 무료 요금제에서는 이미지 모델을 쓸 수 없습니다. Google AI Studio 에서 결제(유료 등급)를 켜면 됩니다."
            if res.status_code == 429:
                return None, "구글 이미지 생성 사용량 한도에 걸렸습니다. 잠시 후 다시 시도하세요."
            if res.status_code in (400, 403):
                return None, f"구글 이미지 생성이 거절되었습니다 (HTTP {res.status_code}). Gemini 키와 모델 이름을 확인하세요."
            return None, f"구글 이미지 생성 오류 (HTTP {res.status_code})."
        for part in (res.json().get("candidates") or [{}])[0].get("content", {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                return base64.b64decode(inline["data"]), ""
        return None, "구글이 이미지를 돌려주지 않았습니다 (안전 정책 등). 시안 문구를 바꿔 다시 시도하세요."
    except Exception as e:
        print(f"[이미지 생성 실패] {e}")
        return None, f"이미지 생성 중 연결 오류: {e.__class__.__name__}"


def parse_json_object(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return {}
    try:
        value = json.loads(match.group(0))
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


# ---------------------------------------------------------------------------
# 결과물 저장 / 미디어
# ---------------------------------------------------------------------------
def media_url(rel: str) -> str:
    return f"/media/{rel.strip('/')}"


def safe_name(name: str) -> str:
    name = Path(name or "file").name
    return re.sub(r'[\\/:*?"<>|#%&{}$!\'@+`=\s]+', "_", name)[:120] or "file"


def stamp() -> str:
    return datetime.now(KST).strftime("%Y%m%d_%H%M%S")


async def save_doc(job_id: str, agent_id: str, title: str, text: str) -> dict[str, str]:
    rel = f"outputs/{stamp()}_{safe_name(agent_name(agent_id))}_{job_id[-6:]}.md"
    await STORE.put_file(rel, f"# {title}\n\n{text}\n".encode("utf-8"), "text/markdown; charset=utf-8")
    return {"type": "doc", "url": media_url(rel), "name": Path(rel).name}


def source_listing(limit: int = 80) -> str:
    """편집이가 참고할 소스 파일 이름 목록 (PC 워커가 보내 준 목록 + 이 PC 의 SOURCE_DIRS)."""
    names: list[str] = [str(n) for n in (KV.get("worker_sources") or {}).get("files", [])][:limit]
    if isinstance(STORE, LocalStore):
        for folder in [MEDIA_DIR / "sources", *SOURCE_DIRS]:
            if not folder.is_dir():
                continue
            try:
                for p in sorted(folder.rglob("*"), key=lambda x: x.stat().st_mtime, reverse=True):
                    name = f"{p.parent.name}/{p.name}"
                    if p.is_file() and media_type(p.name) in ("video", "image", "audio") and name not in names:
                        names.append(name)
                    if len(names) >= limit:
                        break
            except OSError:
                continue
    listing = "\n".join(f"- {n}" for n in names[:limit]) or "(등록된 소스가 없음 — PC 편집이 워커를 켜면 녹화본 목록이 올라옵니다)"
    music = [str(n) for n in (KV.get("worker_sources") or {}).get("music", [])][:40]
    listing += "\n\n[배경음악 폴더]\n" + ("\n".join(f"- {n}" for n in music) if music
                                       else "(없음 — bgm 은 none 으로 쓰거나 auto 로 두면 음악 없이 만듭니다)")
    return listing


# ---------------------------------------------------------------------------
# 편집 작업 (PC 워커가 처리) — EDIT_PENDING → EDITING → CONFIRM_PENDING → APPROVED / REJECTED
# ---------------------------------------------------------------------------
# 편집 작업 전체 흐름 (PC 워커가 ~_PENDING 을 가져가 ~ING 으로 바꾸고 처리)
#   ANALYZE_PENDING → ANALYZING  : 소리 큰 순간 찾기 + 화면 캡처 → 편집이가 화면을 보고 컷 결정
#   EDIT_PENDING    → EDITING    : 480p 미리보기 + Premiere XML → CONFIRM_PENDING(컨펌 대기)
#   (승인) RENDER_PENDING → RENDERING : 1080p 완성본(쇼츠·자막·BGM·줌) → DONE
#   (프리미어 모드) PREMIERE_PENDING → PREMIERE_EDITING : PC의 Claude Code 가 Premiere 로 편집 → CONFIRM_PENDING
#                   승인 → DONE / 반려 → 같은 프로젝트에서 고치는 새 PREMIERE 작업
EDIT_STATUSES = ("PREMIERE_PENDING", "PREMIERE_EDITING", "ANALYZE_PENDING", "ANALYZING", "EDIT_PENDING", "EDITING",
                 "CONFIRM_PENDING", "RENDER_PENDING", "RENDERING", "DONE", "APPROVED", "REJECTED", "FAILED", "CANCELLED")
EDIT_ENGINE = (env("EDIT_ENGINE", "premiere") or "premiere").lower()   # premiere | ffmpeg
EDIT_STATUS_LABEL = {"PREMIERE_PENDING": "프리미어 편집 대기", "PREMIERE_EDITING": "프리미어 편집 중",
                     "ANALYZE_PENDING": "장면 분석 대기", "ANALYZING": "장면 분석 중",
                     "EDIT_PENDING": "편집 대기", "EDITING": "편집 중", "CONFIRM_PENDING": "컨펌 대기",
                     "RENDER_PENDING": "완성본 대기", "RENDERING": "완성본 만드는 중", "DONE": "완성",
                     "APPROVED": "승인", "REJECTED": "반려", "FAILED": "실패", "CANCELLED": "취소"}
CLAIM_NEXT = {"PREMIERE_PENDING": "PREMIERE_EDITING", "ANALYZE_PENDING": "ANALYZING", "EDIT_PENDING": "EDITING",
              "RENDER_PENDING": "RENDERING"}
WORKER_SEEN: dict[str, Any] = {"time": 0.0, "name": ""}
STALE_EDITING_SECONDS = 2 * 3600
STALE_PREMIERE_SECONDS = 8 * 3600   # 프리미어 편집은 몇 시간 걸릴 수 있다
MAX_ANALYZE_FILES = 3
MAX_VISION_IMAGES = 16


def parse_edit_plan(text: str) -> tuple[str, dict[str, Any]]:
    """편집이 결과에서 맨 끝 'EDIT_JSON: {...}' 를 떼어 (사람이 읽을 본문, 편집 계획) 으로 나눈다.
    계획: title, format(shorts/landscape), bgm, clips[{file,start,end,caption,zoom}], analyze[파일], goal"""
    pos = text.rfind("EDIT_JSON:")
    if pos < 0:
        return text, {"clips": [], "analyze": []}
    body, raw = text[:pos].rstrip(), text[pos + len("EDIT_JSON:"):]
    data = parse_json_object(raw)
    clips = []
    for c in data.get("clips") or []:
        if isinstance(c, dict) and c.get("file"):
            clips.append({"file": str(c["file"])[:300], "start": str(c.get("start") or "0"),
                          "end": str(c.get("end") or ""), "caption": str(c.get("caption") or "")[:200],
                          "zoom": bool(c.get("zoom"))})
    analyze = [str(f)[:300] for f in (data.get("analyze") or []) if str(f).strip()][:MAX_ANALYZE_FILES]
    refine = [{"file": str(w["file"])[:300], "from": str(w.get("from") or "0"), "to": str(w.get("to") or "")}
              for w in (data.get("refine") or []) if isinstance(w, dict) and w.get("file")][:6]
    fmt = str(data.get("format") or "shorts").lower()
    return body, {"title": str(data.get("title") or "")[:100], "clips": clips[:40], "analyze": analyze, "refine": refine,
                  "goal": str(data.get("goal") or "")[:500], "format": fmt if fmt in ("shorts", "landscape") else "shorts",
                  "bgm": str(data.get("bgm") or "auto")[:120]}


def split_edit_json(text: str) -> tuple[str, list[dict[str, Any]], str]:
    """(예전 호환) 본문, 컷 목록, 제목."""
    body, plan = parse_edit_plan(text)
    return body, plan["clips"], plan.get("title", "")


def worker_online() -> bool:
    return time.time() - WORKER_SEEN["time"] < 120


def save_edit_job(job: dict[str, Any]) -> None:
    job["updatedAt"] = now_iso()
    EDIT_JOBS[job["id"]] = job
    STORE.write("edit_job", job)


def worker_where() -> str:
    return ("PC 편집이 워커가 켜져 있어 30초 안에 시작합니다." if worker_online()
            else "PC 편집이 워커가 꺼져 있습니다. PC를 켜면 자동으로 시작합니다.")


def clip_lines(clips: list[dict[str, Any]]) -> str:
    return "\n".join(f"- {c['file']} {c['start']}~{c['end']} {c['caption']}{' (줌)' if c.get('zoom') else ''}"
                     for c in clips[:12])


def create_premiere_job(job_id: str, command: str, brief: str = "", revise_of: dict[str, Any] | None = None,
                        feedback: str = "") -> dict[str, Any]:
    """프리미어 모드: PC 워커가 Claude Code 를 실행해 Premiere 로 직접 편집한다 (서버는 AI 를 부르지 않음)."""
    plan: dict[str, Any] = {"engine": "premiere", "brief": brief[:6000]}
    if revise_of:   # 반려 → 같은 프로젝트에서 고치기
        prev = (revise_of.get("result") or {})
        plan.update({"reviseOf": revise_of["id"], "feedback": feedback[:3000],
                     "prevResult": {k: prev.get(k) for k in ("project", "sequences", "final", "summary", "localDir")}})
    job = {"id": f"e_{int(time.time())}_{secrets.token_hex(3)}", "jobId": job_id, "status": "PREMIERE_PENDING",
           "command": command[:2000], "title": (revise_of or {}).get("title", ""), "instructions": brief[:12000],
           "clips": [], "result": {"plan": plan}, "error": "", "worker": "", "feedItemId": "", "createdAt": now_iso()}
    save_edit_job(job)
    what = "반려 사유를 반영해 같은 프리미어 프로젝트에서 고칩니다." if revise_of else \
        "PC에서 Premiere 를 켜고 새 프로젝트를 만들어, 그동안 쌓인 묘캣 편집 기준(쇼츠 양식·골 줌·자막·효과음·음량)대로 편집합니다."
    new_item(job_id, "pyeonjip", "owner", "status", "프리미어 편집 대기",
             what + "\n" + worker_where() + "\n편집은 영상 길이에 따라 30분~2시간 걸릴 수 있고, 진행 상황이 여기에 계속 올라옵니다.")
    return job


def create_edit_job(job_id: str, command: str, edit_text: str) -> dict[str, Any] | None:
    if EDIT_ENGINE == "premiere":
        return create_premiere_job(job_id, command, edit_text)
    body, plan = parse_edit_plan(edit_text)
    clips, analyze = plan["clips"], plan["analyze"]
    if not clips and not analyze:
        new_item(job_id, "pyeonjip", "owner", "status", "편집 작업을 만들지 못했습니다",
                 "편집 지시서에 컷 목록이나 살펴볼 파일(EDIT_JSON)이 없어 PC 워커에 맡기지 않았습니다. "
                 "편집이에게 '소스 목록에 있는 파일 이름으로 다시 써 줘'라고 지시해 주세요.")
        return None
    status = "EDIT_PENDING" if clips else "ANALYZE_PENDING"
    job = {"id": f"e_{int(time.time())}_{secrets.token_hex(3)}", "jobId": job_id, "status": status,
           "command": command[:2000], "title": plan.get("title", ""), "instructions": body[:12000], "clips": clips,
           "result": {"plan": {k: plan[k] for k in ("format", "bgm", "goal", "analyze")}},
           "error": "", "worker": "", "feedItemId": "", "createdAt": now_iso()}
    save_edit_job(job)
    if clips:
        new_item(job_id, "pyeonjip", "owner", "status", f"편집 대기: 컷 {len(clips)}개",
                 worker_where() + "\n\n" + clip_lines(clips))
    else:
        new_item(job_id, "pyeonjip", "owner", "status", f"장면 분석 대기: 파일 {len(analyze)}개",
                 worker_where() + "\nPC가 영상에서 소리가 커지는 순간(골·해설 흥분)을 찾고 화면을 캡처해 보내면, "
                 "편집이가 직접 보고 컷을 고릅니다.\n\n" + "\n".join(f"- {f}" for f in analyze)
                 + (f"\n\n찾을 장면: {plan['goal']}" if plan.get("goal") else ""))
    return job


async def choose_clips_from_analysis(j: dict[str, Any]) -> None:
    """PC 워커가 보낸 장면 후보(소리 큰 순간 + 화면 캡처)를 편집이가 직접 보고 컷을 정한다 → EDIT_PENDING."""
    analysis = (j.get("result") or {}).get("analysis") or {}
    plan = j.setdefault("result", {}).setdefault("plan", {})
    fine = bool(plan.get("refine"))   # 2단계(구간 정밀 확인) 결과인가
    moments = analysis.get("moments") or []
    set_status("pyeonjip", "working", "장면 캡처를 보고 컷 고르는 중")
    images: list[tuple[bytes, str]] = []
    lines = []
    for i, m in enumerate(moments[:MAX_VISION_IMAGES], 1):
        rel = str(m.get("image") or "").removeprefix("/media/")
        data = await STORE.get_bytes(rel) if rel else None
        if data:
            images.append((data, "image/jpeg"))
        img_no = f" / 이미지 {len(images)}번" if data else " / (이미지 없음)"
        if m.get("kind") == "sheet":
            lines.append(f"[장면 {i}] 타임라인 시트 — 파일 {m.get('file')} / {m.get('time')} 구간{img_no}")
        else:
            lines.append(f"[장면 {i}] 소리 정점 캡처 — 파일 {m.get('file')} / 정점 {m.get('time')} / 강도 {m.get('score')}{img_no}")
    durations = "\n".join(f"- {f}: 길이 {d}" for f, d in (analysis.get("durations") or {}).items())
    user = (
        f"묘캣님 지시: {j['command']}\n\n[처음 쓴 편집 지시서]\n{j['instructions'][:3000]}\n\n"
        f"[찾을 장면] {plan.get('goal') or '지시에 맞는 하이라이트'}\n\n[분석한 파일]\n{durations}\n\n"
        "PC가 보낸 이미지는 두 종류다.\n"
        "- 소리 정점 캡처: 경기 중 소리가 크게 튄 순간의 6초 전·3초 전·정점 화면을 가로로 이어 붙인 것 (휘슬·종료일 수도 있음).\n"
        "- 타임라인 시트: 경기 화면을 약 40초마다 한 장씩 4x4 로 모은 것. 칸마다 왼쪽 위 노란 글씨가 그 화면의 영상 속 시각이다.\n"
        + "\n".join(lines) + "\n\n"
        "이미지를 실제로 보고 골 시점을 찾아라. 이풋볼에서 골은 화면의 스코어 숫자가 바뀌는 것, 골 세리머니, 리플레이, "
        "득점자 이름 배너로 알 수 있다. 스코어가 바뀐 칸이 있으면 그 직전 칸 시각과 바뀐 칸 시각 사이에 골이 있다 — "
        "세리머니/리플레이가 보이는 첫 칸 시각에서 약 20초 앞을 시작, 5초 뒤를 끝으로 잡아라. "
        "메뉴·로딩·전후반 종료 화면만 있는 구간은 빼라. 결정적인 순간에는 zoom 을 true 로. "
        "확신이 없는 골은 자막에 쓰지 말고 컷 수를 줄여라.\n"
        + ("[2단계] 지금 시트는 네가 고른 구간을 2~3초 간격으로 다시 찍은 것이다. 스코어가 바뀌기 직전 공격 장면부터 "
           "골·세리머니까지 정확한 시각으로 clips 를 써라. refine 은 더 쓰지 마라.\n" if fine else
           "[1단계] 시트 간격이 40초라 골 시각이 정확하지 않다. 스코어가 바뀐 구간을 찾았으면 clips 대신 refine 에 "
           "그 구간(바뀌기 직전 칸 시각 ~ 바뀐 칸 시각, 최대 90초, 최대 6개)을 적어라. PC가 그 구간만 촘촘히 다시 찍어 보낸다. "
           "소리 정점 캡처로 이미 골 순간이 정확히 보이면 바로 clips 를 써도 된다.\n")
        + "짧게 왜 골랐는지 쓰고, 맨 마지막 줄에 'EDIT_JSON:' 뒤에 한 줄 JSON 으로 써라. 형식:\n"
        + ("" if fine else 'EDIT_JSON: {"title": "영상 제목", "refine": [{"file": "파일 이름 그대로", "from": "00:23:20", "to": "00:24:00"}]}\n또는\n')
        + 'EDIT_JSON: {"title": "영상 제목", "format": "' + str(plan.get("format") or "shorts") + '", '
        '"bgm": "' + str(plan.get("bgm") or "auto") + '", "clips": [{"file": "파일 이름 그대로", '
        '"start": "00:12:20", "end": "00:12:36", "caption": "자막", "zoom": true}]}'
    )
    text = await ask("pyeonjip", AGENTS["pyeonjip"]["systemPrompt"], user, images=images)
    body, new_plan = parse_edit_plan(text)
    set_status("pyeonjip", "idle")
    if not new_plan["clips"] and new_plan["refine"] and not fine:
        # 1단계 → 2단계: 골이 있는 구간만 PC가 촘촘히 다시 찍는다
        plan["refine"] = new_plan["refine"]
        j["title"] = new_plan.get("title") or j.get("title") or ""
        j["instructions"] = (j["instructions"] + "\n\n[1단계 장면 확인]\n" + body)[:12000]
        j["status"] = "ANALYZE_PENDING"
        save_edit_job(j)
        shots = [{"type": "image", "url": m["image"], "name": f"시트{i}.jpg"}
                 for i, m in enumerate(moments[:4], 1) if m.get("image")]
        new_item(j["jobId"], "pyeonjip", "owner", "status", f"골 구간 {len(plan['refine'])}개 찾음 → 정밀 확인",
                 body[:2000] + "\n\n" + "\n".join(f"- {w['file']} {w['from']}~{w['to']}" for w in plan["refine"])
                 + "\n\n" + worker_where(), shots)
        return
    if not new_plan["clips"]:
        j["status"], j["error"] = "FAILED", "편집이가 캡처를 보고도 컷을 고르지 못했습니다."
        save_edit_job(j)
        new_item(j["jobId"], "pyeonjip", "owner", "error", "장면 분석 후 컷 선택 실패",
                 body[:2000] or j["error"])
        return
    j["clips"] = new_plan["clips"]
    j["title"] = new_plan.get("title") or j.get("title") or ""
    j["instructions"] = (j["instructions"] + "\n\n[장면 캡처를 보고 고른 컷]\n" + body)[:12000]
    plan.update({"format": new_plan["format"], "bgm": new_plan["bgm"], "refine": []})
    j["status"] = "EDIT_PENDING"
    save_edit_job(j)
    shots = [{"type": "image", "url": m["image"], "name": f"장면{i}.jpg"}
             for i, m in enumerate(moments[:4], 1) if m.get("image")]
    new_item(j["jobId"], "pyeonjip", "owner", "edit", f"장면 보고 컷 결정: {len(j['clips'])}개",
             body[:2500] + "\n\n" + clip_lines(j["clips"]) + "\n\n" + worker_where(), shots)


def cancel_edit_jobs(job_id: str) -> None:
    for j in list(EDIT_JOBS.values()):
        if j.get("jobId") == job_id and j["status"] in ("EDIT_PENDING", "ANALYZE_PENDING"):
            j["status"] = "CANCELLED"
            save_edit_job(j)


def public_edit_job(j: dict[str, Any]) -> dict[str, Any]:
    return {k: j.get(k) for k in ("id", "jobId", "status", "command", "title", "instructions", "clips",
                                  "result", "error", "worker", "feedItemId", "createdAt", "updatedAt")} \
        | {"statusLabel": EDIT_STATUS_LABEL.get(j.get("status", ""), j.get("status", ""))}


# ---------------------------------------------------------------------------
# 스쿼드 파이프라인
# ---------------------------------------------------------------------------
JOBS: dict[str, asyncio.Task] = {}

WORK_ORDER = ["geomsaek", "gihwek", "dijan", "pyeonjip"]   # 총괄이가 고른 비서는 이 순서로 일한다

AGENT_TASK_HINT = {
    "geomsaek": "조사 결과를 핵심 위주로 정리하고 출처(사이트 이름 또는 주소)를 적어라. 루머는 루머라고 표시해라.",
    "gihwek": "바로 촬영·편집에 들어갈 수 있는 기획안을 써라. 제목 후보 3개, 초반 5초 후킹 멘트, 구성 순서, 썸네일 문구 아이디어, 참고할 트렌드 편집 방식을 포함해라.",
    "dijan": "썸네일 시안을 2개 제안해라. 각 시안마다 큰 문구, 배치(왼쪽/오른쪽), 색 조합, 인물/카드 이미지 위치, 폰트 느낌을 구체적으로 적고, 마지막 줄에 'IMAGE_PROMPT:' 뒤에 1번 시안을 그리기 위한 영어 이미지 생성 프롬프트를 한 줄로 써라.",
    "pyeonjip": (
        "편집 지시서를 써라. 아래 소스 목록에서 실제 파일 이름을 골라 구성, 자막 문구, 효과, BGM 느낌, 총 길이를 적어라. "
        "디잔이에게 썸네일용으로 잡아 둘 장면도 알려 줘라. 쇼츠(세로)인지 일반 영상(가로)인지 정해라.\n"
        "너는 영상을 직접 볼 수 없다. 그래서 묘캣님이 시간(예: 12:30~12:45)을 정해 준 경우에만 clips 에 구간을 적고, "
        "시간을 모르면 clips 는 비우고 analyze 에 살펴볼 파일(최대 3개, 지시와 가장 관련 있는 최근 녹화본)을 적어라. "
        "그러면 PC가 소리 큰 순간을 찾아 화면을 캡처해 보내 주고, 너는 그 화면을 보고 컷을 고르게 된다.\n"
        "맨 마지막 줄에는 'EDIT_JSON:' 뒤에 한 줄 JSON 을 써라. 형식 (둘 중 하나):\n"
        'EDIT_JSON: {"title": "영상 제목", "format": "shorts", "bgm": "auto", "goal": "찾을 장면 설명", '
        '"analyze": ["소스 목록에 적힌 이름 그대로"]}\n'
        'EDIT_JSON: {"title": "영상 제목", "format": "shorts 또는 landscape", "bgm": "auto 또는 none 또는 음악 파일 이름", '
        '"clips": [{"file": "소스 목록에 적힌 이름 그대로", "start": "00:01:05", "end": "00:01:20", '
        '"caption": "자막 문구", "zoom": false}]}'
    ),
}


def context_block(outputs: dict[str, str], limit: int = 3500) -> str:
    return "\n\n".join(f"[{agent_name(aid)} 결과]\n{text[:limit]}" for aid, text in outputs.items())


def selectable_agents() -> list[str]:
    customs = [a for a in agent_order() if AGENTS[a].get("custom")]
    return WORK_ORDER + customs


async def run_agent(job_id: str, agent_id: str, task: str, command: str,
                    outputs: dict[str, str], redo_note: str = "") -> dict[str, Any]:
    """비서 한 명이 일하고 결과를 피드에 올린다. (컨펌 판단은 호출한 쪽에서)"""
    set_status(agent_id, "working", task)
    user = f"총괄이가 맡긴 일: {task}\n\n(원래 묘캣님 지시: {command})\n\n"
    if outputs:
        user += context_block(outputs) + "\n\n"
    if agent_id == "pyeonjip":
        user += f"[사용 가능한 소스 파일]\n{source_listing()}\n\n"
    if redo_note:
        user += f"[검수이가 다시 하라고 한 이유 — 반드시 고쳐라]\n{redo_note}\n\n"
    user += AGENT_TASK_HINT.get(agent_id, "구체적인 실행 결과를 보고해라.")

    text = await ask(agent_id, AGENTS[agent_id]["systemPrompt"], user,
                     web_search=(agent_id == "geomsaek" or kind_of(agent_id) == "research"))
    kind = kind_of(agent_id)
    title = f"{KIND_LABEL.get(kind, '보고')}{' (수정본)' if redo_note else ''}: {task[:40]}"
    media = [await save_doc(job_id, agent_id, title, text)]
    shown = split_edit_json(text)[0] if agent_id == "pyeonjip" else text

    if agent_id == "dijan":
        m = re.search(r"IMAGE_PROMPT:\s*(.+)", text)
        if m and GEMINI_IMAGE_MODEL and GEMINI_API_KEY:
            data, fail = await gemini_image(m.group(1).strip() + ", YouTube thumbnail, 16:9, bold, high contrast")
            if data:
                rel = f"outputs/{stamp()}_썸네일시안_{job_id[-6:]}.png"
                await STORE.put_file(rel, data, "image/png")
                media.insert(0, {"type": "image", "url": media_url(rel), "name": Path(rel).name})
            else:
                shown += f"\n\n[썸네일 이미지 생성 실패] {fail}"

    item = new_item(job_id, agent_id, "chonggwal", kind, title, shown, media)
    set_status(agent_id, "idle")
    return {"agent": agent_id, "text": text, "item": item}


async def review(job_id: str, command: str, outputs: dict[str, str]) -> dict[str, Any]:
    """검수이: 통과/재작업/애매 판단 + 묘캣님 승인 예측. 판단은 학습 로그(review_logs)에도 남긴다."""
    set_status("geomsu", "working", "결과물 검수")
    history = "\n".join(
        f"- {str(d.get('time') or '')[:10]} {d.get('itemTitle', '')}: {'승인' if d.get('decision') == 'approved' else '반려'}"
        + (f" (사유: {d['feedback']})" if d.get("feedback") else "")
        for d in recent_decisions(15)
    ) or "(아직 기록 없음)"
    redo_choices = "/".join(a for a in outputs) or "없음"
    raw = await ask(
        "geomsu", AGENTS["geomsu"]["systemPrompt"],
        f"묘캣님 지시: {command}\n\n{context_block(outputs)}\n\n"
        f"[묘캣님의 최근 승인/반려 기록]\n{history}\n\n"
        "위 결과물을 검수해라. 아래 JSON 한 개만 출력하고 다른 말은 쓰지 마라.\n"
        '{"verdict": "pass 또는 redo 또는 ask", '
        f'"redo_agent": "다시 해야 할 비서 id ({redo_choices} 중 하나, 없으면 빈 문자열)", '
        '"reason": "판단 이유(구체적으로)", '
        '"owner_would_approve": "yes 또는 no 또는 unsure", '
        '"comment": "묘캣님께 한 줄 코멘트"}',
    )
    result = parse_json_object(raw)
    verdict = str(result.get("verdict") or "ask").lower()
    if verdict not in ("pass", "redo", "ask"):
        verdict = "ask"
    result["verdict"] = verdict
    redo_agent = str(result.get("redo_agent") or "")
    to = redo_agent if verdict == "redo" and redo_agent in AGENTS else "chonggwal"
    label = {"pass": "통과", "redo": "다시 만들어 주세요", "ask": "애매함 — 총괄이 판단 요청"}[verdict]
    new_item(job_id, "geomsu", to, "review", f"검수 결과: {label}",
             f"{result.get('reason', '')}\n\n묘캣님 승인 예측: {result.get('owner_would_approve', 'unsure')}\n"
             f"{result.get('comment', '')}".strip())
    STORE.write("review_log", {"time": now_iso(), "jobId": job_id, "command": command[:300], "verdict": verdict,
                               "reason": str(result.get("reason") or "")[:2000], "redoAgent": redo_agent,
                               "ownerWouldApprove": str(result.get("owner_would_approve") or "")})
    set_status("geomsu", "idle")
    return result


async def run_squad(job_id: str, command: str) -> None:
    set_status("chonggwal", "working", "업무 분배")
    choices = selectable_agents()
    selectable = ", ".join(f"{a}({agent_name(a)}: {AGENTS[a].get('role', '')})" for a in choices)
    raw = await ask(
        "chonggwal", AGENTS["chonggwal"]["systemPrompt"],
        f"묘캣님 지시:\n{command}\n\n"
        f"일을 맡길 수 있는 비서: {selectable}. 꼭 필요한 비서만 골라라 (검수이·올림이는 자동으로 붙는다).\n"
        "아래 JSON 한 개만 출력하고 다른 말은 쓰지 마라.\n"
        '{"agents": ["geomsaek", "gihwek"], '
        '"tasks": {"geomsaek": "구체적인 업무", "gihwek": "구체적인 업무"}, '
        '"memo": "묘캣님께 드리는 한 줄 메모"}',
    )
    plan = parse_json_object(raw)
    chosen = [a for a in choices if a in (plan.get("agents") or [])] or ["geomsaek", "gihwek"]
    tasks = plan.get("tasks") if isinstance(plan.get("tasks"), dict) else {}
    tasks = {a: str(tasks.get(a) or command) for a in chosen}
    memo = str(plan.get("memo") or "업무를 분배했습니다.")
    for a in chosen:
        new_item(job_id, "chonggwal", a, "dispatch", f"{agent_name(a)}에게 업무 지시", tasks[a])
        set_status(a, "waiting", tasks[a])
    new_item(job_id, "chonggwal", "owner", "status", "업무 분배 완료",
             memo + "\n\n" + "\n".join(f"- {agent_name(a)}: {tasks[a]}" for a in chosen))
    set_status("chonggwal", "working", "비서들 진행 상황 확인")

    outputs: dict[str, str] = {}
    items: dict[str, dict[str, Any]] = {}
    for a in chosen:
        r = await run_agent(job_id, a, tasks[a], command, outputs)
        outputs[a], items[a] = r["text"], r["item"]

    # 검수이 → 필요하면 한 번 재작업
    verdict = await review(job_id, command, outputs)
    redo = str(verdict.get("redo_agent") or "")
    if verdict["verdict"] == "redo" and redo in outputs:
        others = {k: v for k, v in outputs.items() if k != redo}
        r = await run_agent(job_id, redo, tasks[redo], command, others, redo_note=str(verdict.get("reason", "")))
        outputs[redo], items[redo] = r["text"], r["item"]
        verdict = await review(job_id, command, outputs)

    # 총괄이 최종 보고 + 컨펌 판단
    top_kind = max((kind_of(a) for a in outputs), key=lambda k: KIND_RANK.index(k) if k in KIND_RANK else 0)
    final = await ask(
        "chonggwal", AGENTS["chonggwal"]["systemPrompt"],
        f"묘캣님 지시: {command}\n\n{context_block(outputs, 2500)}\n\n"
        f"[검수이 판단] {verdict.get('verdict')} / {verdict.get('reason', '')}\n\n"
        "묘캣님께 올릴 최종 보고를 써라. 맨 위에 세 줄 요약, 그 다음 핵심 결과물, "
        "마지막에 '승인하시면 다음 단계'로 올림이가 할 일을 짧게 적어라.",
    )
    media = [m for a in outputs for m in items[a]["media"]]
    auto_ok = POLICY["autoApprove"].get(top_kind, False) and verdict["verdict"] == "pass" \
        and str(verdict.get("owner_would_approve", "")).lower() != "no"
    if auto_ok:
        confirm = {"level": "chonggwal", "state": "auto_approved",
                   "reason": f"위임 규칙: {KIND_LABEL.get(top_kind, top_kind)} + 검수이 통과"}
    else:
        why = "검수이가 애매하다고 판단" if verdict["verdict"] != "pass" else f"{KIND_LABEL.get(top_kind, top_kind)}은 묘캣님 확인 필요"
        confirm = {"level": "owner", "state": "pending", "reason": why}
    new_item(job_id, "chonggwal", "owner", "report", f"최종 보고: {command[:40]}", final, media, confirm,
             extra={"command": command, "kinds": [kind_of(a) for a in outputs], "outputs": outputs})
    set_status("chonggwal", "idle")
    if "pyeonjip" in outputs:
        create_edit_job(job_id, command, outputs["pyeonjip"])
    if auto_ok and top_kind in ("plan", "design", "edit"):
        await run_publish_prep(job_id, command, outputs)


async def run_publish_prep(job_id: str, command: str, outputs: dict[str, str]) -> None:
    """승인된 콘텐츠에 대해 올림이가 채널별 게시글을 준비 → 업로드는 위임 규칙에 따라 컨펌."""
    set_status("ollim", "working", "채널별 게시글 준비")
    new_item(job_id, "chonggwal", "ollim", "dispatch", "올림이에게 업로드 준비 지시", "승인된 결과물로 채널별 게시글을 준비해 주세요.")
    text = await ask(
        "ollim", AGENTS["ollim"]["systemPrompt"],
        f"묘캣님 지시: {command}\n\n{context_block(outputs, 2500)}\n\n"
        "유튜브(제목·설명·태그·고정 댓글), 유튜브 쇼츠, 틱톡, 인스타 릴스, 티스토리(제목·본문 요약·태그) 각각에 맞는 "
        "게시글과 해시태그, 추천 업로드 시간(한국 시간)을 채널별로 나눠 써라. 채널마다 왜 그렇게 써야 반응이 좋은지 한 줄씩 덧붙여라.",
    )
    media = [await save_doc(job_id, "ollim", "채널별 업로드 준비", text)]
    if POLICY["autoApprove"].get("upload"):
        confirm = {"level": "chonggwal", "state": "auto_approved", "reason": "위임 규칙: 업로드"}
    else:
        confirm = {"level": "owner", "state": "pending", "reason": "업로드는 묘캣님 최종 확인 필요"}
    new_item(job_id, "ollim", "owner", "upload", "업로드 준비 완료 — 최종 확인", text, media, confirm,
             extra={"command": command, "kinds": ["upload"], "outputs": outputs})
    set_status("ollim", "idle")


# ---------------------------------------------------------------------------
# 검색이 정기 정보 수집 → 디잔이 멤버십 이미지 → 검수이 → 총괄이 → 묘캣님 컨펌 → 올림이 게시 준비
# ---------------------------------------------------------------------------
INTEL_STATE: dict[str, Any] = {"running": False}
INTEL_MAX_TOOL_USES = int(env("INTEL_MAX_TOOL_USES", "25") or 25)   # 검색·페이지 열기 각각의 최대 횟수


def intel_sources(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """intel.toml 의 정보원 + 검색이가 찾아서 기억해 둔 정보원."""
    extra = [s for s in (KV.get("intel_extra_sources") or []) if isinstance(s, dict) and s.get("url")]
    urls = {s["url"] for s in cfg["sources"]}
    return cfg["sources"] + [s for s in extra if s["url"] not in urls]


async def intel_research(cfg: dict[str, Any], seen: list[str]) -> dict[str, Any]:
    """검색이(정밀 모드): 정보원 확인 + 세계 신뢰 정보원 검색 + 교차 검증 → JSON."""
    last = (KV.get("intel_last") or {}).get("time", "")
    src_lines = "\n".join(f"- {s.get('name')}: {s['url']}\n  ({s.get('note') or s.get('why') or ''})" for s in intel_sources(cfg))
    system = AGENTS["geomsaek"]["systemPrompt"] + common_rules() + (
        "\n\n[정기 심층 정보 수집 임무]\n"
        "너는 이풋볼(eFootball)의 게임 메커니즘·숨은 수치·패치 변화·메타를 깊게 파고들어 검증하는 사람들의 새 글을 "
        "빠르게 찾아 모으는 정보 담당이다. 정확성이 최우선이다. 확인되지 않은 것은 확인되지 않았다고 표시한다.")
    user = (
        f"[반드시 확인할 정보원]\n{src_lines}\n\n"
        f"[지난 수집 시각] {last or '처음 수집'} — 그 이후(처음이면 최근 14일) 새로 올라온 것 위주로.\n"
        "1) 위 정보원을 web_fetch 로 직접 열어 새 글이 있는지 확인해라. 열리지 않는 곳(로그인 필요 등)은 web_search 로 공개 글을 찾아라.\n"
        "2) 그 밖에 세계적으로 신빙성 있는 이풋볼 분석가·커뮤니티(레딧 r/eFootball, 해외 분석 사이트, 중국·일본·태국·스페인어권 "
        "분석가, 공식 공지 등)의 새 심층 정보도 찾아라.\n"
        "3) 주장마다 근거를 확인해라 (실험 데이터, 공식 공지, 여러 출처 일치). 신뢰도를 verified(공식/실험으로 확인), "
        "likely(신뢰할 분석가 + 근거 있음), unverified(근거 부족), rumor(출처 불명) 중 하나로.\n"
        "4) 단순 뉴스·가챠 소식보다 '게임을 더 잘하게 해 주는 깊은 정보'를 우선. 이미 알려 준 주소는 빼라:\n"
        + ("\n".join(f"   - {u}" for u in seen[-80:]) or "   (없음)") + "\n\n"
        "마지막에 아래 JSON 하나만 출력해라 (설명 문장 없이).\n"
        '{"items": [{"title": "한국어 제목", "summary": "한국어 3~4문장 요약 (수치·조건 포함)", "url": "원문 주소", '
        '"author": "작성자", "source_name": "정보원 이름", "published": "YYYY-MM-DD", "category": "메커니즘/패치/메타/선수/전술/버그 중", '
        '"confidence": "verified|likely|unverified|rumor", "evidence": "어떻게 검증했는지 한 줄"}], '
        '"new_sources": [{"name": "새로 찾은 신뢰 정보원", "url": "주소", "why": "왜 믿을 만한지"}], '
        '"new_terms": [{"en": "글에서 본 새 용어(영어 공식 명칭)", "ko": "게임 안 한국어 명칭(확인된 경우만)", '
        '"category": "", "status": "confirmed|likely", "evidence": ""}], '
        '"new_facts": [{"fact": "비서들이 앞으로 알아야 할 새 사실 한 줄(메타 변화·패치 수치·메커니즘·새 정보원 등, 한국어 공식 명칭으로)", '
        '"confidence": "verified|likely|rumor", "source": "출처", "date": "YYYY-MM-DD"}], '
        '"notes": "확인 못 한 정보원과 이유"}\n'
        "요약(summary)과 제목에서도 용어집의 한국어 공식 명칭을 써라 (예: Destroyer → 강한 압박, Acceleration → 순발력)."
    )
    if AI_PROVIDER == "gemini":
        raw = await call_gemini(system, user, True, MODELS["gemini"]["heavy"])
    else:
        # 정보원 6곳 이상 + 세계 검색 + 원문 확인까지 하려면 10회로는 모자라 중간에 멈췄다 (2026-11-28)
        raw = await call_claude(system, user, True, MODELS["claude"]["heavy"], MODELS["effort"]["heavy"],
                                web_fetch=True, max_searches=INTEL_MAX_TOOL_USES)
    data = parse_json_object(raw[raw.rfind('{"items"'):] if '{"items"' in raw else raw)
    data.setdefault("items", [])
    return data


async def design_membership(job_id: str, items: list[dict[str, Any]], feedback: str = "") -> dict[str, Any]:
    """디잔이: 정보들을 한눈에 보는 멤버십 이미지 내용(JSON)으로 정리 → 서버가 PNG 로 그림."""
    set_status("dijan", "working", "멤버십 정보 이미지 만들기")
    raw = await ask(
        "dijan", AGENTS["dijan"]["systemPrompt"],
        "검색이가 모은 이풋볼 심층 정보다. 유튜브 '이풋볼 묘캣' 멤버십 회원용 정보 이미지에 들어갈 내용을 정리해라.\n"
        + json.dumps(items, ensure_ascii=False)[:12000] + "\n\n"
        + (f"[반려·검수 사유 — 반드시 고쳐라]\n{feedback}\n\n" if feedback else "")
        + "규칙: 과장 금지, 수치·조건은 원문 그대로, 신뢰도(confidence)는 검색이 값을 그대로. 카드 하나 = 정보 하나. "
        "headline 은 28자 이내 한 문장, points 는 2~3개(각 40자 이내, '그래서 게임에서 어떻게 하면 되는지' 포함), "
        "source 는 '작성자 · 사이트 (날짜)'. title 은 오늘 브리핑 전체를 한 줄로 끌리게(24자 이내), subtitle 은 한 줄.\n"
        '아래 JSON 하나만 출력: {"title": "", "subtitle": "", "cards": [{"tag": "메커니즘", "headline": "", '
        '"points": ["", ""], "source": "", "confidence": "verified"}], "caption": "게시물 본문에 붙일 2~3줄 소개"}',
    )
    content = parse_json_object(raw)
    if not content.get("cards"):   # 디잔이가 형식을 못 지키면 검색이 내용으로 기본 카드
        content = {"title": "이번 이풋볼 심층 정보", "subtitle": f"{len(items)}건 정리",
                   "cards": [{"tag": i.get("category") or "정보", "headline": i.get("title", "")[:40],
                              "points": [i.get("summary", "")[:80]], "confidence": i.get("confidence"),
                              "source": f"{i.get('author') or ''} · {i.get('source_name') or ''} ({i.get('published') or ''})"}
                             for i in items]}
    cfg = load_intel_config()
    date_text = datetime.now(KST).strftime("%Y.%m.%d (") + "월화수목금토일"[datetime.now(KST).weekday()] + ")"
    pngs = render_membership_cards(content, date_text, cfg["membership_tier"])
    media = []
    for n, data in enumerate(pngs, 1):
        rel = f"outputs/{stamp()}_멤버십정보_{job_id[-6:]}_{n}.png"
        await STORE.put_file(rel, data, "image/png")
        media.append({"type": "image", "url": media_url(rel), "name": Path(rel).name})
    set_status("dijan", "idle")
    return {"content": content, "media": media}


async def run_intel(job_id: str, manual: bool = False) -> None:
    if INTEL_STATE["running"]:
        if manual:
            new_item(job_id, "geomsaek", "owner", "status", "정보 수집이 이미 진행 중입니다")
        return
    INTEL_STATE["running"] = True
    try:
        cfg = load_intel_config()
        set_status("geomsaek", "working", "이풋볼 심층 정보 정기 수집")
        new_item(job_id, "chonggwal", "geomsaek", "dispatch", "검색이에게 정기 정보 수집 지시",
                 f"정보원 {len(intel_sources(cfg))}곳 + 세계 신뢰 정보원에서 새 심층 정보를 찾아 검증해 주세요.")
        seen = [str(u) for u in (KV.get("intel_seen") or [])]
        data = await intel_research(cfg, seen)
        fresh, urls = [], set(seen)
        for it in data.get("items") or []:
            u = str(it.get("url") or "").strip()
            if isinstance(it, dict) and it.get("title") and u and u not in urls:
                fresh.append(it)
                urls.add(u)
        fresh = fresh[:cfg["max_items"]]
        # 기억: 새로 찾은 신뢰 정보원, 마지막 수집 시각. ('이미 전달함'은 최종 보고까지 만든 뒤에만 기록 →
        #  중간에 서버가 재시작돼 끊겨도 다음 수집에서 다시 처리된다)
        extra = KV.get("intel_extra_sources") or []
        known = {s.get("url") for s in extra} | {s["url"] for s in cfg["sources"]}
        for s in data.get("new_sources") or []:
            if isinstance(s, dict) and s.get("url") and s["url"] not in known:
                extra.append({"name": str(s.get("name") or "")[:80], "url": str(s["url"])[:300],
                              "why": str(s.get("why") or "")[:200], "added": now_iso()})
                known.add(s["url"])
        KV["intel_extra_sources"] = extra[-30:]
        merge_learned_terms([t for t in data.get("new_terms") or [] if isinstance(t, dict)], "정기 수집")
        new_facts = [{"fact": str(f.get("fact"))[:300], "confidence": str(f.get("confidence") or "likely")[:12],
                      "source": str(f.get("source") or "")[:120], "date": str(f.get("date") or now_iso()[:10])[:10]}
                     for f in data.get("new_facts") or [] if isinstance(f, dict) and f.get("fact")]
        if new_facts:   # 모든 비서의 전문 지식에 바로 추가 (최근 120개 유지)
            KV["knowledge_learned"] = ([f for f in KV.get("knowledge_learned") or [] if isinstance(f, dict)]
                                       + new_facts)[-120:]
            STORE.write("kv", {"knowledge_learned": KV["knowledge_learned"]})
        KV["intel_last"] = {"time": now_iso(), "found": len(fresh), "notes": str(data.get("notes") or "")[:500]}
        STORE.write("kv", {k: KV[k] for k in ("intel_extra_sources", "intel_last")})
        set_status("geomsaek", "idle")
        if not fresh:
            new_item(job_id, "geomsaek", "owner", "research", "정기 수집: 새 심층 정보 없음",
                     "확인한 정보원에 새 글이 없거나 이미 전달한 내용뿐입니다.\n" + str(data.get("notes") or ""))
            return
        lines = [f"{n}. [{i.get('confidence', '?')}] {i.get('title')}\n   {i.get('summary', '')}\n   출처: "
                 f"{i.get('author') or ''} · {i.get('source_name') or ''} {i.get('published') or ''}\n   {i.get('url')}\n"
                 f"   검증: {i.get('evidence') or '-'}" for n, i in enumerate(fresh, 1)]
        body = "\n\n".join(lines) + (f"\n\n[확인 못 한 곳] {data['notes']}" if data.get("notes") else "")
        doc = await save_doc(job_id, "geomsaek", "이풋볼 심층 정보 수집", body)
        new_item(job_id, "geomsaek", "dijan", "research", f"새 심층 정보 {len(fresh)}건 → 디잔이·총괄이", body, [doc])

        design = await design_membership(job_id, fresh)
        new_item(job_id, "dijan", "geomsu", "design", "멤버십 정보 이미지 시안", str(design["content"].get("caption") or ""),
                 design["media"])
        outputs = {"geomsaek": body, "dijan": json.dumps(design["content"], ensure_ascii=False)}
        verdict = await review(job_id, "멤버십용 이풋볼 심층 정보 이미지 (원문과 다른 내용·과장·신뢰도 표시 오류가 없는지)", outputs)
        if verdict["verdict"] == "redo" and str(verdict.get("redo_agent") or "") in ("dijan", "geomsaek"):
            design = await design_membership(job_id, fresh, str(verdict.get("reason") or ""))
            new_item(job_id, "dijan", "geomsu", "design", "멤버십 정보 이미지 (수정본)",
                     str(design["content"].get("caption") or ""), design["media"])
            outputs["dijan"] = json.dumps(design["content"], ensure_ascii=False)
            verdict = await review(job_id, "멤버십용 이풋볼 심층 정보 이미지 (수정본)", outputs)
        tier = cfg["membership_tier"] or "등급 미정"
        new_item(job_id, "chonggwal", "owner", "report", f"멤버십 정보 브리핑 {len(fresh)}건 — 컨펌 요청",
                 f"검색이가 새 심층 정보 {len(fresh)}건을 모았고, 디잔이가 멤버십용 이미지 {len(design['media'])}장을 만들었습니다.\n"
                 f"검수이 판단: {verdict.get('verdict')} — {verdict.get('reason', '')}\n멤버십 등급: {tier}\n\n"
                 "승인하시면 올림이가 멤버십 게시물(글 + 이미지)을 준비합니다. 고칠 점은 반려 사유로 적어 주세요.",
                 design["media"] + [doc], {"level": "owner", "state": "pending", "reason": "멤버십 게시물은 묘캣님 확인 필요"},
                 extra={"membership": {"items": fresh, "content": design["content"], "media": design["media"]},
                        "kinds": ["design"], "command": "멤버십 정보 브리핑"})
        KV["intel_seen"] = ([str(u) for u in (KV.get("intel_seen") or [])] + [str(i["url"]) for i in fresh])[-500:]
        STORE.write("kv", {"intel_seen": KV["intel_seen"]})
    finally:
        INTEL_STATE["running"] = False
        for a in ("geomsaek", "dijan"):
            set_status(a, "idle")


async def run_membership_post(job_id: str, ms: dict[str, Any], feedback: str = "") -> None:
    """올림이: 유튜브 멤버십 게시물(커뮤니티 - 멤버십 전용) 글을 준비."""
    set_status("ollim", "working", "멤버십 게시물 준비")
    cfg = load_intel_config()
    tier = cfg["membership_tier"] or "등급 미정 (올릴 때 선택)"
    text = await ask(
        "ollim", AGENTS["ollim"]["systemPrompt"],
        "유튜브 '이풋볼 묘캣' 채널의 멤버십 전용 커뮤니티 게시물 글을 써라. 이미지는 디잔이가 만든 정보 카드다.\n"
        f"[카드 내용]\n{json.dumps(ms.get('content') or {}, ensure_ascii=False)[:6000]}\n\n"
        + (f"[묘캣님 반려 사유 — 반드시 반영]\n{feedback}\n\n" if feedback else "")
        + "구성: 첫 줄 후킹 한 줄, 정보별 한 줄 요약(신뢰도 표시), 출처 표기, 마지막에 멤버십 감사 인사 한 줄. "
        "10줄 이내, 해시태그 없음, 과장 없이.",
    )
    set_status("ollim", "idle")
    new_item(job_id, "ollim", "owner", "upload", "멤버십 게시물 준비 완료 — 최종 확인",
             f"[멤버십 등급] {tier}\n\n{text}", ms.get("media") or [],
             {"level": "owner", "state": "pending", "reason": "멤버십 게시는 묘캣님 최종 확인 필요"},
             extra={"membershipPost": True, "membership": ms, "kinds": ["upload"], "command": "멤버십 정보 브리핑",
                    "postText": text})


async def run_glossary_learn(job_id: str) -> None:
    """검색이 용어 학습: '확인 필요/유력' 용어와 새 시즌 용어의 게임 안 한국어 공식 명칭을 웹에서 확인해 기억한다."""
    if INTEL_STATE.get("glossary_running"):
        return
    INTEL_STATE["glossary_running"] = True
    try:
        set_status("geomsaek", "working", "이풋볼 용어 학습 (한국어 공식 명칭 확인)")
        system = AGENTS["geomsaek"]["systemPrompt"] + common_rules() + (
            "\n\n[용어 학습 임무] 이풋볼(eFootball)의 게임 안 한국어 공식 명칭을 영어(그리고 가능하면 일본어·중국어) 명칭과 "
            "정확히 맞춘다. 기계 번역(efhub.com/ko 자동 번역 등)은 근거로 쓰지 않는다.")
        user = (
            "위 용어집에서 '확인 필요' 또는 '유력'으로 표시된 용어와, 2026~2027 시즌에 새로 생긴 특수 기술·플레이 스타일·"
            "팀 플레이 스타일·카드 종류 중 표에 없는 것의 **게임 안 한국어 명칭**을 찾아라.\n"
            "근거로 인정: 코나미 한국어 공식 공지(konami.com/efootball/ko), 게임 화면 캡처가 있는 한국어 글(루리웹·네이버 카페 공개 글·"
            "인벤·나무위키의 게임 화면 인용), 공식 한국어 SNS. 근거가 2곳 이상이거나 공식이면 confirmed, 1곳이면 likely.\n"
            "마지막에 아래 JSON 하나만 출력 (설명 문장 없이):\n"
            '{"terms": [{"en": "영어 공식 명칭", "ko": "게임 안 한국어 명칭", "category": "능력치/특수 기술/플레이 스타일/팀 플레이 스타일/카드/모드", '
            '"status": "confirmed|likely", "evidence": "근거(사이트·날짜·어떻게 확인)"}], "notes": "끝내 못 찾은 용어"}'
        )
        if AI_PROVIDER == "gemini":
            raw = await call_gemini(system, user, True, MODELS["gemini"]["heavy"])
        else:
            raw = await call_claude(system, user, True, MODELS["claude"]["heavy"], MODELS["effort"]["heavy"],
                                    web_fetch=True, max_searches=INTEL_MAX_TOOL_USES)
        data = parse_json_object(raw[raw.rfind('{"terms"'):] if '{"terms"' in raw else raw)
        terms = [t for t in data.get("terms") or [] if isinstance(t, dict)]
        changed = merge_learned_terms(terms, "용어 학습")
        KV["glossary_last"] = {"time": now_iso(), "found": len(terms), "changed": changed}
        STORE.write("kv", {"glossary_last": KV["glossary_last"]})
        lines = "\n".join(f"- {t.get('en')} = {t.get('ko')} [{t.get('status')}] ({t.get('category', '')}) — {t.get('evidence', '')}"
                          for t in terms) or "(새로 확인한 용어 없음)"
        body = f"한국어 공식 명칭 {len(terms)}개를 확인했고, 그중 {changed}개를 모든 비서의 용어집에 새로 넣었습니다.\n\n{lines}"
        if data.get("notes"):
            body += f"\n\n[못 찾은 용어] {data['notes']}"
        doc = await save_doc(job_id, "geomsaek", "이풋볼 용어 학습", body)
        new_item(job_id, "geomsaek", "owner", "research", f"용어 학습: 한국어 공식 명칭 {changed}개 갱신", body, [doc])
    finally:
        INTEL_STATE["glossary_running"] = False
        set_status("geomsaek", "idle")


GLOSSARY_LEARN_DAYS = int(env("GLOSSARY_LEARN_DAYS", "7") or 7)   # 용어 학습 주기(일)


async def intel_scheduler() -> None:
    """1분마다 intel.toml 의 수집 시각이 됐는지 확인 (서버가 잠들어 있었으면 깨어난 뒤 따라잡음)."""
    await asyncio.sleep(20)
    while True:
        try:
            cfg = load_intel_config()
            done = set(KV.get("intel_slots_done") or [])
            slot = due_slot(cfg["times"], datetime.now(KST).replace(tzinfo=None), done) if cfg["enabled"] else None
            if slot and not INTEL_STATE["running"] and (ANTHROPIC_API_KEY or GEMINI_API_KEY):
                KV["intel_slots_done"] = sorted(done | {slot})[-60:]
                STORE.write("kv", {"intel_slots_done": KV["intel_slots_done"]})
                job_id = new_job_id()
                print(f"[정기 수집] {slot} 시작 ({job_id})")
                start_job(lambda: run_intel(job_id), job_id)
            # 용어 학습: 처음 한 번 + 이후 7일마다 (정기 수집과 겹치지 않게)
            last = (KV.get("glossary_last") or {}).get("time")
            due = not last or (datetime.now(KST) - datetime.fromisoformat(last)).days >= GLOSSARY_LEARN_DAYS
            if due and not INTEL_STATE["running"] and not INTEL_STATE.get("glossary_running") \
                    and ANTHROPIC_API_KEY and cfg["enabled"]:
                KV["glossary_last"] = {"time": now_iso(), "found": 0, "changed": 0, "started": True}
                STORE.write("kv", {"glossary_last": KV["glossary_last"]})
                gid = new_job_id()
                print(f"[용어 학습] 시작 ({gid})")
                start_job(lambda: run_glossary_learn(gid), gid)
        except Exception as e:
            print(f"[정기 수집] 확인 실패: {e}")
        await asyncio.sleep(60)


async def run_single(job_id: str, agent_id: str, command: str) -> None:
    if agent_id == "pyeonjip" and EDIT_ENGINE == "premiere":
        # 편집은 PC의 Claude Code 가 Premiere 로 직접 한다 → 서버에서는 AI 를 부르지 않고 바로 맡긴다
        create_premiere_job(job_id, command, command)
        return
    r = await run_agent(job_id, agent_id, command, command, {})
    if agent_id == "pyeonjip":
        # 컨펌은 PC 워커가 미리보기 영상을 올린 뒤에 받는다.
        # 편집 작업을 못 만들었으면(소스 없음 등) 승인할 영상이 없으므로 컨펌을 띄우지 않는다.
        create_edit_job(job_id, command, r["text"])
        return
    kind = kind_of(agent_id)
    item = r["item"]
    if kind in POLICY["autoApprove"] and not POLICY["autoApprove"][kind]:
        item["confirm"] = {"level": "owner", "state": "pending", "reason": "직접 지시한 결과"}
        item["_meta"] = {"command": command, "kinds": [kind], "outputs": {agent_id: r["text"]}}
        put_item(item)
        await notify_owner(item)


async def run_upgrade(job_id: str) -> None:
    """총괄이 능력 업그레이드: 최근 승인/반려 기록을 보고 비서 프롬프트 개선안을 낸다 → 묘캣님 승인 시 적용."""
    set_status("chonggwal", "working", "비서 능력 업그레이드 검토")
    history = "\n".join(
        f"- {d.get('itemTitle', '')}: {d.get('decision')} {d.get('feedback', '')}" for d in recent_decisions(40)
    ) or "(기록 없음)"
    prompts = "\n".join(f"[{a}] {agent_name(a)}: {AGENTS[a]['systemPrompt']}" for a in agent_order())
    raw = await ask(
        "chonggwal", AGENTS["chonggwal"]["systemPrompt"],
        f"[현재 비서 프롬프트]\n{prompts}\n\n[묘캣님 승인/반려 기록]\n{history}\n\n"
        "기록을 근거로 능력을 올려야 할 비서의 프롬프트를 고쳐라. 바꿀 비서만 넣고, 근거가 없으면 비워라. "
        "아래 JSON 한 개만 출력.\n"
        '{"changes": {"agent_id": "새 프롬프트 전체"}, "summary": "무엇을 왜 바꿨는지 비서별로 한 줄씩"}',
    )
    data = parse_json_object(raw)
    changes = {k: str(v) for k, v in (data.get("changes") or {}).items() if k in AGENTS and str(v).strip()}
    set_status("chonggwal", "idle")
    if not changes:
        new_item(job_id, "chonggwal", "owner", "status", "능력 업그레이드: 바꿀 점 없음",
                 str(data.get("summary") or "아직 근거가 되는 승인/반려 기록이 부족합니다."))
        return
    body = str(data.get("summary") or "") + "\n\n" + "\n\n".join(
        f"[{agent_name(a)}] 새 프롬프트\n{p}" for a, p in changes.items())
    new_item(job_id, "chonggwal", "owner", "report", "비서 능력 업그레이드 제안", body, [],
             {"level": "owner", "state": "pending", "reason": "비서 프롬프트 변경은 묘캣님 승인 필요"},
             extra={"upgrade": changes})


def friendly_error(e: Exception) -> str:
    if isinstance(e, anthropic.AuthenticationError):
        return "Claude API 키가 올바르지 않습니다 (.env 또는 Render Environment 확인)."
    if isinstance(e, anthropic.RateLimitError):
        return "Claude 사용량 한도에 걸렸습니다. 잠시 후 다시 시도하세요."
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude API 오류 (HTTP {e.status_code}): {e.message}"
    if isinstance(e, anthropic.APIConnectionError):
        return "Claude 서버에 연결하지 못했습니다 (인터넷 확인)."
    return str(e) or e.__class__.__name__


def start_job(coro_factory, job_id: str) -> None:
    async def runner():
        try:
            await coro_factory()
        except Exception as e:
            new_item(job_id, "chonggwal", "owner", "error", "작업 중 오류", friendly_error(e))
            for a in AGENTS.values():
                if a["status"] != "idle":
                    a["status"], a["currentTask"] = "idle", ""
        finally:
            JOBS.pop(job_id, None)

    JOBS[job_id] = asyncio.get_running_loop().create_task(runner())


def new_job_id() -> str:
    return f"j_{int(time.time())}_{secrets.token_hex(3)}"


def submit_command(command: str, target: str) -> str:
    job_id = new_job_id()
    target = target if target in AGENTS else "chonggwal"
    if target == "geomsu":   # 검수이는 검수할 결과물이 있어야 하므로 총괄이에게
        target = "chonggwal"
    STORE.write("command", {"time": now_iso(), "jobId": job_id, "target": target, "command": command})
    new_item(job_id, "owner", target, "command", f"묘캣님 지시 → {agent_name(target)}", command)
    if target == "geomsaek" and re.search(r"(정기|심층).{0,6}(수집|정보)|멤버십.{0,6}(정보|브리핑)|정보\s*수집", command):
        start_job(lambda: run_intel(job_id, manual=True), job_id)   # "검색이, 심층 정보 수집해" → 정기 수집 흐름
    elif target == "chonggwal":
        start_job(lambda: run_squad(job_id, command), job_id)
    else:
        start_job(lambda: run_single(job_id, target, command), job_id)
    return job_id


def apply_decision(item: dict[str, Any], decision: str, feedback: str) -> None:
    item["confirm"] = {"level": "owner", "state": decision, "feedback": feedback}
    put_item(item)
    add_decision({"time": now_iso(), "itemId": item["id"], "itemTitle": item["title"],
                  "kind": item["kind"], "decision": decision, "feedback": feedback})
    meta = item.get("_meta") or {}
    job_id = item["jobId"]

    if meta.get("editJob"):   # 편집 미리보기 영상에 대한 결정
        ej = EDIT_JOBS.get(meta["editJob"])
        if ej and ((ej.get("result") or {}).get("plan") or {}).get("engine") == "premiere":
            if decision == "approved":
                ej["status"] = "DONE"
                save_edit_job(ej)
                res = ej.get("result") or {}
                new_item(job_id, "pyeonjip", "owner", "status", "프리미어 편집 승인 — 완성",
                         "완성본과 프리미어 프로젝트는 PC에 있습니다.\n"
                         + "\n".join(f"- {k}: {res[k]}" for k in ("final", "project") if res.get(k)))
                outputs = {"pyeonjip": ej.get("instructions") or ej["command"]}
                start_job(lambda: run_publish_prep(job_id, ej["command"], outputs), job_id + "_pub")
            else:
                ej["status"] = "REJECTED"
                save_edit_job(ej)
                if feedback:
                    new_item(job_id, "chonggwal", "pyeonjip", "dispatch", "편집이에게 수정 지시", feedback)
                    create_premiere_job(job_id, ej["command"], ej.get("instructions") or "", revise_of=ej,
                                        feedback=feedback)
            return
        if ej:   # 승인하면 PC 워커가 1080p 완성본을 만든다
            ej["status"] = "RENDER_PENDING" if decision == "approved" else "REJECTED"
            save_edit_job(ej)
        if decision == "approved":
            fmt = ((ej or {}).get("result") or {}).get("plan", {}).get("format", "shorts")
            new_item(job_id, "pyeonjip", "owner", "status", "미리보기 승인 → 완성본 만들기 대기",
                     f"PC가 1080p {'쇼츠(세로)' if fmt == 'shorts' else '가로'} 완성본을 만듭니다 (자막·배경음악·줌). "
                     + worker_where() + "\n손보고 싶으면 PC의 worker\\outputs 폴더에 있는 Premiere XML 을 열면 됩니다.")
        elif feedback:
            new_item(job_id, "chonggwal", "pyeonjip", "dispatch", "편집이에게 다시 편집 지시", feedback)
            submit_command(f"{meta.get('command', '')}\n\n[묘캣님 반려 사유 — 반드시 반영]\n{feedback}", "pyeonjip")
        return

    if meta.get("membershipPost"):   # 올림이 멤버십 게시물 최종 확인
        if decision == "approved":
            tier = load_intel_config()["membership_tier"] or "등급을 골라"
            new_item(job_id, "ollim", "owner", "status", "멤버십 게시 승인 — 올리는 방법",
                     "유튜브는 멤버십 커뮤니티 게시물을 프로그램으로 올리는 공식 기능을 열어 두지 않아서, 마지막 올리기는 직접 해 주세요 (1분):\n"
                     "1. 유튜브 앱 또는 studio.youtube.com → 만들기(+) → 게시물\n"
                     f"2. 공개 대상: '멤버 전용' → {tier}\n"
                     "3. 이 피드의 이미지들을 저장해 첨부하고, 위 게시물 글을 그대로 붙여 넣기 → 게시\n\n"
                     + str(meta.get("postText") or ""), meta.get("membership", {}).get("media") or [])
        elif feedback and meta.get("membership"):
            new_item(job_id, "chonggwal", "ollim", "dispatch", "올림이에게 게시글 수정 지시", feedback)
            start_job(lambda: run_membership_post(job_id, meta["membership"], feedback), job_id + "_mp2")
        return
    if meta.get("membership"):   # 멤버십 정보 이미지 최종 보고에 대한 결정
        if decision == "approved":
            start_job(lambda: run_membership_post(job_id, meta["membership"]), job_id + "_mp")
        elif feedback:
            async def redo() -> None:
                ms = meta["membership"]
                d = await design_membership(job_id, ms.get("items") or [], feedback)
                new_item(job_id, "dijan", "owner", "report", "멤버십 정보 이미지 수정본 — 컨펌 요청",
                         f"반려 사유를 반영했습니다: {feedback}", d["media"],
                         {"level": "owner", "state": "pending", "reason": "멤버십 게시물은 묘캣님 확인 필요"},
                         extra={"membership": {"items": ms.get("items") or [], "content": d["content"], "media": d["media"]},
                                "kinds": ["design"], "command": "멤버십 정보 브리핑"})
            new_item(job_id, "chonggwal", "dijan", "dispatch", "디잔이에게 이미지 수정 지시", feedback)
            start_job(redo, job_id + "_ms2")
        return

    if decision == "approved":
        if meta.get("upgrade"):
            for aid, prompt in meta["upgrade"].items():
                if aid in AGENTS:
                    AGENTS[aid]["systemPrompt"] = prompt
                    AGENTS[aid]["ovr"] = min(99, int(AGENTS[aid].get("ovr", 80)) + 1)
            save_agents()
            new_item(job_id, "chonggwal", "owner", "status", "능력 업그레이드 적용 완료",
                     "\n".join(f"- {agent_name(a)} OVR {AGENTS[a]['ovr']}" for a in meta["upgrade"] if a in AGENTS))
        elif "upload" in meta.get("kinds", []):
            new_item(job_id, "ollim", "owner", "status", "업로드 승인 확인",
                     "채널별 게시글이 준비되어 있습니다. 현재 버전은 실제 업로드를 자동으로 하지 않습니다.\n"
                     "결과물 보관함의 '채널별 업로드 준비' 문서를 복사해 각 채널에 올려 주세요.")
        elif meta.get("outputs") and set(meta.get("kinds", [])) & {"plan", "design", "edit"}:
            start_job(lambda: run_publish_prep(job_id, meta["command"], meta["outputs"]), job_id + "_pub")
    elif decision == "rejected" and feedback and "upload" in meta.get("kinds", []) and meta.get("outputs"):
        # 업로드 글만 반려 → 올림이만 다시 (기획부터 다시 돌리지 않음)
        new_item(job_id, "chonggwal", "ollim", "dispatch", "올림이에게 다시 준비 지시", feedback)
        start_job(lambda: run_publish_prep(
            job_id, f"{meta['command']}\n\n[묘캣님 반려 사유 — 반드시 반영]\n{feedback}", meta["outputs"]),
            job_id + "_pub2")
    elif decision == "rejected" and feedback and meta.get("command"):
        # 반려 사유를 반영해 총괄이가 다시 진행 (아직 시작 안 한 편집 작업은 취소)
        cancel_edit_jobs(job_id)
        new_item(job_id, "chonggwal", "owner", "status", "반려 사유 반영해 다시 진행합니다", feedback)
        submit_command(f"{meta['command']}\n\n[묘캣님 반려 사유 — 반드시 반영]\n{feedback}", "chonggwal")


# ---------------------------------------------------------------------------
# FastAPI 앱
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app: FastAPI):
    await STORE.start()
    scheduler = asyncio.create_task(intel_scheduler())   # 검색이 정기 정보 수집
    yield
    scheduler.cancel()
    await STORE.flush()


app = FastAPI(title="묘캣 AI 스쿼드 백엔드 v4", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

OPEN_PATHS = {"/", "/health", "/api/health", "/manifest.json", "/sw.js", "/favicon.ico"}

# ---- PIN 무차별 대입 방지: IP 당 15분에 10번, 전체 15분에 50번까지만 틀릴 수 있다 ----
FAIL_WINDOW = 15 * 60
FAILS: dict[str, list[float]] = {}
GLOBAL_FAILS: list[float] = []
GOOD_IPS: dict[str, float] = {}     # 최근 7일 안에 PIN 을 맞힌 IP (전체 잠금 중에도 통과)


def client_ip(request: Request) -> str:
    for h in ("cf-connecting-ip", "true-client-ip"):
        if request.headers.get(h):
            return request.headers[h].strip()
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip()   # 맨 오른쪽 = 프록시가 직접 본 주소 (앞쪽은 위조 가능)
    return request.client.host if request.client else "?"


def is_locked(ip: str) -> bool:
    now = time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < FAIL_WINDOW]
    GLOBAL_FAILS[:] = [t for t in GLOBAL_FAILS if now - t < FAIL_WINDOW]
    if len(FAILS[ip]) >= 10:
        return True
    return len(GLOBAL_FAILS) >= 50 and now - GOOD_IPS.get(ip, 0) > 7 * 86400


def given_secret(request: Request) -> str:
    pin = request.headers.get("x-myocat-pin", "")
    if pin:
        return pin.strip()
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.query_params.get("token") or request.query_params.get("pin") or "").strip()


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    needs = request.method != "OPTIONS" and path not in OPEN_PATHS and (
        path.startswith("/api/") or path.startswith("/media/") or path.startswith("/webhook/"))
    if needs:
        if SECRET_TOO_WEAK:
            return JSONResponse({"ok": False, "error": f"서버에 잠금 PIN(MYOCAT_PIN, {MIN_PIN_LEN}자 이상)이 설정되지 않았습니다. "
                                                      "Render → Environment 에 MYOCAT_PIN 을 추가하세요."}, status_code=503)
        if SECRET:
            ip = client_ip(request)
            if is_locked(ip):
                return JSONResponse({"ok": False, "error": "PIN 을 여러 번 틀려 15분 동안 잠겼습니다."}, status_code=429)
            if not secrets.compare_digest(given_secret(request).encode(), SECRET.encode()):
                FAILS.setdefault(ip, []).append(time.time())
                GLOBAL_FAILS.append(time.time())
                return JSONResponse({"ok": False, "error": "PIN(인증 토큰)이 맞지 않습니다."}, status_code=401)
            GOOD_IPS[ip] = time.time()
    return await call_next(request)


def public_item(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k != "_meta"}


def public_agent(a: dict[str, Any]) -> dict[str, Any]:
    out = {k: a.get(k) for k in ("id", "name", "role", "position", "ovr", "imageUrl", "status", "currentTask",
                                 "systemPrompt", "kind", "custom")}
    out["tier"] = tier_of(a["id"])
    out["model"] = model_for(a["id"])
    return out


def lan_urls(port: int) -> list[str]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return [f"http://{ip}:{port}" for ip in sorted(ips) if not ip.startswith("127.")]


PORT = int(env("PORT", "8000"))


def _web_file(name: str) -> FileResponse:
    path = (WEB_DIR / name).resolve()
    if not path.is_relative_to(WEB_DIR.resolve()) or not path.is_file():
        raise HTTPException(status_code=404, detail="없는 파일입니다.")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@app.get("/")
async def dashboard() -> FileResponse:
    return FileResponse(DASHBOARD_FILE, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})


@app.get("/manifest.json")
async def manifest() -> FileResponse:
    return _web_file("manifest.json")


@app.get("/sw.js")
async def service_worker() -> FileResponse:
    return _web_file("sw.js")


@app.get("/web/{name:path}")
async def web_static(name: str) -> FileResponse:
    return _web_file(name)


@app.get("/health")
async def render_health() -> dict[str, Any]:
    """Render 헬스체크용 (비밀 정보 없음)."""
    return {"ok": True, "status": "ok", "version": "4.6"}


@app.get("/api/health")
async def health() -> dict[str, Any]:
    key_ok = bool(GEMINI_API_KEY) if AI_PROVIDER == "gemini" else bool(ANTHROPIC_API_KEY)
    prov = "gemini" if AI_PROVIDER == "gemini" else "claude"
    return {
        "ok": True, "service": "myocat_ai_squad_backend", "version": "4.6",
        "provider": AI_PROVIDER, "model": MODELS[prov]["heavy"],
        "models": {"light": MODELS[prov]["light"], "heavy": MODELS[prov]["heavy"]},
        "apiKeyLoaded": key_ok, "webSearch": ENABLE_WEB_SEARCH,
        "authRequired": bool(SECRET) or SECRET_TOO_WEAK, "pinConfigured": not SECRET_TOO_WEAK and bool(SECRET),
        "storage": STORE.kind, "cloud": IS_CLOUD,
        "lanUrls": lan_urls(PORT) if ALLOW_LAN and not IS_CLOUD else [], "notify": "ntfy" if NTFY_TOPIC else "none",
        "imageGeneration": bool(GEMINI_IMAGE_MODEL and GEMINI_API_KEY), "runningJobs": len(JOBS),
        "workerOnline": worker_online(),
        "editPending": sum(1 for j in EDIT_JOBS.values() if j["status"] in CLAIM_NEXT),
    }


# ---- 비서 카드 / 스쿼드 ----
@app.get("/api/agents")
async def get_agents() -> dict[str, Any]:
    return {"ok": True, "agents": [public_agent(AGENTS[a]) for a in agent_order()]}


def apply_agent_fields(a: dict[str, Any], body: dict[str, Any]) -> None:
    for key in ("name", "role", "position", "systemPrompt"):
        if isinstance(body.get(key), str) and body[key].strip():
            a[key] = body[key].strip()[:4000]
    if body.get("ovr") is not None:
        try:
            a["ovr"] = max(1, min(99, int(body["ovr"])))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="OVR은 1~99 숫자여야 합니다.")
    if body.get("tier") in ("light", "heavy", ""):
        a["tier"] = body["tier"]
    if a.get("custom") and body.get("kind") in KIND_RANK:
        a["kind"] = body["kind"]


@app.put("/api/agents/{agent_id}")
async def update_agent(agent_id: str, request: Request) -> dict[str, Any]:
    if agent_id not in AGENTS:
        raise HTTPException(status_code=404, detail="없는 비서입니다.")
    apply_agent_fields(AGENTS[agent_id], await request.json())
    save_agents()
    return {"ok": True, "agent": public_agent(AGENTS[agent_id])}


def create_custom_agent(body: dict[str, Any]) -> dict[str, Any]:
    if sum(1 for a in AGENTS.values() if a.get("custom")) >= MAX_CUSTOM_AGENTS:
        raise HTTPException(status_code=400, detail=f"커스텀 비서는 {MAX_CUSTOM_AGENTS}명까지 영입할 수 있습니다.")
    name = str(body.get("name") or "").strip()
    prompt = str(body.get("systemPrompt") or "").strip()
    if not name or not prompt:
        raise HTTPException(status_code=400, detail="새 비서는 name(이름)과 systemPrompt(역할 설명)가 필요합니다.")
    aid = str(body.get("id") or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,23}", aid) or aid in AGENTS:
        aid = f"c_{secrets.token_hex(3)}"
    a = {"id": aid, "name": name[:20], "role": "영입 비서", "position": "SUB", "ovr": 75, "systemPrompt": prompt,
         "imageUrl": "", "kind": "plan", "tier": "", "custom": True, "sort": 100 + len(AGENTS),
         "status": "idle", "currentTask": ""}
    apply_agent_fields(a, body)
    AGENTS[aid] = a
    return a


def squad_payload() -> dict[str, Any]:
    prov = "gemini" if AI_PROVIDER == "gemini" else "claude"
    return {"ok": True, "agents": [public_agent(AGENTS[a]) for a in agent_order()], "policy": POLICY,
            "models": {"provider": prov, **MODELS[prov]}}


@app.get("/api/squad")
async def get_squad() -> dict[str, Any]:
    return squad_payload()


@app.put("/api/squad")
async def sync_squad(request: Request) -> dict[str, Any]:
    """스쿼드 동기화: {"agents": [{id?, name, role, position, ovr, systemPrompt, kind?, tier?}], "policy"?: {...}}
    - 있는 id 는 수정, 없는 id(또는 id 생략)는 커스텀 비서로 영입."""
    body = await request.json()
    for entry in body.get("agents") or []:
        if not isinstance(entry, dict):
            continue
        aid = str(entry.get("id") or "")
        if aid in AGENTS:
            apply_agent_fields(AGENTS[aid], entry)
        else:
            create_custom_agent(entry)
    save_agents()
    if isinstance(body.get("policy"), dict):
        update_policy(body["policy"])
    return squad_payload()


@app.post("/api/squad/agents")
async def recruit_agent(request: Request) -> dict[str, Any]:
    a = create_custom_agent(await request.json())
    save_agents()
    return {"ok": True, "agent": public_agent(a)}


@app.delete("/api/squad/agents/{agent_id}")
async def release_agent(agent_id: str) -> dict[str, Any]:
    a = AGENTS.get(agent_id)
    if not a:
        raise HTTPException(status_code=404, detail="없는 비서입니다.")
    if not a.get("custom"):
        raise HTTPException(status_code=400, detail="기본 비서 7명은 방출할 수 없습니다.")
    del AGENTS[agent_id]
    STORE.write("agent_delete", agent_id)
    save_agents()
    return {"ok": True}


MAX_IMAGE = 8 * 1024 * 1024
MAX_UPLOAD = (int(env("SUPABASE_MAX_FILE_MB", "50")) * 1024 * 1024) if isinstance(STORE, SupabaseStore) \
    else 2 * 1024 * 1024 * 1024


async def read_limited(file: UploadFile, limit: int) -> bytes:
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=400, detail=f"파일은 {limit // (1024 * 1024)}MB 이하만 올릴 수 있습니다.")
    return data


@app.post("/api/agents/{agent_id}/image")
async def upload_agent_image(agent_id: str, file: UploadFile = File(...)) -> dict[str, Any]:
    if agent_id not in AGENTS:
        raise HTTPException(status_code=404, detail="없는 비서입니다.")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        raise HTTPException(status_code=400, detail="jpg/png/webp/gif 이미지만 올릴 수 있습니다.")
    data = await read_limited(file, MAX_IMAGE)
    if isinstance(STORE, LocalStore):
        for old in (MEDIA_DIR / "_cards").glob(f"{agent_id}.*"):
            old.unlink(missing_ok=True)
    rel = f"_cards/{agent_id}{ext}"
    await STORE.put_file(rel, data, guess_mime(rel))
    AGENTS[agent_id]["imageUrl"] = f"{media_url(rel)}?v={int(time.time())}"
    save_agents()
    return {"ok": True, "imageUrl": AGENTS[agent_id]["imageUrl"]}


# ---- 지시 / 피드 / 컨펌 ----
@app.post("/api/command")
async def command(request: Request) -> dict[str, Any]:
    body = await request.json()
    text = str(body.get("command") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="지시 내용이 비어 있습니다.")
    # "지식 후방 수비수" / "사전: 급강하 슛" → AI 없이 지식 서재에서 바로 찾아 피드에 (무료·즉시)
    m = re.match(r"^(지식|사전)\s*[:：]?\s*(.+)$", text, re.S)
    if m:
        query = m.group(2).strip()[:200]
        job_id = new_job_id()
        new_item(job_id, "owner", "geomsaek", "command", "묘캣님 → 지식 서재 찾기", query)
        new_item(job_id, "geomsaek", "owner", "research", f"지식 서재: {query}", library_answer(query))
        return {"ok": True, "jobId": job_id, "instant": True}
    return {"ok": True, "jobId": submit_command(text[:4000], str(body.get("target") or "chonggwal"))}


@app.get("/api/knowledge/search")
async def knowledge_search(q: str = "", limit: int = 8) -> dict[str, Any]:
    """지식 서재 검색 (AI 호출 없음, 무료·즉시). 화면의 '지식 사전' 검색용."""
    hits = library_search(q, limit=max(1, min(limit, 30))) if q.strip() else []
    return {"ok": True, "query": q, "total": len(library_entries()),
            "results": [{"topic": e["topic"], "title": e["title"], "keywords": e["keywords"], "body": e["body"]}
                        for e in hits]}


@app.get("/api/knowledge")
async def knowledge_stats() -> dict[str, Any]:
    """지식 서재 주제별 항목 수."""
    topics: dict[str, int] = {}
    for e in library_entries():
        topics[e["topic"]] = topics.get(e["topic"], 0) + 1
    return {"ok": True, "total": sum(topics.values()), "topics": topics}


@app.post("/api/upgrade")
async def upgrade() -> dict[str, Any]:
    job_id = new_job_id()
    start_job(lambda: run_upgrade(job_id), job_id)
    return {"ok": True, "jobId": job_id}


@app.get("/api/feed")
async def feed(since: int | None = None) -> dict[str, Any]:
    items = sorted(FEED.values(), key=lambda i: i["seq"])
    items = [i for i in items if i["seq"] > since] if since is not None else items[-200:]
    return {"ok": True, "seq": SEQ, "pendingOwner": pending_owner_count(),
            "items": [public_item(i) for i in items]}


DECISION_ALIASES = {"approved": "approved", "approve": "approved", "confirm": "approved", "ok": "approved",
                    "rejected": "rejected", "reject": "rejected", "deny": "rejected"}


def decide(item_id: str, body: dict[str, Any]) -> dict[str, Any]:
    item = FEED.get(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="없는 항목입니다.")
    if (item.get("confirm") or {}).get("state") != "pending":
        raise HTTPException(status_code=409, detail="이미 결정된 항목입니다.")
    dec = DECISION_ALIASES.get(str(body.get("decision") or "").lower())
    if not dec:
        raise HTTPException(status_code=400, detail="decision은 approved 또는 rejected 입니다.")
    apply_decision(item, dec, str(body.get("feedback") or "").strip()[:2000])
    return {"ok": True, "itemId": item_id, "decision": dec}


@app.post("/api/feed/{item_id}/decision")
async def decision(item_id: str, request: Request) -> dict[str, Any]:
    return decide(item_id, await request.json())


@app.post("/api/review")
async def review_endpoint(request: Request) -> dict[str, Any]:
    """컨펌/반려: {"itemId": "f_...", "decision": "approved|rejected", "feedback": "반려 사유"}"""
    body = await request.json()
    return decide(str(body.get("itemId") or body.get("id") or ""), body)


@app.get("/api/review")
async def review_queue() -> dict[str, Any]:
    """묘캣님 컨펌 대기 목록."""
    items = [public_item(i) for i in sorted(FEED.values(), key=lambda i: i["seq"])
             if (i.get("confirm") or {}).get("level") == "owner" and i["confirm"].get("state") == "pending"]
    return {"ok": True, "items": items}


def update_policy(body: dict[str, Any]) -> None:
    auto = body.get("autoApprove") or {}
    for k in KIND_RANK:
        if k in auto:
            POLICY["autoApprove"][k] = bool(auto[k])
    if isinstance(body.get("notes"), str):
        POLICY["notes"] = body["notes"][:4000]
    STORE.write("policy", POLICY)


@app.get("/api/policy")
async def get_policy() -> dict[str, Any]:
    return {"ok": True, **POLICY}


@app.put("/api/policy")
async def put_policy(request: Request) -> dict[str, Any]:
    update_policy(await request.json())
    return {"ok": True, **POLICY}


# ---- 결과물 파일 ----
def check_folder(folder: str) -> str:
    folder = folder.strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_\-가-힣]{1,40}", folder):
        raise HTTPException(status_code=400, detail="잘못된 폴더 이름입니다.")
    return folder


@app.get("/api/media")
async def list_media(folder: str = "outputs") -> dict[str, Any]:
    folder = check_folder(folder)
    files = await STORE.list_files(folder)
    if files is None:
        raise HTTPException(status_code=404, detail="없는 폴더입니다.")
    out = [{**f, "url": media_url(f"{folder}/{f['name']}"), "type": media_type(f["name"])} for f in files]
    return {"ok": True, "folder": folder, "folders": await STORE.folders(), "files": out[:500]}


@app.post("/api/media/upload")
async def upload_media(folder: str = "sources", file: UploadFile = File(...)) -> dict[str, Any]:
    folder = check_folder(folder)
    if folder.startswith("_"):
        raise HTTPException(status_code=400, detail="이 폴더에는 올릴 수 없습니다.")
    name = safe_name(file.filename or "upload.bin")
    if isinstance(STORE, LocalStore):   # PC 에서는 큰 영상도 받도록 조금씩 나눠 저장
        path = STORE._path(f"{folder}/{name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path = path.with_name(f"{path.stem}_{int(time.time())}{path.suffix}")
        size, too_big = 0, False
        with path.open("wb") as f:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    too_big = True
                    break
                f.write(chunk)
        if too_big:
            path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="2GB 이하 파일만 올릴 수 있습니다.")
        rel = f"{folder}/{path.name}"
    else:
        data = await read_limited(file, MAX_UPLOAD)
        rel = f"{folder}/{name}"
        if await STORE.exists(rel):
            rel = f"{folder}/{Path(name).stem}_{int(time.time())}{Path(name).suffix}"
        await STORE.put_file(rel, data, guess_mime(rel))
        size = len(data)
    return {"ok": True, "file": {"name": Path(rel).name, "url": media_url(rel), "type": media_type(rel), "size": size}}


@app.get("/media/{rel:path}")
async def media_file(rel: str) -> Response:
    try:
        local = STORE.local_path(rel)
    except ValueError:
        raise HTTPException(status_code=400, detail="잘못된 경로입니다.")
    if isinstance(STORE, LocalStore):
        if not local:
            raise HTTPException(status_code=404, detail="없는 파일입니다.")
        return FileResponse(local, media_type=guess_mime(local.name))  # Range 요청(영상 탐색) 지원
    if media_type(rel) == "doc":   # 기획안 등 글은 서버가 직접 전달 (화면의 fetch 가 그대로 읽도록)
        data = await STORE.get_bytes(rel)
        if data is None:
            raise HTTPException(status_code=404, detail="없는 파일입니다.")
        return Response(data, media_type=guess_mime(rel))
    url = await STORE.signed_url(rel)
    if not url:
        raise HTTPException(status_code=404, detail="없는 파일입니다.")
    return RedirectResponse(url, status_code=307, headers={"Cache-Control": "no-store"})


# ---- PC 편집이 워커용 API ----
def touch_worker(request: Request) -> None:
    WORKER_SEEN["time"] = time.time()
    WORKER_SEEN["name"] = unquote(request.headers.get("x-worker-name", "pc"))[:40]


@app.get("/api/worker/jobs")
async def worker_jobs(request: Request, status: str = "EDIT_PENDING") -> dict[str, Any]:
    """워커가 30초마다 부른다. status=EDIT_PENDING 이면 가져갈 작업, all 이면 최근 작업 전체."""
    touch_worker(request)
    jobs = sorted(EDIT_JOBS.values(), key=lambda j: j.get("createdAt") or "")
    if status == "all":
        return {"ok": True, "jobs": [public_edit_job(j) for j in jobs[-50:]]}
    wanted = [s.strip() for s in status.split(",") if s.strip()]
    if not wanted or any(s not in EDIT_STATUSES for s in wanted):
        raise HTTPException(status_code=400, detail="알 수 없는 상태입니다.")
    picked = []
    for j in jobs:
        stale_from = next((p for p, ing in CLAIM_NEXT.items() if ing == j["status"]), None)
        if j["status"] in wanted or (stale_from in wanted and is_stale(j)):
            picked.append(public_edit_job(j))
    return {"ok": True, "jobs": picked}


def is_stale(j: dict[str, Any]) -> bool:
    """처리 중(~ING)인데 2시간 넘게 소식이 없으면 PC가 꺼진 것으로 보고 다시 가져갈 수 있게 한다."""
    limit = STALE_PREMIERE_SECONDS if j["status"] == "PREMIERE_EDITING" else STALE_EDITING_SECONDS
    return j["status"] in CLAIM_NEXT.values() and bool(j.get("updatedAt")) and \
        (datetime.now(KST) - datetime.fromisoformat(j["updatedAt"])).total_seconds() > limit


def get_edit_job(job_id: str) -> dict[str, Any]:
    j = EDIT_JOBS.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="없는 편집 작업입니다.")
    return j


@app.post("/api/worker/jobs/{edit_id}/claim")
async def worker_claim(edit_id: str, request: Request) -> dict[str, Any]:
    touch_worker(request)
    j = get_edit_job(edit_id)
    if is_stale(j):
        j["status"] = next(p for p, ing in CLAIM_NEXT.items() if ing == j["status"])
    if j["status"] not in CLAIM_NEXT:
        raise HTTPException(status_code=409, detail="이미 다른 곳에서 처리 중이거나 끝난 작업입니다.")
    j["status"], j["worker"] = CLAIM_NEXT[j["status"]], WORKER_SEEN["name"]
    save_edit_job(j)
    pc = WORKER_SEEN["name"]
    what = {"ANALYZING": ("장면 분석 중 (PC 워커)", f"{pc} PC가 영상에서 소리 큰 순간을 찾고 화면을 캡처하고 있습니다."),
            "EDITING": ("편집 중 (PC 워커)", f"{pc} PC가 컷 {len(j.get('clips') or [])}개로 미리보기 영상을 만들고 있습니다."),
            "RENDERING": ("완성본 만드는 중 (PC 워커)", f"{pc} PC가 1080p 완성본을 만들고 있습니다. 몇 분 걸립니다."),
            "PREMIERE_EDITING": ("프리미어 편집 시작 (PC)", f"{pc} PC에서 Claude Code 가 Premiere 를 켜고 편집을 시작했습니다.")}[j["status"]]
    set_status("pyeonjip", "working", what[0])
    new_item(j["jobId"], "pyeonjip", "owner", "status", *what)
    return {"ok": True, "job": public_edit_job(j)}


@app.get("/api/intel")
async def intel_info() -> dict[str, Any]:
    """정기 정보 수집 설정·상태 (화면에서 보여 주기용)."""
    cfg = load_intel_config()
    return {"ok": True, "enabled": cfg["enabled"], "times": cfg["times"], "membershipTier": cfg["membership_tier"],
            "sources": intel_sources(cfg), "last": KV.get("intel_last") or {}, "running": INTEL_STATE["running"]}


@app.get("/api/glossary")
async def glossary_info() -> dict[str, Any]:
    """모든 비서가 쓰는 이풋볼 용어집 (기본표 + 검색이가 새로 확인한 용어)."""
    return {"ok": True, "text": glossary_block(), "learned": KV.get("glossary_learned") or [],
            "last": KV.get("glossary_last") or {}}


@app.post("/api/glossary/learn")
async def glossary_learn_now() -> dict[str, Any]:
    """검색이 용어 학습을 지금 바로 (한국어 공식 명칭 확인)."""
    if INTEL_STATE.get("glossary_running"):
        raise HTTPException(status_code=409, detail="용어 학습이 이미 진행 중입니다.")
    job_id = new_job_id()
    new_item(job_id, "owner", "geomsaek", "command", "묘캣님 지시 → 검색이", "이풋볼 용어 학습 (한국어 공식 명칭 확인)")
    start_job(lambda: run_glossary_learn(job_id), job_id)
    return {"ok": True, "jobId": job_id}


@app.post("/api/intel/run")
async def intel_run_now(request: Request) -> dict[str, Any]:
    """지금 바로 정보 수집 (정해진 시각을 기다리지 않음).
    {"forgetLast": N} 이면 '이미 전달함' 기록의 마지막 N개를 지워 다시 찾게 한다 (중간에 끊긴 수집 되살리기)."""
    if INTEL_STATE["running"]:
        raise HTTPException(status_code=409, detail="정보 수집이 이미 진행 중입니다.")
    try:
        body = await request.json()
    except Exception:
        body = {}
    n = int((body or {}).get("forgetLast") or 0)
    if n > 0:
        KV["intel_seen"] = [str(u) for u in (KV.get("intel_seen") or [])][:-min(n, 20)]
        STORE.write("kv", {"intel_seen": KV["intel_seen"]})
    job_id = new_job_id()
    new_item(job_id, "owner", "geomsaek", "command", "묘캣님 지시 → 검색이", "이풋볼 심층 정보 지금 수집")
    start_job(lambda: run_intel(job_id, manual=True), job_id)
    return {"ok": True, "jobId": job_id}


@app.post("/api/worker/jobs/{edit_id}/retry")
async def worker_retry(edit_id: str, request: Request) -> dict[str, Any]:
    """실패한 편집 작업을 처음 단계부터 다시 대기열에 넣는다 (같은 지시·같은 작업 번호)."""
    j = get_edit_job(edit_id)
    if j["status"] not in ("FAILED", "CANCELLED"):
        raise HTTPException(status_code=409, detail=f"실패한 작업만 다시 시작할 수 있습니다 (지금: {j['status']}).")
    engine = ((j.get("result") or {}).get("plan") or {}).get("engine")
    j["status"] = "PREMIERE_PENDING" if engine == "premiere" else ("EDIT_PENDING" if j.get("clips") else "ANALYZE_PENDING")
    j["error"] = ""
    save_edit_job(j)
    new_item(j["jobId"], "pyeonjip", "owner", "status", "편집 다시 시작", f"실패했던 작업을 다시 맡깁니다. {worker_where()}")
    return {"ok": True, "status": j["status"]}


@app.post("/api/worker/jobs/{edit_id}/progress")
async def worker_progress(edit_id: str, request: Request) -> dict[str, Any]:
    """오래 걸리는 프리미어 편집의 진행 상황을 피드에 올린다 (워커가 바뀔 때만 보냄)."""
    touch_worker(request)
    j = get_edit_job(edit_id)
    if j["status"] not in CLAIM_NEXT.values():
        raise HTTPException(status_code=409, detail="처리 중인 작업이 아닙니다.")
    body = await request.json()
    text = str(body.get("text") or "").strip()[:1500]
    if text:
        save_edit_job(j)   # updatedAt 갱신 → 오래 걸려도 '멈춤'으로 보지 않음
        set_status("pyeonjip", "working", text.splitlines()[0][:60])
        new_item(j["jobId"], "pyeonjip", "owner", "status", "프리미어 편집 진행 중", text)
    return {"ok": True}


@app.post("/api/worker/jobs/{edit_id}/analysis")
async def worker_analysis(edit_id: str, request: Request) -> dict[str, Any]:
    """워커가 장면 후보(소리 큰 순간 + 캡처 이미지 주소)를 보낸다 → 편집이가 보고 컷을 고른다."""
    touch_worker(request)
    j = get_edit_job(edit_id)
    if j["status"] != "ANALYZING":
        raise HTTPException(status_code=409, detail="장면 분석 중인 작업이 아닙니다.")
    body = await request.json()
    moments = []
    for m in (body.get("moments") or [])[:MAX_VISION_IMAGES * 2]:
        if isinstance(m, dict) and m.get("file"):
            img = str(m.get("image") or "")
            moments.append({"file": str(m["file"])[:300], "time": str(m.get("time") or "")[:24],
                            "score": round(float(m.get("score") or 0), 1),
                            "image": img if img.startswith("/media/") else "",
                            "kind": "sheet" if m.get("kind") == "sheet" else "peak"})
    durations = {str(k)[:300]: str(v)[:12] for k, v in (body.get("durations") or {}).items()}
    j.setdefault("result", {})["analysis"] = {"moments": moments, "durations": durations,
                                              "note": str(body.get("note") or "")[:2000]}
    save_edit_job(j)
    if not moments:
        j["status"], j["error"] = "FAILED", str(body.get("note") or "장면 후보를 찾지 못했습니다.")[:2000]
        save_edit_job(j)
        set_status("pyeonjip", "idle")
        new_item(j["jobId"], "pyeonjip", "owner", "error", "장면 분석 실패", j["error"])
        return {"ok": True}
    start_job(lambda: choose_clips_from_analysis(j), j["jobId"] + "_pick")
    return {"ok": True, "count": len(moments)}


@app.post("/api/worker/jobs/{edit_id}/files")
async def worker_upload(edit_id: str, request: Request, file: UploadFile = File(...)) -> dict[str, Any]:
    touch_worker(request)
    j = get_edit_job(edit_id)
    if j["status"] not in CLAIM_NEXT.values():
        raise HTTPException(status_code=409, detail="처리 중인 작업이 아닙니다.")
    data = await read_limited(file, MAX_UPLOAD)
    rel = f"outputs/{stamp()}_편집이_{safe_name(file.filename or 'preview.mp4')}"
    await STORE.put_file(rel, data, guess_mime(rel))
    return {"ok": True, "file": {"type": media_type(rel), "url": media_url(rel), "name": Path(rel).name,
                                 "size": len(data)}}


@app.post("/api/worker/jobs/{edit_id}/complete")
async def worker_complete(edit_id: str, request: Request) -> dict[str, Any]:
    """미리보기 업로드가 끝나면 상태를 '컨펌 대기(CONFIRM_PENDING)'로 바꾸고 묘캣님께 컨펌 요청."""
    touch_worker(request)
    j = get_edit_job(edit_id)
    if j["status"] not in ("EDITING", "RENDERING", "PREMIERE_EDITING"):
        raise HTTPException(status_code=409, detail="편집 중인 작업이 아닙니다.")
    body = await request.json()
    if j["status"] == "PREMIERE_EDITING":   # 프리미어 결과(프로젝트·완성본 경로)를 기억해 둔다 → 반려 시 이어서 수정
        info = body.get("premiere") if isinstance(body.get("premiere"), dict) else {}
        j.setdefault("result", {}).update({k: str(info.get(k) or "")[:500] if not isinstance(info.get(k), list)
                                           else [str(x)[:200] for x in info[k]][:20]
                                           for k in ("project", "sequences", "final", "summary", "localDir")})
        if info.get("title"):
            j["title"] = str(info["title"])[:100]
    files = [f for f in (body.get("files") or []) if isinstance(f, dict) and str(f.get("url", "")).startswith("/media/")]
    note = str(body.get("note") or "")[:3000]
    files.sort(key=lambda f: 0 if f.get("type") == "video" else 1)   # 영상을 맨 앞에
    if j["status"] == "RENDERING":   # 완성본 → 끝 (올림이가 업로드 글 준비)
        j["status"] = "DONE"
        j.setdefault("result", {})["final"] = {"files": files, "note": note,
                                               "localPath": str(body.get("localPath") or "")[:500]}
        save_edit_job(j)
        set_status("pyeonjip", "idle")
        new_item(j["jobId"], "pyeonjip", "owner", "edit", f"완성본 완성 — {j.get('title') or j['command'][:30]}",
                 note, files)
        outputs = {"pyeonjip": j["instructions"]}
        start_job(lambda: run_publish_prep(j["jobId"], j["command"], outputs), j["jobId"] + "_pub")
        return {"ok": True, "job": public_edit_job(j)}
    j["status"] = "CONFIRM_PENDING"
    j.setdefault("result", {}).update({"files": files, "note": note})
    item = new_item(
        j["jobId"], "pyeonjip", "owner", "edit", f"편집 미리보기 완료 — {j.get('title') or j['command'][:30]}",
        (note + "\n\n" if note else "") + "[편집 지시서 요약]\n" + j["instructions"][:1500], files,
        {"level": "owner", "state": "pending", "reason": "편집 미리보기는 묘캣님 확인 필요"},
        extra={"editJob": j["id"], "command": j["command"], "kinds": ["edit"],
               "outputs": {"pyeonjip": j["instructions"]}})
    j["feedItemId"] = item["id"]
    save_edit_job(j)
    set_status("pyeonjip", "idle")
    return {"ok": True, "job": public_edit_job(j), "feedItemId": item["id"]}


@app.post("/api/worker/jobs/{edit_id}/fail")
async def worker_fail(edit_id: str, request: Request) -> dict[str, Any]:
    touch_worker(request)
    j = get_edit_job(edit_id)
    body = await request.json()
    j["status"], j["error"] = "FAILED", str(body.get("error") or "알 수 없는 오류")[:2000]
    save_edit_job(j)
    set_status("pyeonjip", "idle")
    new_item(j["jobId"], "pyeonjip", "owner", "error", "PC 편집 실패", j["error"])
    return {"ok": True}


@app.post("/api/worker/sources")
async def worker_sources(request: Request) -> dict[str, Any]:
    """워커가 PC 소스 폴더의 '파일 이름' 목록만 보낸다 (파일 자체는 올리지 않음)."""
    touch_worker(request)
    body = await request.json()
    files = [str(f)[:300] for f in (body.get("files") or [])][:500]
    music = [str(f)[:200] for f in (body.get("music") or [])][:100]
    KV["worker_sources"] = {"files": files, "music": music, "time": now_iso(), "worker": WORKER_SEEN["name"]}
    STORE.write("kv", {"worker_sources": KV["worker_sources"]})
    return {"ok": True, "count": len(files)}


# ---- 구버전 대시보드 호환 ----
@app.post("/webhook/myocat-squad")
async def webhook(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON 본문이 필요합니다.")
    event = payload.get("event")
    if event == "ping":
        return JSONResponse({"ok": True, "event": "pong", "provider": AI_PROVIDER, "time": now_iso()})
    if event == "confirmation_decision":
        add_decision({"time": now_iso(), "itemId": payload.get("itemId"), "itemTitle": payload.get("itemTitle"),
                      "kind": "", "decision": payload.get("decision"), "feedback": payload.get("feedback") or ""})
        return JSONResponse({"ok": True, "saved": True})
    if event == "agent_command":
        text = str(payload.get("command") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="command가 비어 있습니다.")
        job_id = submit_command(text, str((payload.get("targetAgent") or {}).get("id") or "chonggwal"))
        return JSONResponse({"ok": True, "jobId": job_id, "route": "백그라운드 작업",
                             "reply": "작업을 시작했습니다. 진행 상황은 피드(/api/feed)에 올라옵니다.", "steps": []})
    raise HTTPException(status_code=400, detail=f"알 수 없는 event: {event}")


if __name__ == "__main__":
    import uvicorn

    host = "0.0.0.0" if (ALLOW_LAN or IS_CLOUD) else "127.0.0.1"
    print(f"\n  묘캣 AI 스쿼드 백엔드 v4 실행 중 → 이 PC 브라우저: http://localhost:{PORT}")
    print(f"  저장소: {'Supabase' if isinstance(STORE, SupabaseStore) else '이 PC (backend/data, media)'}"
          f" / 모델: light={model_for('geomsaek')} heavy={model_for('chonggwal')}")
    if ALLOW_LAN and not IS_CLOUD:
        for url in lan_urls(PORT):
            print(f"  폰/태블릿(같은 와이파이): {url}/?token={SECRET}")
        print("  ※ 위 주소에는 비밀 토큰이 들어 있습니다. 다른 사람에게 보여 주지 마세요.")
    print()
    uvicorn.run(app, host=host, port=PORT)
