"""
묘캣 AI 스쿼드 — 저장소 계층

  - LocalStore    : 이 PC의 backend/data 폴더와 media 폴더에 저장 (지금까지 쓰던 방식)
  - SupabaseStore : Supabase(Postgres + Storage)에 저장 (Render 클라우드 배포용)

.env 에 SUPABASE_URL 과 SUPABASE_SERVICE_KEY 가 있으면 자동으로 SupabaseStore 를 쓴다.
서버는 모든 데이터를 메모리에 들고 있고, 바뀔 때마다 여기로 '기록'만 한다.
(서버 한 대만 돌리는 구조이므로 이 방식이 가장 단순하고 빠르다.)
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

KST = timezone(timedelta(hours=9))

MEDIA_TYPES = {
    "video": {".mp4", ".webm", ".mov", ".m4v", ".mkv"},
    "image": {".png", ".jpg", ".jpeg", ".webp", ".gif"},
    "audio": {".mp3", ".wav", ".m4a", ".ogg", ".aac"},
    "doc": {".md", ".txt", ".xml", ".srt"},
}


def media_type(name: str) -> str:
    ext = Path(name).suffix.lower()
    for t, exts in MEDIA_TYPES.items():
        if ext in exts:
            return t
    return "other"


def guess_mime(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext in (".md", ".txt", ".srt"):
        return "text/plain; charset=utf-8"
    if ext == ".xml":
        return "application/xml; charset=utf-8"
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def now_kst() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 로컬 파일 저장소
# ---------------------------------------------------------------------------
class LocalStore:
    kind = "local"

    def __init__(self, data_dir: Path, media_dir: Path):
        self.data = data_dir
        self.media = media_dir.resolve()
        self.data.mkdir(parents=True, exist_ok=True)
        for sub in ("outputs", "sources", "_cards"):
            (self.media / sub).mkdir(parents=True, exist_ok=True)

    # ---- 읽기 (서버 시작 시 한 번) ----
    def _jsonl(self, name: str, limit: int = 5000) -> list[dict[str, Any]]:
        path = self.data / name
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines()[-limit:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def _json(self, name: str, default: Any) -> Any:
        try:
            return json.loads((self.data / name).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def load_all(self) -> dict[str, Any]:
        jobs: dict[str, dict[str, Any]] = {}
        for j in self._jsonl("edit_jobs.jsonl"):
            jobs[j["id"]] = j                     # 같은 id 는 마지막 기록이 최신
        return {
            "agents": self._json("agents.json", {}),
            "policy": self._json("policy.json", {}),
            "feed": self._jsonl("feed.jsonl"),
            "decisions": self._jsonl("decisions.jsonl", 300),
            "edit_jobs": list(jobs.values())[-200:],
            "kv": self._json("kv.json", {}),
        }

    # ---- 쓰기 ----
    def _append(self, name: str, record: dict[str, Any]) -> None:
        with (self.data / name).open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _write(self, name: str, value: Any) -> None:
        path = self.data / name
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def write(self, kind: str, record: Any) -> None:
        if kind == "feed":
            self._append("feed.jsonl", record)
        elif kind == "agents":            # record = {id: {저장할 필드}} 전체
            self._write("agents.json", record)
        elif kind == "agent_delete":
            pass                           # agents.json 전체를 다시 쓰므로 따로 할 일 없음
        elif kind == "policy":
            self._write("policy.json", record)
        elif kind == "decision":
            self._append("decisions.jsonl", record)
        elif kind == "review_log":
            self._append("review_logs.jsonl", record)
        elif kind == "command":
            self._append("commands.jsonl", record)
        elif kind == "edit_job":
            self._append("edit_jobs.jsonl", record)
        elif kind == "kv":                 # record = 전체 kv dict
            self._write("kv.json", record)

    async def start(self) -> None:
        return None

    async def flush(self) -> None:
        return None

    # ---- 파일 ----
    def _path(self, rel: str) -> Path:
        path = (self.media / rel).resolve()
        if not path.is_relative_to(self.media):
            raise ValueError("잘못된 경로입니다.")
        return path

    async def put_file(self, rel: str, data: bytes, content_type: str = "") -> None:
        path = self._path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    async def exists(self, rel: str) -> bool:
        return self._path(rel).is_file()

    async def get_bytes(self, rel: str) -> bytes | None:
        path = self._path(rel)
        return path.read_bytes() if path.is_file() else None

    async def list_files(self, folder: str) -> list[dict[str, Any]] | None:
        base = self._path(folder)
        if not base.is_dir():
            return None
        files = []
        for p in sorted(base.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file():
                st = p.stat()
                files.append({"name": p.name, "size": st.st_size,
                              "mtime": datetime.fromtimestamp(st.st_mtime, KST).isoformat(timespec="seconds")})
        return files

    async def folders(self) -> list[str]:
        return sorted(p.name for p in self.media.iterdir() if p.is_dir() and not p.name.startswith("_"))

    def local_path(self, rel: str) -> Path | None:
        path = self._path(rel)
        return path if path.is_file() else None

    async def signed_url(self, rel: str, expires: int = 3600) -> str | None:
        return None


# ---------------------------------------------------------------------------
# Supabase 저장소 (PostgREST + Storage REST). 서비스 키는 서버에만 둔다.
# ---------------------------------------------------------------------------
class SupabaseStore:
    kind = "supabase"

    def __init__(self, url: str, key: str, bucket: str = "myocat-media"):
        self.url = url.rstrip("/")
        self.bucket = bucket
        self.headers = {"apikey": key}
        if key.startswith("eyJ"):          # 예전 형식(JWT) service_role 키는 Authorization 헤더도 필요
            self.headers["Authorization"] = f"Bearer {key}"
        self.queue: asyncio.Queue | None = None
        self.http: httpx.AsyncClient | None = None
        self._writer: asyncio.Task | None = None

    # ---- 읽기 (서버 시작 시 한 번, 동기) ----
    def _get(self, client: httpx.Client, table: str, query: str) -> list[dict[str, Any]]:
        res = client.get(f"{self.url}/rest/v1/{table}?{query}", headers=self.headers)
        if res.status_code != 200:
            raise RuntimeError(
                f"Supabase '{table}' 테이블을 읽지 못했습니다 (HTTP {res.status_code}): {res.text[:200]}\n"
                "→ SUPABASE_URL·SUPABASE_SERVICE_KEY 값과, SQL Editor 에서 backend/schema.sql 을 실행했는지 확인하세요.")
        return res.json()

    def load_all(self) -> dict[str, Any]:
        with httpx.Client(timeout=30) as c:
            agent_rows = self._get(c, "squad_agents", "select=*&order=sort_order.asc")
            policy_rows = self._get(c, "squad_policy", "select=*&id=eq.1")
            feed_rows = self._get(c, "feed_items", "select=*&order=seq.desc&limit=3000")
            dec_rows = self._get(c, "review_logs", "select=*&source=eq.owner&order=id.desc&limit=300")
            job_rows = self._get(c, "edit_jobs", "select=*&order=created_at.desc&limit=200")
            kv_rows = self._get(c, "app_kv", "select=*")
        agents: dict[str, dict[str, Any]] = {}
        for r in agent_rows:
            agents[r["id"]] = {k: v for k, v in {
                "name": r.get("name"), "role": r.get("role"), "position": r.get("position"),
                "ovr": r.get("ovr"), "systemPrompt": r.get("system_prompt"), "imageUrl": r.get("image_url") or "",
                "kind": r.get("kind"), "tier": r.get("tier"), "custom": r.get("custom"), "sort": r.get("sort_order"),
            }.items() if v is not None}
        policy: dict[str, Any] = {}
        if policy_rows:
            policy = {"autoApprove": policy_rows[0].get("auto_approve") or {}, "notes": policy_rows[0].get("notes") or ""}
        feed = []
        for r in reversed(feed_rows):
            item = {"id": r["id"], "seq": r["seq"], "jobId": r.get("job_id") or "", "time": r.get("created_at") or "",
                    "from": r.get("from_agent") or "", "to": r.get("to_agent") or "", "kind": r.get("kind") or "",
                    "title": r.get("title") or "", "text": r.get("body") or "", "media": r.get("media") or [],
                    "confirm": r.get("confirm")}
            if r.get("meta"):
                item["_meta"] = r["meta"]
            feed.append(item)
        decisions = [{"time": r.get("created_at"), "itemId": r.get("item_id"), "itemTitle": r.get("item_title"),
                      "kind": r.get("kind"), "decision": r.get("decision"), "feedback": r.get("feedback") or ""}
                     for r in reversed(dec_rows)]
        jobs = [{"id": r["id"], "jobId": r.get("job_id") or "", "status": r.get("status"),
                 "command": r.get("command") or "", "instructions": r.get("instructions") or "",
                 "clips": r.get("clips") or [], "result": r.get("result") or {}, "error": r.get("error") or "",
                 "worker": r.get("worker") or "", "feedItemId": r.get("feed_item_id") or "",
                 "createdAt": r.get("created_at"), "updatedAt": r.get("updated_at")} for r in reversed(job_rows)]
        kv = {r["key"]: r.get("value") for r in kv_rows}
        return {"agents": agents, "policy": policy, "feed": feed, "decisions": decisions,
                "edit_jobs": jobs, "kv": kv}

    # ---- 쓰기 (순서를 지키는 백그라운드 큐: 화면 응답을 늦추지 않는다) ----
    async def start(self) -> None:
        self.http = httpx.AsyncClient(timeout=120)
        self.queue = asyncio.Queue()
        self._writer = asyncio.create_task(self._run_writer())

    async def flush(self) -> None:
        if self.queue is not None:
            await self.queue.join()

    def write(self, kind: str, record: Any) -> None:
        if self.queue is None:
            raise RuntimeError("SupabaseStore.start() 가 아직 호출되지 않았습니다.")
        self.queue.put_nowait((kind, json.loads(json.dumps(record, ensure_ascii=False, default=str))))

    async def _run_writer(self) -> None:
        assert self.queue is not None
        while True:
            kind, record = await self.queue.get()
            try:
                for attempt in range(4):
                    try:
                        await self._do_write(kind, record)
                        break
                    except Exception as e:
                        if attempt == 3:
                            print(f"[Supabase 저장 실패] {kind}: {e}")
                        else:
                            await asyncio.sleep(1.5 * (attempt + 1))
            finally:
                self.queue.task_done()

    async def _rest(self, method: str, table: str, rows: Any = None, query: str = "", upsert: bool = False) -> None:
        assert self.http is not None
        headers = {**self.headers, "Content-Type": "application/json",
                   "Prefer": ("resolution=merge-duplicates," if upsert else "") + "return=minimal"}
        url = f"{self.url}/rest/v1/{table}" + (f"?{query}" if query else "")
        body = json.dumps(rows, ensure_ascii=False).encode("utf-8") if rows is not None else None
        res = await self.http.request(method, url, headers=headers, content=body)
        if res.status_code >= 300:
            raise RuntimeError(f"HTTP {res.status_code}: {res.text[:300]}")

    async def _do_write(self, kind: str, r: Any) -> None:
        if kind == "feed":
            await self._rest("POST", "feed_items", {
                "id": r["id"], "seq": r["seq"], "job_id": r.get("jobId"), "created_at": r.get("time") or now_kst(),
                "from_agent": r.get("from"), "to_agent": r.get("to"), "kind": r.get("kind"), "title": r.get("title"),
                "body": r.get("text"), "media": r.get("media") or [], "confirm": r.get("confirm"),
                "meta": r.get("_meta"), "updated_at": now_kst(),
            }, upsert=True)
        elif kind == "agents":
            rows = [{"id": aid, "name": a.get("name"), "role": a.get("role"), "position": a.get("position"),
                     "ovr": a.get("ovr"), "system_prompt": a.get("systemPrompt"), "image_url": a.get("imageUrl") or "",
                     "kind": a.get("kind"), "tier": a.get("tier"), "custom": bool(a.get("custom")),
                     "sort_order": int(a.get("sort") or 0), "updated_at": now_kst()}
                    for aid, a in r.items()]
            if rows:
                await self._rest("POST", "squad_agents", rows, upsert=True)
        elif kind == "agent_delete":
            await self._rest("DELETE", "squad_agents", query=f"id=eq.{quote(str(r))}")
        elif kind == "policy":
            await self._rest("POST", "squad_policy", {"id": 1, "auto_approve": r.get("autoApprove") or {},
                                                      "notes": r.get("notes") or "", "updated_at": now_kst()},
                             upsert=True)
        elif kind == "decision":
            await self._rest("POST", "review_logs", {
                "source": "owner", "created_at": r.get("time") or now_kst(), "item_id": r.get("itemId"),
                "item_title": r.get("itemTitle"), "kind": r.get("kind"), "decision": r.get("decision"),
                "feedback": r.get("feedback") or ""})
        elif kind == "review_log":
            await self._rest("POST", "review_logs", {
                "source": "geomsu", "created_at": r.get("time") or now_kst(), "job_id": r.get("jobId"),
                "item_title": r.get("command"), "kind": "review", "decision": r.get("verdict"),
                "feedback": r.get("reason") or "", "redo_agent": r.get("redoAgent") or None,
                "owner_would_approve": r.get("ownerWouldApprove") or None})
        elif kind == "command":
            await self._rest("POST", "commands", {"created_at": r.get("time") or now_kst(), "job_id": r.get("jobId"),
                                                  "target": r.get("target"), "command": r.get("command")})
        elif kind == "edit_job":
            await self._rest("POST", "edit_jobs", {
                "id": r["id"], "job_id": r.get("jobId"), "status": r.get("status"), "command": r.get("command"),
                "instructions": r.get("instructions"), "clips": r.get("clips") or [], "result": r.get("result") or {},
                "error": r.get("error") or "", "worker": r.get("worker") or "",
                "feed_item_id": r.get("feedItemId") or None,
                "created_at": r.get("createdAt") or now_kst(), "updated_at": r.get("updatedAt") or now_kst()},
                upsert=True)
        elif kind == "kv":
            rows = [{"key": k, "value": v, "updated_at": now_kst()} for k, v in r.items()]
            if rows:
                await self._rest("POST", "app_kv", rows, upsert=True)

    # ---- 파일 (Storage, 비공개 버킷) ----
    # Supabase Storage 는 파일 이름에 한글 등 영문 밖 글자를 받지 않는다 (InvalidKey).
    # 그래서 저장할 때만 "!" + 16진수로 바꾸고, 목록을 돌려줄 때 원래 이름으로 되돌린다.
    _SAFE_KEY_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.()+,=@;")

    @classmethod
    def _enc_key(cls, rel: str) -> str:
        out = []
        for ch in rel:
            if ch == "/" or ch in cls._SAFE_KEY_CHARS:
                out.append(ch)
            else:
                out.extend(f"!{b:02X}" for b in ch.encode("utf-8"))
        return "".join(out)

    @staticmethod
    def _dec_key(name: str) -> str:
        if "!" not in name:
            return name
        return re.sub(r"(?:![0-9A-F]{2})+",
                      lambda m: bytes.fromhex(m.group(0).replace("!", "")).decode("utf-8", "replace"), name)

    def _obj(self, rel: str) -> str:
        rel = rel.strip("/")
        if not rel or ".." in rel.split("/"):
            raise ValueError("잘못된 경로입니다.")
        return quote(self._enc_key(rel))

    async def put_file(self, rel: str, data: bytes, content_type: str = "") -> None:
        assert self.http is not None
        res = await self.http.post(
            f"{self.url}/storage/v1/object/{self.bucket}/{self._obj(rel)}", content=data,
            headers={**self.headers, "Content-Type": content_type or guess_mime(rel), "x-upsert": "true"})
        if res.status_code >= 300:
            raise RuntimeError(f"Supabase 파일 업로드 실패 (HTTP {res.status_code}): {res.text[:200]}")

    async def get_bytes(self, rel: str) -> bytes | None:
        assert self.http is not None
        res = await self.http.get(f"{self.url}/storage/v1/object/authenticated/{self.bucket}/{self._obj(rel)}",
                                  headers=self.headers)
        return res.content if res.status_code == 200 else None

    async def exists(self, rel: str) -> bool:
        return (await self.signed_url(rel, 60)) is not None

    async def signed_url(self, rel: str, expires: int = 3600) -> str | None:
        """영상·이미지는 Supabase 에서 직접 받도록 서명 주소(기본 1시간)를 만든다. 영상 탐색(Range)도 된다."""
        assert self.http is not None
        res = await self.http.post(f"{self.url}/storage/v1/object/sign/{self.bucket}/{self._obj(rel)}",
                                   json={"expiresIn": expires}, headers=self.headers)
        if res.status_code != 200:
            return None
        data = res.json()
        signed = data.get("signedURL") or data.get("signedUrl") or ""
        if not signed:
            return None
        return signed if signed.startswith("http") else f"{self.url}/storage/v1{signed}"

    async def list_files(self, folder: str) -> list[dict[str, Any]] | None:
        assert self.http is not None
        res = await self.http.post(
            f"{self.url}/storage/v1/object/list/{self.bucket}", headers=self.headers,
            json={"prefix": self._enc_key(folder.strip("/")), "limit": 500, "offset": 0,
                  "sortBy": {"column": "created_at", "order": "desc"}})
        if res.status_code != 200:
            return None
        files = []
        for o in res.json():
            if not o.get("id") or str(o.get("name", "")).startswith("."):   # id 가 없으면 하위 폴더
                continue
            meta = o.get("metadata") or {}
            files.append({"name": self._dec_key(o["name"]), "size": int(meta.get("size") or 0),
                          "mtime": o.get("created_at") or o.get("updated_at") or ""})
        return files

    async def folders(self) -> list[str]:
        return ["outputs", "sources"]

    def local_path(self, rel: str) -> Path | None:
        return None
