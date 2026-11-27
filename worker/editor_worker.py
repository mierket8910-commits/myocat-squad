"""
묘캣 AI 스쿼드 — PC 편집이 워커 (Windows)

PC가 켜져 있는 동안 30초마다 클라우드 서버에 '편집 대기(EDIT_PENDING)' 작업이 있는지 확인하고,
있으면 내 PC의 녹화본·뮤팟 소스 폴더에서 편집이가 고른 구간을 잘라

  1) 저용량 미리보기 MP4 (폰에서 바로 재생, 자막 포함)
  2) Premiere Pro 용 XML (원본 화질 그대로 같은 컷이 타임라인에 잡힘)
  3) 자막 SRT

를 만들어 서버(→ Supabase Storage)에 올리고, 상태를 '컨펌 대기(CONFIRM_PENDING)'로 바꾼다.

원본 영상 파일은 밖으로 보내지 않는다. 서버에는 '파일 이름 목록'과 '완성된 미리보기'만 올라간다.
설정은 같은 폴더의 .env (.env.example 을 복사) 에 넣는다.
"""

from __future__ import annotations

import os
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
    api(c, "POST", "/api/worker/sources", json={"files": names})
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
# 미리보기 만들기
# ---------------------------------------------------------------------------
def encode_part(cut: dict, out: Path, kbps: int, tmp: Path, with_caption: bool) -> subprocess.CompletedProcess:
    vf = f"scale=-2:{PREVIEW_HEIGHT},fps=30,format=yuv420p"
    if with_caption and cut["caption"] and Path(CAPTION_FONT).is_file():
        cap_file = tmp / f"cap_{out.stem}.txt"
        cap_file.write_text(cut["caption"], encoding="utf-8")
        vf += (f",drawtext=fontfile='{ff_path(Path(CAPTION_FONT))}':textfile='{ff_path(cap_file)}'"
               ":fontcolor=white:fontsize=h/14:borderw=3:bordercolor=black:x=(w-text_w)/2:y=h-text_h-h/12")
    args = ["-y", "-ss", f"{cut['start']:.3f}", "-t", f"{cut['dur']:.3f}", "-i", str(cut["src"])]
    if cut["info"]["audio"]:
        amap = ["-map", "0:v:0", "-map", "0:a:0"]
    else:   # 소리가 없는 소스는 무음을 넣어 이어붙이기가 깨지지 않게 한다
        args += ["-f", "lavfi", "-t", f"{cut['dur']:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        amap = ["-map", "0:v:0", "-map", "1:a:0"]
    args += ["-vf", vf, *amap, "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{kbps}k",
             "-maxrate", f"{int(kbps * 1.5)}k", "-bufsize", f"{kbps * 2}k",
             "-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "2", "-movflags", "+faststart", str(out)]
    return run_ffmpeg(args, cwd=tmp)


def build_preview(cuts: list[dict], out: Path, tmp: Path, kbps: int) -> None:
    parts = []
    for i, cut in enumerate(cuts):
        part = tmp / f"part_{i:03d}.mp4"
        r = encode_part(cut, part, kbps, tmp, with_caption=True)
        if r.returncode != 0:
            log(f"자막 넣기 실패 → 자막 없이 다시 시도 ({cut['src'].name})")
            r = encode_part(cut, part, kbps, tmp, with_caption=False)
        if r.returncode != 0:
            raise RuntimeError(f"'{cut['src'].name}' 자르기 실패: {r.stderr[-400:]}")
        parts.append(part)
    lst = tmp / "list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    r = run_ffmpeg(["-y", "-f", "concat", "-safe", "0", "-i", lst.name, "-c", "copy", "-movflags", "+faststart",
                    str(out)], cwd=tmp)
    if r.returncode != 0:
        raise RuntimeError(f"컷 이어붙이기 실패: {r.stderr[-400:]}")


def process(c: httpx.Client, job: dict) -> None:
    jid = job["id"]
    out_dir = OUTPUT_DIR / jid
    out_dir.mkdir(parents=True, exist_ok=True)
    files = scan_sources()
    with tempfile.TemporaryDirectory(prefix="myocat_") as t:
        tmp = Path(t)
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
            cuts.append({"src": src, "info": info, "start": start, "dur": dur,
                         "caption": str(clip.get("caption") or "").strip()})
        if not cuts:
            raise RuntimeError("편집이가 고른 소스 파일을 이 PC에서 하나도 찾지 못했습니다.\n"
                               + "\n".join(f"- {m}" for m in missing[:20])
                               + f"\n\n찾아본 폴더: {'; '.join(str(d) for d in SOURCE_DIRS) or '(SOURCE_DIRS 비어 있음)'}")

        total = sum(cut["dur"] for cut in cuts)
        budget_kbit = MAX_UPLOAD_MB * 1024 * 8 * 0.92
        kbps = int(max(250, min(1500, budget_kbit / max(total, 1) - 96)))
        title = job.get("title") or "묘캣 편집 미리보기"
        preview = out_dir / f"{jid}_preview.mp4"
        log(f"[{jid}] 컷 {len(cuts)}개, 총 {total:.0f}초 → 미리보기 {PREVIEW_HEIGHT}p {kbps}kbps")
        build_preview(cuts, preview, tmp, kbps)
        if preview.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
            log(f"[{jid}] 용량 초과 → 화질을 낮춰 다시 만듭니다")
            build_preview(cuts, preview, tmp, max(150, kbps // 2))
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
                jobs = api(c, "GET", "/api/worker/jobs", params={"status": "EDIT_PENDING"}).get("jobs", [])
                for job in jobs:
                    try:
                        api(c, "POST", f"/api/worker/jobs/{job['id']}/claim")
                    except RuntimeError as e:
                        log(f"[{job['id']}] 가져오지 못함: {e}")
                        continue
                    log(f"[{job['id']}] 편집 시작: {job.get('title') or job.get('command', '')[:40]}")
                    try:
                        process(c, job)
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
