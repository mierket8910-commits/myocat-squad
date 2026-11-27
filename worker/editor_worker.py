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
from datetime import datetime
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


def find_peaks(curve: list[tuple[float, float]], count: int, min_gap: float = 25.0) -> list[tuple[float, float]]:
    """주변(앞뒤 1분)보다 소리가 확 커진 순간을 점수 순으로 고른다. (시간, 점수)"""
    if len(curve) < 10:
        return []
    vals = [v for _, v in curve]
    smooth = [sum(vals[max(0, i - 2):i + 3]) / len(vals[max(0, i - 2):i + 3]) for i in range(len(vals))]
    half = 60   # 0.5초 x 60 = 앞뒤 30초
    scored = []
    for i in range(0, len(smooth), 2):
        window = sorted(smooth[max(0, i - half):i + half + 1])
        base = window[len(window) // 2]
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


def analyze_job(c: httpx.Client, job: dict) -> None:
    jid = job["id"]
    plan = (job.get("result") or {}).get("plan") or {}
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
        per_file = max(3, 12 // max(1, len(targets)))
        for name, src in targets:
            info = probe(src)
            durations[name] = hms(info["duration"])
            log(f"[{jid}] 소리 분석: {src.name} ({durations[name]})")
            peaks = find_peaks(loudness_curve(src), per_file) if info["audio"] else []
            if not peaks:   # 소리가 없으면 고르게 나눠서 캡처
                step = info["duration"] / (per_file + 1) if info["duration"] else 0
                peaks = [(step * (k + 1), 0.0) for k in range(per_file)] if step else []
            for k, (sec, score) in enumerate(peaks):
                img = tmp / f"scene_{len(moments):02d}.jpg"
                url = ""
                if capture_strip(src, sec, img):
                    url = upload_file(c, jid, img, "image/jpeg")["url"]
                moments.append({"file": name, "time": hms(sec), "score": score, "image": url})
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
                           params={"status": "ANALYZE_PENDING,EDIT_PENDING,RENDER_PENDING"}).get("jobs", [])
                for job in jobs:
                    try:
                        job = api(c, "POST", f"/api/worker/jobs/{job['id']}/claim").get("job") or job
                    except RuntimeError as e:
                        log(f"[{job['id']}] 가져오지 못함: {e}")
                        continue
                    step = {"ANALYZING": ("장면 분석", analyze_job), "EDITING": ("미리보기 편집", process),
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
