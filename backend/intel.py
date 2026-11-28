"""
검색이 정기 정보 수집 + 디잔이 멤버십 이미지 그리기

- load_intel_config(): backend/intel.toml (정보원 목록, 수집 시각, 멤버십 등급)
- due_slot(): 지금 실행해야 할 수집 시각이 있는지 (서버가 잠들어 있다 깨어나도 그날 빠진 시각을 따라잡음)
- render_membership_cards(): 디잔이가 정리한 내용(JSON)을 1080x1350 PNG 여러 장으로 그린다 (서버에서 바로, AI 이미지 비용 없음)
"""

from __future__ import annotations

import io
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

BASE = Path(__file__).resolve().parent
FONT_DIR = BASE / "fonts"


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------
def load_intel_config(path: Path | None = None) -> dict[str, Any]:
    path = path or (BASE / "intel.toml")
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        print(f"[정보 수집 설정] {path.name} 을 읽지 못했습니다: {e}")
        cfg = {}
    times = [str(t) for t in cfg.get("times") or ["08:00"]]
    sources = [s for s in cfg.get("sources") or [] if isinstance(s, dict) and s.get("url")]
    return {"times": times, "enabled": bool(cfg.get("enabled", True)), "max_items": int(cfg.get("max_items") or 6),
            "membership_tier": str(cfg.get("membership_tier") or ""), "sources": sources}


def due_slot(times: list[str], now: datetime, done: set[str]) -> str | None:
    """오늘 이미 지난 수집 시각 중 아직 안 한 것(가장 최근 1개)을 'YYYY-MM-DD HH:MM' 으로 돌려준다.
    서버가 잠들어 있어 시각을 놓쳐도, 깨어나면 그날 것 하나를 따라잡는다 (6시간 넘게 지난 건 건너뜀)."""
    best = None
    for t in times:
        try:
            h, m = (int(x) for x in t.split(":"))
        except ValueError:
            continue
        slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
        key = slot.strftime("%Y-%m-%d %H:%M")
        if slot <= now and now - slot <= timedelta(hours=6) and key not in done:
            if best is None or slot > best[0]:
                best = (slot, key)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# 멤버십 정보 이미지 (1080x1350, 4:5 — 유튜브 커뮤니티/멤버십 게시물에 잘 맞음)
# ---------------------------------------------------------------------------
W, H = 1080, 1350
PAD = 56
BG = (11, 18, 38)
PANEL = (22, 33, 62)
WHITE = (245, 247, 252)
GRAY = (150, 163, 190)
AMBER = (255, 199, 44)
CYAN = (34, 211, 238)
CONF = {"verified": ("검증됨", (34, 197, 94)), "likely": ("유력", (56, 189, 248)),
        "unverified": ("확인 중", (245, 158, 11)), "rumor": ("루머", (244, 63, 94))}
TAG_COLORS = [(34, 211, 238), (168, 85, 247), (251, 146, 60), (52, 211, 153), (244, 114, 182), (250, 204, 21)]


def _font(name: str, size: int):
    for cand in (FONT_DIR / name, FONT_DIR / "NanumSquareNeo-bRg.ttf"):
        if cand.exists():
            return ImageFont.truetype(str(cand), size)
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int, max_lines: int) -> list[str]:
    """한글은 띄어쓰기 단위로, 너무 긴 단어는 글자 단위로 줄바꿈."""
    lines: list[str] = []
    for para in str(text or "").split("\n"):
        line = ""
        for word in para.split(" "):
            cand = (line + " " + word).strip()
            if draw.textlength(cand, font=font) <= width:
                line = cand
                continue
            if line:
                lines.append(line)
            line = ""
            for ch in word:   # 단어 자체가 긴 경우
                if draw.textlength(line + ch, font=font) > width:
                    lines.append(line)
                    line = ch
                else:
                    line += ch
        if line:
            lines.append(line)
    if not lines:
        return [""]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and draw.textlength(lines[-1] + "…", font=font) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] += "…"
    return lines


def _card_layout(draw, card: dict[str, Any], f_head, f_body, inner: int) -> tuple[int, list[str], list[list[str]]]:
    head = _wrap(draw, card.get("headline", ""), f_head, inner, 2)
    points = [_wrap(draw, p, f_body, inner - 30, 2) for p in (card.get("points") or [])[:3] if str(p).strip()]
    h = 28 + 44 + 14 + len(head) * 48 + 10 + sum(len(p) * 40 + 8 for p in points) + 44 + 16
    return h, head, points


