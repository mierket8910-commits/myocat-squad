"""
묘캣 AI 스쿼드 — PC 편집이 워커 (Windows)

PC가 켜져 있는 동안 30초마다 클라우드 서버에 할 일이 있는지 확인하고 처리한다.

  ① 장면 분석 (ANALYZE_PENDING): 녹화본에서 소리(함성·해설)가 크게 튄 순간을 찾고 그 순간 화면 3장을 캡처해 올림
     → 서버의 편집이가 캡처를 직접 보고 컷을 고름
  ② 미리보기 (EDIT_PENDING): 고른 구간을 잘라 저용량 미리보기 MP4(쇼츠면 세로) + Premiere XML + 자막 SRT
     → '컨펌 대기(CONFIRM_PENDING)'
  ③ 완성본 (RENDER_PENDING, 묘캣님 승인 후): 1080p 완성본 (쇼츠 1080x1920 / 가로 1920x1080),
     제목·자막·줌·배경음악(MUSIC_DIR) → '완성(DONE)', 올림이가 업로드 글 준비

원본 영상 파일은 밖으로 보내지 않는다. 서버에는 '파일 이름 목록'과 '완성된 미리보기'만 올라간다.
설정은 같은 폴더의 .env (.env.example 을 복사) 에 넣는다.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")


def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


SERVER_URL = env("SERVER_URL", "http://localhost:8000").rstrip("/")
PIN = env("MYOCAT_PIN")
SOURCE_DIRS = [Path(p.strip().strip('"')) for p in env("SOURCE_DIRS").split(";") if p.strip()]
POLL_SECONDS = max(10, int(env("POLL_SECONDS", "30") or 30))
OUTPUT_DIR = Path(env("OUTPUT_DIR") or (BASE / "outputs"))
PREVIEW_HEIGHT = int(env("PREVIEW_HEIGHT", "480") or 480)
MAX_UPLOAD_MB = float(env("MAX_UPLOAD_MB", "45") or 45)        # Supabase 무료 요금제는 파일당 50MB
MAX_CLIP_SECONDS = 180
WORKER_NAME = env("WORKER_NAME") or socket.gethostname()
CAPTION_FONT = env("CAPTION_FONT", r"C:\Windows\Fonts\malgunbd.ttf")
MUSIC_DIR = Path(env("MUSIC_DIR").strip('"')) if env("MUSIC_DIR") else None   # 저작권 걱정 없는 배경음악 폴더
MUSIC_VOLUME = float(env("MUSIC_VOLUME", "0.18") or 0.18)                       # 게임 소리 대비 음악 크기
FINAL_CRF = int(env("FINAL_CRF", "20") or 20)                                    # 완성본 화질 (낮을수록 고화질·큰 용량)
# 프리미어 편집 (Claude Code 무인 실행)
CLAUDE_CMD = env("CLAUDE_CMD", "claude")
PREMIERE_ROOM = Path(env("PREMIERE_ROOM") or (BASE / "편집실"))
PREMIERE_TIMEOUT_MIN = int(env("PREMIERE_TIMEOUT_MIN", "240") or 240)
PREMIERE_DIRS = [Path(p.strip()) for p in env(
    "PREMIERE_DIRS", r"C:\pm;D:\;I:\;E:\;" + str(Path.home() / ".claude" / "projects")).split(";") if p.strip()]
# 이풋볼 화면 왼쪽 위 스코어판 위치 (화면 비율: x,y,너비,높이). 타임라인 시트에 확대해 붙여 편집이가 스코어를 읽는다
try:
    SCOREBOARD_CROP = tuple(float(v) for v in env("SCOREBOARD_CROP", "0.035,0.042,0.335,0.055").split(","))[:4]
    assert len(SCOREBOARD_CROP) == 4
except (ValueError, AssertionError):
    SCOREBOARD_CROP = (0.035, 0.042, 0.335, 0.055)
LOG_FILE = Path(env("LOG_FILE") or (BASE / "worker.log"))

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".m4v", ".webm", ".avi", ".ts", ".flv"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}


# ---------------------------------------------------------------------------
# 로그 (작업 스케줄러로 실행되면 화면이 없으므로 파일에도 남긴다)
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except (UnicodeEncodeError, OSError):
        pass
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 5 * 1024 * 1024:
            LOG_FILE.replace(LOG_FILE.with_suffix(".old.log"))
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# ffmpeg 찾기: FFMPEG_PATH → PATH → imageio-ffmpeg(파이썬 패키지에 들어 있는 ffmpeg)
# ---------------------------------------------------------------------------
def find_ffmpeg() -> str:
    cand = env("FFMPEG_PATH")
    if cand and Path(cand).is_file():
        return cand
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise SystemExit("ffmpeg 를 찾지 못했습니다. 워커실행.bat 을 다시 실행하거나 .env 에 FFMPEG_PATH 를 적어 주세요.")


FFMPEG = ""
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run_ffmpeg(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([FFMPEG, "-hide_banner", "-nostdin", *args], cwd=cwd, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)


def probe(path: Path) -> dict:
    """ffmpeg -i 출력에서 길이·fps·해상도·오디오 유무를 읽는다 (ffprobe 없이)."""
    err = run_ffmpeg(["-i", str(path)]).stderr
    info = {"duration": 0.0, "fps": 30.0, "width": 1920, "height": 1080, "audio": "Audio:" in err}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*fps", err)
    if m:
        info["fps"] = float(m.group(1))
    return info


# ---------------------------------------------------------------------------
# 서버 통신
# ---------------------------------------------------------------------------
def client() -> httpx.Client:
    headers = {"X-Myocat-Pin": PIN, "X-Worker-Name": quote(WORKER_NAME)}
    # Render 무료 서버는 잠들어 있다가 깨는 데 1분쯤 걸릴 수 있어 넉넉히 기다린다
    return httpx.Client(base_url=SERVER_URL, headers=headers, timeout=httpx.Timeout(180, connect=60),
                        follow_redirects=True)


def api(c: httpx.Client, method: str, path: str, **kw) -> dict:
    res = c.request(method, path, **kw)
    if res.status_code == 401:
        raise SystemExit("PIN 이 맞지 않습니다. worker\\.env 의 MYOCAT_PIN 을 서버(Render)와 똑같이 맞춰 주세요.")
    if res.status_code >= 400:
        try:
            body = res.json()
            detail = body.get("detail") or body.get("error")
        except Exception:
            detail = res.text[:200]
        raise RuntimeError(f"서버 오류 {res.status_code} ({path}): {detail}")
    return res.json()


# ---------------------------------------------------------------------------
# 소스 폴더
# ---------------------------------------------------------------------------
def scan_sources(limit: int = 3000) -> list[Path]:
    files: list[Path] = []
    for folder in SOURCE_DIRS:
        if not folder.is_dir():
            log(f"소스 폴더가 없습니다: {folder}")
            continue
        try:
            for p in folder.rglob("*"):
                if p.is_file() and p.suffix.lower() in VIDEO_EXT | AUDIO_EXT | IMAGE_EXT:
                    files.append(p)
                    if len(files) >= limit:
                        break
        except OSError as e:
            log(f"소스 폴더 읽기 오류 {folder}: {e}")
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def send_sources(c: httpx.Client) -> int:
    names = [f"{p.parent.name}/{p.name}" for p in scan_sources() if p.suffix.lower() in VIDEO_EXT | AUDIO_EXT][:500]
    music = [p.name for p in music_files()][:100]
    api(c, "POST", "/api/worker/sources", json={"files": names, "music": music})
    return len(names)


def resolve_clip(name: str, files: list[Path], c: httpx.Client, tmp: Path) -> Path | None:
    """편집이가 적은 이름(예: '녹화본/경기1.mp4')을 실제 파일로 찾는다."""
    want = name.replace("\\", "/").strip().lstrip("-").strip().lower()
    base = want.rsplit("/", 1)[-1]
    for p in files:
        if f"{p.parent.name}/{p.name}".lower() == want:
            return p
    for p in files:
        if p.name.lower() == base:
            return p
    stem = Path(base).stem
    for p in files:
        if p.stem.lower() == stem:
            return p
    # 폰에서 올린 소스(media/sources)는 서버에서 내려받는다
    try:
        res = c.get(f"/media/sources/{quote(Path(name).name)}")
        if res.status_code == 200 and len(res.content) > 1000:
            out = tmp / f"dl_{Path(name).name}"
            out.write_bytes(res.content)
            return out
    except httpx.HTTPError:
        pass
    return None


def to_seconds(t: str) -> float:
    t = str(t or "0").strip().replace(",", ".")
    try:
        parts = [float(x) for x in t.split(":")]
    except ValueError:
        return 0.0
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return max(0.0, sec)


def srt_time(sec: float) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def ff_path(p: Path) -> str:
    """ffmpeg 필터 안에서 쓸 경로 (C\\:/Windows/... 형태)."""
    return str(p).replace("\\", "/").replace(":", "\\:")


# ---------------------------------------------------------------------------
# Premiere XML (FCP7 xmeml v4) — 원본 파일을 가리키는 컷 타임라인
# ---------------------------------------------------------------------------
def xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def rate_xml(fps: float) -> str:
    tb = max(1, round(fps))
    ntsc = "TRUE" if abs(fps - tb) > 0.01 else "FALSE"
    return f"<rate><timebase>{tb}</timebase><ntsc>{ntsc}</ntsc></rate>"


def premiere_xml(title: str, cuts: list[dict]) -> str:
    seq_fps = cuts[0]["info"]["fps"] if cuts else 30.0
    seq_tb = max(1, round(seq_fps))
    w, h = (cuts[0]["info"]["width"], cuts[0]["info"]["height"]) if cuts else (1920, 1080)
    file_ids: dict[str, str] = {}
    v_items, a_items = [], []
    pos = 0
    for i, cut in enumerate(cuts, 1):
        info, src = cut["info"], cut["src"]
        tb = max(1, round(info["fps"]))
        fin, fout = int(cut["start"] * tb), int((cut["start"] + cut["dur"]) * tb)
        length = int(round(cut["dur"] * seq_tb))
        key = str(src)
        if key in file_ids:
            file_el = f'<file id="{file_ids[key]}"/>'
        else:
            file_ids[key] = f"file-{len(file_ids) + 1}"
            url = "file://localhost/" + quote(str(src).replace("\\", "/"), safe="/")
            file_el = (f'<file id="{file_ids[key]}"><name>{xml_escape(src.name)}</name><pathurl>{url}</pathurl>'
                       f'{rate_xml(info["fps"])}<duration>{int(info["duration"] * tb)}</duration>'
                       f'<media><video><samplecharacteristics><width>{info["width"]}</width>'
                       f'<height>{info["height"]}</height></samplecharacteristics></video>'
                       + ('<audio><channelcount>2</channelcount></audio>' if info["audio"] else '')
                       + '</media></file>')
        common = (f'<name>{xml_escape(src.name)}</name><duration>{int(info["duration"] * tb)}</duration>'
                  f'{rate_xml(info["fps"])}<start>{pos}</start><end>{pos + length}</end>'
                  f'<in>{fin}</in><out>{fout}</out>')
        v_items.append(f'<clipitem id="clipitem-v{i}">{common}{file_el}</clipitem>')
        if info["audio"]:
            a_items.append(f'<clipitem id="clipitem-a{i}">{common}<file id="{file_ids[key]}"/>'
                           '<sourcetrack><mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack></clipitem>')
        pos += length
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n<xmeml version="4">\n'
            f'<sequence id="sequence-1"><name>{xml_escape(title)}</name><duration>{pos}</duration>'
            f'{rate_xml(seq_fps)}<media><video><format><samplecharacteristics>{rate_xml(seq_fps)}'
            f'<width>{w}</width><height>{h}</height></samplecharacteristics></format>'
            f'<track>{"".join(v_items)}</track></video>'
            f'<audio><track>{"".join(a_items)}</track></audio></media></sequence>\n</xmeml>\n')


# ---------------------------------------------------------------------------
# 화면 구성 (미리보기와 완성본이 같은 모양)
#   shorts   : 세로 9:16 — 흐린 배경 위에 경기 화면, 위쪽 제목, 아래쪽 자막
#   landscape: 가로 16:9 — 경기 화면 그대로, 아래쪽 자막
#   zoom=true 인 컷은 화면 가운데를 1.35배 확대
# ---------------------------------------------------------------------------
def job_format(job: dict) -> str:
    plan = (job.get("result") or {}).get("plan") or {}
    return plan.get("format") if plan.get("format") in ("shorts", "landscape") else "landscape"


def frame_size(fmt: str, height: int) -> tuple[int, int]:
    """fmt 와 기준 높이(가로 영상의 세로 해상도)로 출력 크기를 정한다. 짝수로 맞춘다."""
    if fmt == "shorts":
        w = height if height % 2 == 0 else height + 1
        return w, int(round(w * 16 / 9 / 2)) * 2
    return int(round(height * 16 / 9 / 2)) * 2, height


def text_filter(text: str, tmp: Path, tag: str, size: str, y: str) -> str:
    if not text or not Path(CAPTION_FONT).is_file():
        return ""
    f = tmp / f"txt_{tag}.txt"
    f.write_text(text, encoding="utf-8")
    return (f",drawtext=fontfile='{ff_path(Path(CAPTION_FONT))}':textfile='{ff_path(f)}':fontcolor=white"
            f":fontsize={size}:borderw=4:bordercolor=black:x=(w-text_w)/2:y={y}")


def encode_part(cut: dict, out: Path, tmp: Path, fmt: str, size: tuple[int, int], title: str,
                vcodec: list[str], abitrate: str, with_text: bool) -> subprocess.CompletedProcess:
    W, H = size
    dur = cut["dur"]
    zoom = "crop=iw/1.35:ih/1.35," if cut.get("zoom") else ""
    if fmt == "shorts":
        v = (f"[0:v]fps=30,split[a][b];"
             f"[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
             f"boxblur=8:1,eq=brightness=-0.15,scale={W}:{H}[bg];"
             f"[b]{zoom}scale={W}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
    else:
        v = f"[0:v]fps=30,{zoom}scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2"
    v += ",setsar=1,format=yuv420p"
    if dur > 1:
        v += f",fade=t=in:st=0:d=0.2,fade=t=out:st={dur - 0.2:.3f}:d=0.2"
    if with_text:
        tag = out.stem
        if fmt == "shorts":
            v += text_filter(title, tmp, tag + "_t", "h/24", "h*0.12")
            v += text_filter(cut["caption"], tmp, tag + "_c", "h/22", "h*0.72")
        else:
            v += text_filter(cut["caption"], tmp, tag + "_c", "h/14", "h-text_h-h/12")
    v += "[v]"
    args = ["-y", "-ss", f"{cut['start']:.3f}", "-t", f"{dur:.3f}", "-i", str(cut["src"])]
    if cut["info"]["audio"]:
        fade = f",afade=t=in:d=0.15,afade=t=out:st={max(0.0, dur - 0.15):.3f}:d=0.15" if dur > 1 else ""
        graph = v + f";[0:a]aresample=48000{fade}[a]"
        amap = ["-map", "[v]", "-map", "[a]"]
    else:   # 소리가 없는 소스는 무음을 넣어 이어붙이기가 깨지지 않게 한다
        args += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        graph = v
        amap = ["-map", "[v]", "-map", "1:a:0"]
    args += ["-filter_complex", graph, *amap, *vcodec,
             "-c:a", "aac", "-b:a", abitrate, "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(out)]
    return run_ffmpeg(args, cwd=tmp)


def build_video(cuts: list[dict], out: Path, tmp: Path, fmt: str, size: tuple[int, int], title: str,
                vcodec: list[str], abitrate: str, label: str) -> None:
    parts = []
    for i, cut in enumerate(cuts):
        part = tmp / f"{label}_{i:03d}.mp4"
        r = encode_part(cut, part, tmp, fmt, size, title, vcodec, abitrate, with_text=True)
        if r.returncode != 0:
            log(f"글자 넣기 실패 → 글자 없이 다시 시도 ({cut['src'].name}): {r.stderr[-200:]}")
            r = encode_part(cut, part, tmp, fmt, size, title, vcodec, abitrate, with_text=False)
        if r.returncode != 0:
            raise RuntimeError(f"'{cut['src'].name}' 자르기 실패: {r.stderr[-400:]}")
        parts.append(part)
    lst = tmp / f"{label}_list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    r = run_ffmpeg(["-y", "-f", "concat", "-safe", "0", "-i", lst.name, "-c", "copy", "-movflags", "+faststart",
                    str(out)], cwd=tmp)
    if r.returncode != 0:
        raise RuntimeError(f"컷 이어붙이기 실패: {r.stderr[-400:]}")


def collect_cuts(c: httpx.Client, job: dict, tmp: Path) -> tuple[list[dict], list[str]]:
    files = scan_sources()
    cuts, missing = [], []
    for clip in job.get("clips") or []:
        src = resolve_clip(clip["file"], files, c, tmp)
        if not src:
            missing.append(clip["file"])
            continue
        info = probe(src)
        start = to_seconds(clip.get("start"))
        end = to_seconds(clip.get("end")) if clip.get("end") else 0.0
        if info["duration"] and start >= info["duration"]:
            missing.append(f"{clip['file']} (시작 {clip.get('start')} 이 영상 길이보다 김)")
            continue
        if end <= start:
            end = start + 10
        if info["duration"]:
            end = min(end, info["duration"])
        dur = min(end - start, MAX_CLIP_SECONDS)
        if dur < 0.3:
            missing.append(f"{clip['file']} (구간이 너무 짧음)")
            continue
        cuts.append({"src": src, "info": info, "start": start, "dur": dur, "zoom": bool(clip.get("zoom")),
                     "caption": str(clip.get("caption") or "").strip()})
    if not cuts:
        raise RuntimeError("편집이가 고른 소스 파일을 이 PC에서 하나도 찾지 못했습니다.\n"
                           + "\n".join(f"- {m}" for m in missing[:20])
                           + f"\n\n찾아본 폴더: {'; '.join(str(d) for d in SOURCE_DIRS) or '(SOURCE_DIRS 비어 있음)'}")
    return cuts, missing


def preview_codec(kbps: int) -> list[str]:
    return ["-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{kbps}k",
            "-maxrate", f"{int(kbps * 1.5)}k", "-bufsize", f"{kbps * 2}k"]


def process(c: httpx.Client, job: dict) -> None:
    jid = job["id"]
    out_dir = OUTPUT_DIR / jid
    out_dir.mkdir(parents=True, exist_ok=True)
    fmt = job_format(job)
    with tempfile.TemporaryDirectory(prefix="myocat_") as t:
        tmp = Path(t)
        cuts, missing = collect_cuts(c, job, tmp)
        total = sum(cut["dur"] for cut in cuts)
        budget_kbit = MAX_UPLOAD_MB * 1024 * 8 * 0.92
        kbps = int(max(250, min(1500, budget_kbit / max(total, 1) - 96)))
        title = job.get("title") or "묘캣 편집 미리보기"
        preview = out_dir / f"{jid}_preview.mp4"
        size = frame_size(fmt, PREVIEW_HEIGHT)
        log(f"[{jid}] 컷 {len(cuts)}개, 총 {total:.0f}초 → 미리보기 {size[0]}x{size[1]} {kbps}kbps")
        build_video(cuts, preview, tmp, fmt, size, title, preview_codec(kbps), "96k", "pv")
        if preview.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
            log(f"[{jid}] 용량 초과 → 화질을 낮춰 다시 만듭니다")
            build_video(cuts, preview, tmp, fmt, size, title, preview_codec(max(150, kbps // 2)), "96k", "pv")
        if preview.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
            raise RuntimeError(f"미리보기가 {MAX_UPLOAD_MB:.0f}MB 를 넘습니다. 컷을 줄이도록 편집이에게 다시 지시해 주세요.")

    xml_path = out_dir / f"{jid}_premiere.xml"
    xml_path.write_text(premiere_xml(title, cuts), encoding="utf-8")
    srt_lines, pos = [], 0.0
    for cut in cuts:
        if cut["caption"]:
            srt_lines.append(f"{len(srt_lines) + 1}\n{srt_time(pos)} --> {srt_time(pos + cut['dur'])}\n{cut['caption']}\n")
        pos += cut["dur"]
    srt_path = out_dir / f"{jid}_captions.srt"
    srt_path.write_text("\n".join(srt_lines) or "1\n00:00:00,000 --> 00:00:01,000\n(자막 없음)\n", encoding="utf-8")

    uploaded = []
    for path, mime in ((preview, "video/mp4"), (xml_path, "application/xml"), (srt_path, "text/plain")):
        with path.open("rb") as f:
            res = api(c, "POST", f"/api/worker/jobs/{jid}/files", files={"file": (path.name, f, mime)})
        uploaded.append(res["file"])
        log(f"[{jid}] 업로드 완료: {path.name} ({path.stat().st_size // 1024} KB)")

    note = (f"PC({WORKER_NAME})에서 컷 {len(cuts)}개, 총 {total:.0f}초 미리보기를 만들었습니다.\n"
            f"- 미리보기: {PREVIEW_HEIGHT}p 저용량 (폰 재생용)\n"
            f"- 본편집: PC의 {out_dir} 폴더에 있는 _premiere.xml 을 Premiere 에서 '가져오기' 하면 원본 화질로 같은 컷이 잡힙니다")
    if missing:
        note += "\n\n찾지 못한 소스(건너뜀):\n" + "\n".join(f"- {m}" for m in missing[:20])
    api(c, "POST", f"/api/worker/jobs/{jid}/complete", json={"files": uploaded, "note": note})
    log(f"[{jid}] 상태 → 컨펌 대기")


# ---------------------------------------------------------------------------
# 프리미어 편집: 이 PC의 Claude Code 를 무인으로 실행해 Premiere 로 직접 편집 (편집실\CLAUDE.md 규칙)
# ---------------------------------------------------------------------------
def find_claude() -> str | None:
    cand = CLAUDE_CMD or "claude"
    if Path(cand).is_file():
        return cand
    return shutil.which(cand) or shutil.which("claude.cmd")


def write_brief(job: dict, job_dir: Path) -> Path:
    plan = (job.get("result") or {}).get("plan") or {}
    lines = [f"# 편집 지시서 — 작업 {job['id']}", "",
             f"작업 폴더 (여기에 progress.txt, result.json, preview.mp4, final\\ 을 만든다): {job_dir}", "",
             "## 묘캣님 지시", job.get("command") or "", ""]
    brief = (plan.get("brief") or "").strip()
    if brief and brief != (job.get("command") or "").strip():
        lines += ["## 편집이(서버)가 정리한 내용", brief, ""]
    lines += ["## 소스 폴더", *[f"- {d}" for d in SOURCE_DIRS], ""]
    if MUSIC_DIR:
        lines += [f"## 배경음악 폴더\n- {MUSIC_DIR}", ""]
    if plan.get("reviseOf"):
        prev = plan.get("prevResult") or {}
        lines += ["## 수정 작업 (묘캣님이 미리보기를 반려함)",
                  f"반려 사유: {plan.get('feedback') or '(사유 없음)'}",
                  f"이전 프로젝트: {prev.get('project') or '(모름)'}",
                  f"이전 시퀀스: {', '.join(prev.get('sequences') or []) or '(모름)'}",
                  f"이전 완성본: {prev.get('final') or '(모름)'}",
                  f"이전 요약: {prev.get('summary') or ''}",
                  "→ 이전 프로젝트를 열고 시퀀스를 _v2 로 복제해 반려 사유만 고쳐라. 처음부터 다시 만들지 마라.", ""]
    path = job_dir / "brief.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def make_phone_preview(src: Path, out: Path) -> bool:
    """완성본에서 폰 확인용 저용량 사본(720p, MAX_UPLOAD_MB 이하)을 만든다."""
    info = probe(src)
    total = max(1.0, info["duration"])
    kbps = int(max(300, min(4000, MAX_UPLOAD_MB * 1024 * 8 * 0.9 / total - 128)))
    vf = "scale=-2:720" if info["width"] >= info["height"] else "scale=720:-2"
    r = run_ffmpeg(["-y", "-i", str(src), "-vf", vf + ",format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
                    "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.4)}k", "-bufsize", f"{kbps * 2}k",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)])
    return r.returncode == 0 and out.exists() and out.stat().st_size <= MAX_UPLOAD_MB * 1024 * 1024


def premiere_job(c: httpx.Client, job: dict) -> None:
    jid = job["id"]
    claude = find_claude()
    if not claude:
        raise RuntimeError("이 PC에서 Claude Code(claude 명령)를 찾지 못했습니다. worker\\.env 의 CLAUDE_CMD 를 확인하세요.")
    job_dir = PREMIERE_ROOM / "작업" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    brief = write_brief(job, job_dir)
    progress, result_file, out_log = job_dir / "progress.txt", job_dir / "result.json", job_dir / "claude_output.txt"
    for p in (progress, result_file):
        if p.exists():
            p.unlink()
    prompt = (f"묘캣님의 새 프리미어 편집 작업이다. 이 폴더의 CLAUDE.md 규칙을 따르고, 지시서 {brief} 를 먼저 읽어라. "
              f"진행 상황은 {progress} 에 한 줄씩, 끝나면 {result_file} 를 써라. 질문하지 말고 끝까지 진행해라.")
    cmd = [claude, "-p", "--permission-mode", "acceptEdits",
           "--allowedTools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "mcp__premiere-pro",
           "--add-dir", *[str(d) for d in PREMIERE_DIRS]]
    for attempt in range(1, 4):
        log(f"[{jid}] Claude Code 로 프리미어 편집 시작 ({attempt}번째, 최대 {PREMIERE_TIMEOUT_MIN}분): {job.get('command', '')[:60]}")
        api(c, "POST", f"/api/worker/jobs/{jid}/progress",
            json={"text": "PC에서 Claude Code 를 실행했습니다. Premiere 를 켜고 편집 기준을 읽는 중…"})
        proc = run_claude_once(c, jid, cmd, prompt, progress, out_log)
        if result_file.exists():
            break
        tail = out_log.read_text(encoding="utf-8", errors="replace")[-1500:]
        wait = usage_limit_wait(tail)
        if wait is None or attempt == 3:
            break
        # Claude 사용량 한도 → 풀릴 때까지 기다렸다가 자동으로 다시 시작
        until = datetime.now() + timedelta(seconds=wait)
        msg = f"Claude 사용량 한도에 걸렸습니다. {until:%H:%M} 쯤 한도가 풀리면 자동으로 다시 시작합니다."
        log(f"[{jid}] {msg}")
        api(c, "POST", f"/api/worker/jobs/{jid}/progress", json={"text": msg})
        while wait > 0:
            nap = min(wait, 1800)
            time.sleep(nap)
            wait -= nap
            if wait > 0:   # 30분마다 살아 있음을 알림 (오래 멈춘 작업으로 보지 않게)
                api(c, "POST", f"/api/worker/jobs/{jid}/progress", json={"text": f"사용량 한도 대기 중… {until:%H:%M} 에 다시 시작"})
    tail = out_log.read_text(encoding="utf-8", errors="replace")[-1500:]
    finish_premiere(c, job, job_dir, result_file, tail, proc.returncode)


def usage_limit_wait(output: str) -> int | None:
    """Claude 출력에 '…limit · resets 3:10am' 이 있으면 풀릴 때까지 남은 초(+3분)를 돌려준다."""
    if "limit" not in output.lower():
        return None
    m = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*([ap]m)", output, re.I)
    if not m:
        return 3600 if re.search(r"hit your .*limit", output, re.I) else None
    h, mi, ap = int(m.group(1)) % 12, int(m.group(2) or 0), m.group(3).lower()
    h += 12 if ap == "pm" else 0
    now = datetime.now()
    target = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if target <= now:   # 이미 지난 시각이면 한도가 풀린 것 → 잠깐만 기다린다 (한참 전이면 다음 날 그 시각)
        target = now if now - target < timedelta(hours=12) else target + timedelta(days=1)
    return min(int((target - now).total_seconds()) + 180, 6 * 3600)


def run_claude_once(c: httpx.Client, jid: str, cmd: list[str], prompt: str, progress: Path,
                    out_log: Path) -> subprocess.Popen:
    with out_log.open("w", encoding="utf-8", errors="replace") as out:
        proc = subprocess.Popen(cmd, cwd=str(PREMIERE_ROOM), stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT,
                                creationflags=NO_WINDOW)
        proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.close()
        sent, started = 0, time.time()
        while proc.poll() is None:
            time.sleep(20)
            try:
                lines = [l.strip() for l in progress.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
            except OSError:
                lines = []
            if len(lines) > sent:
                try:
                    api(c, "POST", f"/api/worker/jobs/{jid}/progress", json={"text": "\n".join(lines[sent:])[-1500:]})
                    sent = len(lines)
                    log(f"[{jid}] 진행: {lines[-1][:80]}")
                except Exception as e:
                    log(f"[{jid}] 진행 보고 실패: {e}")
            if time.time() - started > PREMIERE_TIMEOUT_MIN * 60:
                proc.kill()
                raise RuntimeError(f"프리미어 편집이 {PREMIERE_TIMEOUT_MIN}분을 넘겨 멈췄습니다. PC에서 Premiere 상태를 확인해 주세요.")
    return proc


def finish_premiere(c: httpx.Client, job: dict, job_dir: Path, result_file: Path, tail: str, code: int | None) -> None:
    jid = job["id"]
    try:
        res = json.loads(result_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise RuntimeError(f"Claude Code 가 result.json 을 남기지 않고 끝났습니다 (종료 코드 {code}).\n{tail}")
    if not res.get("ok"):
        raise RuntimeError(f"프리미어 편집을 끝내지 못했습니다.\n{res.get('summary') or tail}")
    # 폰 확인용 미리보기
    uploaded = []
    pv = Path(str(res.get("preview") or ""))
    if not (pv.is_file() and pv.stat().st_size <= MAX_UPLOAD_MB * 1024 * 1024):
        final = Path(str(res.get("final") or ""))
        if final.is_dir():
            vids = sorted(final.glob("*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
            final = vids[0] if vids else final
        pv = job_dir / "preview_auto.mp4"
        if not (final.is_file() and make_phone_preview(final, pv)):
            pv = None
    if pv:
        uploaded.append(upload_file(c, jid, pv, "video/mp4"))
    summary = str(res.get("summary") or "")
    note = (f"PC({WORKER_NAME})의 Claude Code 가 Premiere 로 편집했습니다.\n\n{summary}\n\n"
            f"- 프로젝트: {res.get('project') or '-'}\n- 완성본: {res.get('final') or '-'}"
            + ("" if uploaded else "\n- (폰용 미리보기를 만들지 못했습니다. PC에서 완성본을 확인해 주세요.)"))
    info = {k: res.get(k) for k in ("project", "sequences", "final", "summary", "title")}
    info["localDir"] = str(job_dir)
    api(c, "POST", f"/api/worker/jobs/{jid}/complete", json={"files": uploaded, "note": note, "premiere": info})
    log(f"[{jid}] 프리미어 편집 완료 → 컨펌 대기")


def upload_file(c: httpx.Client, jid: str, path: Path, mime: str) -> dict:
    with path.open("rb") as f:
        return api(c, "POST", f"/api/worker/jobs/{jid}/files", files={"file": (path.name, f, mime)})["file"]


# ---------------------------------------------------------------------------
# 장면 분석: 소리(함성·해설)가 크게 튀는 순간을 찾고, 그 순간의 화면 3장을 캡처
# ---------------------------------------------------------------------------
def hms(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def loudness_curve(src: Path) -> list[tuple[float, float]]:
    """0.5초마다 소리 크기(dB)를 잰다. 소리가 없으면 빈 목록."""
    r = run_ffmpeg(["-i", str(src), "-vn", "-ac", "1", "-af",
                    "aresample=8000,asetnsamples=n=4000,astats=metadata=1:reset=1,"
                    "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"])
    curve, t = [], None
    for line in r.stdout.splitlines():
        m = re.search(r"pts_time:([\d.]+)", line)
        if m:
            t = float(m.group(1))
            continue
        m = re.search(r"RMS_level=(-?[\d.]+|-inf|inf|nan)", line)
        if m and t is not None:
            try:
                v = float(m.group(1))
            except ValueError:
                v = -90.0
            curve.append((t, v if v > -90 else -90.0))
            t = None
    return curve


def gameplay_map(src: Path) -> list[tuple[float, bool]]:
    """키프레임만 빠르게 훑어 '경기 화면(초록 잔디가 화면의 35% 이상)'인지 표시한다. [(시간, 경기중?)]"""
    w, h = 32, 18
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-skip_frame", "nokey", "-i", str(src), "-an",
           "-vf", f"scale={w}:{h},showinfo", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    r = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
    if r.returncode != 0:   # 예전 ffmpeg 은 -fps_mode 대신 -vsync
        cmd[cmd.index("-fps_mode")] = "-vsync"
        r = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
    times = [float(m) for m in re.findall(rb"pts_time:\s*([\d.]+)", r.stderr)]
    data, size = r.stdout, w * h * 3
    out = []
    for i in range(min(len(times), len(data) // size)):
        px = data[i * size:(i + 1) * size]
        green = sum(1 for k in range(0, size, 3)
                    if px[k + 1] > 50 and px[k + 1] > px[k] * 1.15 and px[k + 1] > px[k + 2] * 1.15)
        out.append((times[i], green / (w * h) >= 0.35))
    return out


def game_ratio(gmap: list[tuple[float, bool]], a: float, b: float) -> float:
    inside = [g for t, g in gmap if a <= t <= b]
    return sum(inside) / len(inside) if inside else 0.0


def find_peaks(curve: list[tuple[float, float]], count: int, min_gap: float = 25.0,
               allowed=None) -> list[tuple[float, float]]:
    """주변(앞뒤 1분)보다 소리가 확 커진 순간을 점수 순으로 고른다. (시간, 점수)
    allowed(t) 가 주어지면 그 조건(예: 경기 화면)을 만족하는 순간만."""
    if len(curve) < 10:
        return []
    vals = [v for _, v in curve]
    smooth = [sum(vals[max(0, i - 2):i + 3]) / len(vals[max(0, i - 2):i + 3]) for i in range(len(vals))]
    half = 60   # 0.5초 x 60 = 앞뒤 30초
    scored = []
    for i in range(0, len(smooth), 2):
        window = sorted(smooth[max(0, i - half):i + half + 1])
        base = window[len(window) // 2]
        if allowed is None or allowed(curve[i][0]):
            scored.append((smooth[i] - base, curve[i][0]))
    scored.sort(reverse=True)
    strong = [s for s in scored if s[0] >= 3]   # 주변보다 3dB 이상 커진 순간만 (없으면 상위 그대로)
    if len(strong) >= 2:
        scored = strong
    picked: list[tuple[float, float]] = []
    for score, t in scored:
        if all(abs(t - p) >= min_gap for p, _ in picked):
            picked.append((t, round(score, 1)))
        if len(picked) >= count:
            break
    return sorted(picked)


def capture_strip(src: Path, t: float, out: Path) -> bool:
    """정점 6초 전·3초 전·정점 화면 3장을 가로로 이어 붙인 JPG 한 장."""
    start = max(0.0, t - 6)
    r = run_ffmpeg(["-y", "-ss", f"{start:.2f}", "-t", "9", "-i", str(src), "-an",
                    "-vf", "fps=1/3,scale=360:-2,tile=3x1", "-frames:v", "1", "-q:v", "5", str(out)])
    if r.returncode != 0 or not out.exists():   # 짧은 영상 등: 정점 한 장만
        r = run_ffmpeg(["-y", "-ss", f"{t:.2f}", "-i", str(src), "-an", "-vf", "scale=480:-2",
                        "-frames:v", "1", "-q:v", "5", str(out)])
    return r.returncode == 0 and out.exists() and out.stat().st_size > 0


def coarse_picks(gmap: list[tuple[float, bool]], max_sheets: int, every: float = 40.0) -> list[float]:
    """경기 화면 중에서 약 40초마다 한 시각씩 고른다 (시트 max_sheets 장 = 16칸씩 이내)."""
    game_t = [t for t, g in gmap if g] or [t for t, _ in gmap]
    picks: list[float] = []
    for t in game_t:
        if not picks or t - picks[-1] >= every:
            picks.append(t)
    limit = max_sheets * 16
    if len(picks) > limit:   # 너무 많으면 고르게 솎아 낸다
        picks = [picks[int(i * len(picks) / limit)] for i in range(limit)]
    return picks


def timeline_sheets(src: Path, picks: list[float], tmp: Path, tag: str) -> list[tuple[Path, str]]:
    """주어진 시각들의 화면을 4x4 로 모은 '타임라인 시트'. 칸마다 왼쪽 위에 영상 속 시각,
    아래에 스코어판(경기 시간·스코어) 확대 띠. 편집이가 골 시점을 직접 찾는 용도. [(이미지, '시작~끝')]"""
    font = f":fontfile='{ff_path(Path(CAPTION_FONT))}'" if Path(CAPTION_FONT).is_file() else ""
    frames = []
    for i, t in enumerate(picks):
        f = tmp / f"{tag}_f{i:03d}.jpg"
        label = hms(t).replace(":", "\\:")
        sx, sy, sw, sh = SCOREBOARD_CROP
        # 위: 화면 전체(320x180) + 영상 시각 / 아래: 왼쪽 위 스코어판(경기 시간·스코어)을 확대한 띠
        graph = (f"split[a][b];[a]scale=320:180,drawtext=text='{label}'{font}:fontsize=22:fontcolor=yellow"
                 f":box=1:boxcolor=black@0.7:x=4:y=4[top];"
                 f"[b]crop=iw*{sw}:ih*{sh}:iw*{sx}:ih*{sy},scale=320:-2,pad=320:ceil(ih/2)*2[sb];[top][sb]vstack")
        r = run_ffmpeg(["-y", "-ss", f"{t:.2f}", "-i", str(src), "-an", "-frames:v", "1", "-q:v", "6",
                        "-filter_complex", graph, str(f)])
        if r.returncode == 0 and f.exists():
            frames.append((f, t))
    sheets = []
    for s in range(0, len(frames), 16):
        group = frames[s:s + 16]
        lst = tmp / f"{tag}_s{s // 16}.txt"
        lst.write_text("".join(f"file '{p.name}'\nduration 1\n" for p, _ in group), encoding="utf-8")
        out = tmp / f"{tag}_sheet{s // 16}.jpg"
        r = run_ffmpeg(["-y", "-f", "concat", "-safe", "0", "-i", lst.name, "-vf", "tile=4x4:padding=4",
                        "-frames:v", "1", "-q:v", "5", str(out)], cwd=tmp)
        if r.returncode == 0 and out.exists():
            sheets.append((out, f"{hms(group[0][1])}~{hms(group[-1][1])}"))
    return sheets


def refine_job(c: httpx.Client, job: dict, windows: list[dict]) -> None:
    """2단계: 편집이가 '이 구간에 골이 있다'고 한 구간만 2~3초 간격으로 다시 찍어 보낸다."""
    jid = job["id"]
    files = scan_sources()
    moments, durations, missing = [], {}, []
    with tempfile.TemporaryDirectory(prefix="myocat_rf_") as t:
        tmp = Path(t)
        for k, w in enumerate(windows[:6]):
            src = resolve_clip(str(w.get("file") or ""), files, c, tmp)
            if not src:
                missing.append(str(w.get("file")))
                continue
            a, b = to_seconds(w.get("from")), to_seconds(w.get("to"))
            if b <= a:
                b = a + 40
            b = min(b, a + 90)                     # 한 구간은 최대 90초
            step = max(2.0, (b - a) / 15)
            picks = [a + i * step for i in range(16) if a + i * step <= b]
            log(f"[{jid}] 구간 정밀 확인: {src.name} {hms(a)}~{hms(b)} ({step:.1f}초 간격)")
            durations[str(w.get("file"))] = hms(probe(src)["duration"])
            for sheet, span in timeline_sheets(src, picks, tmp, f"rf{k}"):
                url = upload_file(c, jid, sheet, "image/jpeg")["url"]
                moments.append({"file": str(w.get("file")), "time": span, "score": 0, "image": url, "kind": "sheet"})
    note = f"PC({WORKER_NAME})에서 구간 {len(moments)}개를 촘촘하게 다시 찍었습니다."
    if missing:
        note += "\n찾지 못한 파일: " + ", ".join(missing)
    api(c, "POST", f"/api/worker/jobs/{jid}/analysis", json={"moments": moments, "durations": durations, "note": note})
    log(f"[{jid}] 정밀 시트 {len(moments)}장 전송 → 편집이가 컷을 고릅니다")


def analyze_job(c: httpx.Client, job: dict) -> None:
    jid = job["id"]
    plan = (job.get("result") or {}).get("plan") or {}
    if plan.get("refine"):
        refine_job(c, job, plan["refine"])
        return
    names = plan.get("analyze") or [cl["file"] for cl in job.get("clips") or []]
    files = scan_sources()
    moments, durations, missing = [], {}, []
    with tempfile.TemporaryDirectory(prefix="myocat_an_") as t:
        tmp = Path(t)
        targets = []
        for name in names[:3]:
            src = resolve_clip(name, files, c, tmp)
            if src and src.suffix.lower() in VIDEO_EXT:
                targets.append((name, src))
            else:
                missing.append(name)
        n = max(1, len(targets))
        per_file = max(2, 4 // n)          # 소리 정점 캡처 (파일당)
        sheets_per_file = max(2, 9 // n)   # 타임라인 시트 (파일당, 1장 = 16칸)
        for name, src in targets:
            info = probe(src)
            durations[name] = hms(info["duration"])
            log(f"[{jid}] 경기 화면 찾기: {src.name} ({durations[name]})")
            gmap = gameplay_map(src)
            game_share = sum(g for _, g in gmap) / len(gmap) if gmap else 0.0
            # 경기 화면이 조금이라도 있으면, 정점 8초 전~1초 후가 절반 이상 경기 화면인 순간만 고른다
            allowed = (lambda t, gm=gmap: game_ratio(gm, t - 8, t + 1) >= 0.5) if game_share >= 0.03 else None
            log(f"[{jid}] 경기 화면 비율 {game_share:.0%} → 소리 분석")
            peaks = find_peaks(loudness_curve(src), per_file, allowed=allowed) if info["audio"] else []
            if not peaks:   # 소리가 없거나 못 찾으면 경기 화면(없으면 전체)을 고르게 나눠서 캡처
                game_t = [t for t, g in gmap if g] if allowed else []
                if game_t:
                    step = max(1, len(game_t) // (per_file + 1))
                    peaks = [(game_t[k * step], 0.0) for k in range(1, per_file + 1) if k * step < len(game_t)]
                else:
                    step = info["duration"] / (per_file + 1) if info["duration"] else 0
                    peaks = [(step * (k + 1), 0.0) for k in range(per_file)] if step else []
            for k, (sec, score) in enumerate(peaks):
                img = tmp / f"scene_{len(moments):02d}.jpg"
                url = ""
                if capture_strip(src, sec, img):
                    url = upload_file(c, jid, img, "image/jpeg")["url"]
                moments.append({"file": name, "time": hms(sec), "score": score, "image": url, "kind": "peak"})
            if gmap:
                log(f"[{jid}] 타임라인 시트 만들기: {src.name}")
                picks = coarse_picks(gmap, sheets_per_file)
                for sheet, span in timeline_sheets(src, picks, tmp, f"tl{len(moments)}"):
                    url = upload_file(c, jid, sheet, "image/jpeg")["url"]
                    moments.append({"file": name, "time": span, "score": 0, "image": url, "kind": "sheet"})
    note = f"PC({WORKER_NAME})에서 파일 {len(durations)}개를 분석해 장면 후보 {len(moments)}개를 찾았습니다."
    if missing:
        note += "\n찾지 못한 파일: " + ", ".join(missing)
    if not moments:
        note = ("분석할 영상을 이 PC에서 찾지 못했습니다: " + ", ".join(missing or names)
                + f"\n찾아본 폴더: {'; '.join(str(d) for d in SOURCE_DIRS) or '(SOURCE_DIRS 비어 있음)'}")
    api(c, "POST", f"/api/worker/jobs/{jid}/analysis", json={"moments": moments, "durations": durations, "note": note})
    log(f"[{jid}] 장면 후보 {len(moments)}개 전송 → 편집이가 컷을 고릅니다")


# ---------------------------------------------------------------------------
# 완성본: 1080p (쇼츠 1080x1920 / 가로 1920x1080), 자막·제목·줌·배경음악
# ---------------------------------------------------------------------------
def music_files() -> list[Path]:
    if not MUSIC_DIR or not MUSIC_DIR.is_dir():
        return []
    return sorted(p for p in MUSIC_DIR.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT)


def pick_music(choice: str) -> Path | None:
    choice = (choice or "auto").strip()
    if choice.lower() in ("none", "없음", "off", "false", ""):
        return None
    songs = music_files()
    if not songs:
        return None
    want = Path(choice.replace("\\", "/")).name.lower()
    for p in songs:
        if p.name.lower() == want or p.stem.lower() == Path(want).stem:
            return p
    return random.choice(songs)


def add_music(video: Path, song: Path, out: Path, total: float) -> bool:
    fade_at = max(0.0, total - 2.5)
    base = ["-y", "-i", str(video), "-stream_loop", "-1", "-i", str(song)]
    tail = ["-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-t", f"{total:.3f}", "-movflags", "+faststart", str(out)]
    graph = (f"[1:a]aresample=48000,volume={MUSIC_VOLUME},afade=t=in:d=1,afade=t=out:st={fade_at:.2f}:d=2.5[m];"
             "[0:a][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]")
    r = run_ffmpeg([*base, "-filter_complex", graph, *tail])
    if r.returncode != 0:   # 예전 ffmpeg 은 normalize 옵션이 없다
        r = run_ffmpeg([*base, "-filter_complex", graph.replace(":normalize=0", ""), *tail])
    return r.returncode == 0


def render_final(c: httpx.Client, job: dict) -> None:
    jid = job["id"]
    out_dir = OUTPUT_DIR / jid
    out_dir.mkdir(parents=True, exist_ok=True)
    fmt = job_format(job)
    plan = (job.get("result") or {}).get("plan") or {}
    title = job.get("title") or "묘캣"
    final = out_dir / f"{jid}_final_{'shorts' if fmt == 'shorts' else '1080p'}.mp4"
    with tempfile.TemporaryDirectory(prefix="myocat_fin_") as t:
        tmp = Path(t)
        cuts, missing = collect_cuts(c, job, tmp)
        total = sum(cut["dur"] for cut in cuts)
        size = frame_size(fmt, 1080)
        log(f"[{jid}] 완성본 {size[0]}x{size[1]}, 컷 {len(cuts)}개, 총 {total:.0f}초")
        joined = tmp / "joined.mp4"
        build_video(cuts, joined, tmp, fmt, size, title,
                    ["-c:v", "libx264", "-preset", "medium", "-crf", str(FINAL_CRF)], "192k", "fin")
        song = pick_music(str(plan.get("bgm") or "auto"))
        if song and add_music(joined, song, final, total):
            music_note = f"배경음악: {song.name}"
        else:
            shutil.copyfile(joined, final)
            music_note = "배경음악: 없음" + (" (넣기 실패)" if song else
                                          "" if MUSIC_DIR and music_files() else " (worker\\.env 의 MUSIC_DIR 에 음악 폴더를 지정하면 자동으로 넣습니다)")
        # 폰에서 볼 수 있게 올리기 (Supabase 무료는 파일당 50MB → 넘으면 용량에 맞춘 사본)
        limit = MAX_UPLOAD_MB * 1024 * 1024
        share = final
        if final.stat().st_size > limit:
            kbps = int(MAX_UPLOAD_MB * 1024 * 8 * 0.92 / max(total, 1) - 192)
            share = tmp / f"{jid}_final_share.mp4"
            if kbps >= 1200:
                r = run_ffmpeg(["-y", "-i", str(final), "-c:v", "libx264", "-preset", "medium", "-b:v", f"{kbps}k",
                                "-maxrate", f"{int(kbps * 1.3)}k", "-bufsize", f"{kbps * 2}k",
                                "-c:a", "copy", "-movflags", "+faststart", str(share)])
                if r.returncode != 0 or share.stat().st_size > limit:
                    share = None
            else:
                share = None
        uploaded = []
        if share:
            uploaded.append(upload_file(c, jid, share, "video/mp4"))
    zoom_n = sum(1 for cut in cuts if cut.get("zoom"))
    note = (f"PC({WORKER_NAME})에서 {'쇼츠(1080x1920)' if fmt == 'shorts' else '가로 1080p'} 완성본을 만들었습니다.\n"
            f"- 길이 {total:.0f}초, 컷 {len(cuts)}개 (줌 {zoom_n}개), 자막 포함\n- {music_note}\n"
            f"- 원본 파일: PC의 {final}")
    if not uploaded:
        note += "\n- 용량이 커서 폰용 사본은 올리지 않았습니다. PC에서 위 파일을 확인하세요."
    if missing:
        note += "\n\n찾지 못한 소스(건너뜀):\n" + "\n".join(f"- {m}" for m in missing[:20])
    api(c, "POST", f"/api/worker/jobs/{jid}/complete", json={"files": uploaded, "note": note, "localPath": str(final)})
    log(f"[{jid}] 완성본 완료: {final} ({final.stat().st_size // 1024 // 1024} MB)")


# ---------------------------------------------------------------------------
# 메인 루프
# ---------------------------------------------------------------------------
def main() -> None:
    global FFMPEG
    if not PIN:
        raise SystemExit("worker\\.env 에 MYOCAT_PIN 이 없습니다. 서버와 같은 PIN 을 넣어 주세요.")
    if "--retry" in sys.argv:   # python editor_worker.py --retry <작업번호> : 실패한 편집 다시 시작
        jid = sys.argv[sys.argv.index("--retry") + 1]
        with client() as c:
            res = api(c, "POST", f"/api/worker/jobs/{jid}/retry")
        log(f"[{jid}] 다시 시작 요청 완료 → {res.get('status')}")
        return
    FFMPEG = find_ffmpeg()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    log(f"편집이 워커 시작 — 서버 {SERVER_URL}, {POLL_SECONDS}초마다 확인, 소스 폴더 {len(SOURCE_DIRS)}개")
    once = "--once" in sys.argv
    last_sources = 0.0
    with client() as c:
        while True:
            try:
                if time.time() - last_sources > 600:   # 10분마다 소스 파일 이름 목록 갱신
                    n = send_sources(c)
                    log(f"소스 파일 이름 {n}개를 서버에 알렸습니다")
                    last_sources = time.time()
                jobs = api(c, "GET", "/api/worker/jobs",
                           params={"status": "PREMIERE_PENDING,ANALYZE_PENDING,EDIT_PENDING,RENDER_PENDING"}).get("jobs", [])
                for job in jobs:
                    try:
                        job = api(c, "POST", f"/api/worker/jobs/{job['id']}/claim").get("job") or job
                    except RuntimeError as e:
                        log(f"[{job['id']}] 가져오지 못함: {e}")
                        continue
                    step = {"PREMIERE_EDITING": ("프리미어 편집", premiere_job),
                            "ANALYZING": ("장면 분석", analyze_job), "EDITING": ("미리보기 편집", process),
                            "RENDERING": ("완성본 렌더링", render_final)}.get(job.get("status"), ("미리보기 편집", process))
                    log(f"[{job['id']}] {step[0]} 시작: {job.get('title') or job.get('command', '')[:40]}")
                    try:
                        step[1](c, job)
                    except Exception as e:
                        log(f"[{job['id']}] 실패: {e}\n{traceback.format_exc()}")
                        try:
                            api(c, "POST", f"/api/worker/jobs/{job['id']}/fail", json={"error": str(e)[:1500]})
                        except Exception as e2:
                            log(f"실패 보고도 못 함: {e2}")
            except SystemExit:
                raise
            except httpx.HTTPError as e:
                log(f"서버 연결 실패 (잠시 후 다시 시도): {e.__class__.__name__}")
            except Exception as e:
                log(f"오류: {e}")
            if once:
                break
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code and not isinstance(e.code, int):
            log(str(e.code))
        raise