def render_membership_cards(content: dict[str, Any], date_text: str, tier: str = "") -> list[bytes]:
    """content = {title, subtitle, cards:[{tag, headline, points[], source, confidence}]} → PNG 바이트 목록."""
    cards = [c for c in (content.get("cards") or []) if isinstance(c, dict) and c.get("headline")]
    f_brand, f_date = _font("NanumSquareRoundEB.ttf", 34), _font("NanumSquareNeo-bRg.ttf", 28)
    f_title, f_sub = _font("NanumSquareNeo-dEb.ttf", 60), _font("NanumSquareNeo-bRg.ttf", 32)
    f_tag, f_head = _font("NanumSquareNeo-dEb.ttf", 26), _font("NanumSquareNeo-dEb.ttf", 40)
    f_body, f_small = _font("NanumSquareNeo-bRg.ttf", 31), _font("NanumSquareNeo-bRg.ttf", 25)
    inner = W - PAD * 2 - 64

    # 카드를 페이지에 나눠 담기 (첫 장은 제목 공간이 있어 카드가 적게 들어감)
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    first_top, other_top, bottom = 430, 230, H - 110
    pages: list[list[dict[str, Any]]] = []
    cur, y = [], first_top
    for card in cards:
        h = _card_layout(probe, card, f_head, f_body, inner)[0]
        if cur and y + h > bottom:
            pages.append(cur)
            cur, y = [], other_top
        cur.append(card)
        y += h + 24
    if cur or not pages:
        pages.append(cur)

    out = []
    for pi, page in enumerate(pages):
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, W, 112], fill=(16, 26, 52))
        d.rectangle([0, 108, W, 112], fill=AMBER)
        d.text((PAD, 36), "이풋볼 묘캣 멤버십", font=f_brand, fill=AMBER)
        right = f"{date_text}  ·  {pi + 1}/{len(pages)}"
        d.text((W - PAD - d.textlength(right, font=f_date), 42), right, font=f_date, fill=GRAY)
        y = 150
        if pi == 0:
            d.text((PAD, y), "심층 정보 브리핑" + (f"  ·  {tier}" if tier else ""), font=f_sub, fill=CYAN)
            y += 56
            for line in _wrap(d, content.get("title") or "이번 주 이풋볼 심층 정보", f_title, W - PAD * 2, 2):
                d.text((PAD, y), line, font=f_title, fill=WHITE)
                y += 74
            for line in _wrap(d, content.get("subtitle") or "", f_sub, W - PAD * 2, 2):
                d.text((PAD, y), line, font=f_sub, fill=GRAY)
                y += 44
            y = max(y + 16, first_top - 20)
        else:
            d.text((PAD, y), str(content.get("title") or ""), font=f_sub, fill=GRAY)
            y = other_top - 10
        for card in page:
            h, head, points = _card_layout(d, card, f_head, f_body, inner)
            x0, x1 = PAD, W - PAD
            color = TAG_COLORS[cards.index(card) % len(TAG_COLORS)]
            d.rounded_rectangle([x0, y, x1, y + h], radius=26, fill=PANEL)
            d.rounded_rectangle([x0, y, x0 + 10, y + h], radius=5, fill=color)
            cy = y + 28
            tag = str(card.get("tag") or "정보")[:10]
            tw = d.textlength(tag, font=f_tag)
            d.rounded_rectangle([x0 + 32, cy, x0 + 32 + tw + 28, cy + 40], radius=20, fill=color)
            d.text((x0 + 46, cy + 6), tag, font=f_tag, fill=BG)
            label, ccol = CONF.get(str(card.get("confidence") or "unverified").lower(), CONF["unverified"])
            lw = d.textlength(label, font=f_tag)
            d.rounded_rectangle([x1 - 32 - lw - 28, cy, x1 - 32, cy + 40], radius=20, outline=ccol, width=3)
            d.text((x1 - 32 - lw - 14, cy + 6), label, font=f_tag, fill=ccol)
            cy += 44 + 14
            for line in head:
                d.text((x0 + 32, cy), line, font=f_head, fill=WHITE)
                cy += 48
            cy += 10
            for p in points:
                d.ellipse([x0 + 36, cy + 14, x0 + 46, cy + 24], fill=color)
                for line in p:
                    d.text((x0 + 62, cy), line, font=f_body, fill=(214, 222, 240))
                    cy += 40
                cy += 8
            src = "출처: " + str(card.get("source") or "-")
            d.text((x0 + 32, cy + 6), _wrap(d, src, f_small, inner, 1)[0], font=f_small, fill=GRAY)
            y += h + 24
        foot = "멤버십 전용 콘텐츠 · 무단 공유 금지 · 묘캣 MYOCAT 이풋볼"
        d.text(((W - d.textlength(foot, font=f_small)) / 2, H - 70), foot, font=f_small, fill=(110, 122, 150))
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        out.append(buf.getvalue())
    return out
