"""Suno OAuth, MCP transport, and the mobile two-cover workflow."""
import base64
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

import requests
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

MCP_URL = "https://api.suno.com/mcp"
OAUTH_URL = "https://studio-api-prod.suno.com/api/v2/external/oauth"
SCOPE = "api:v0 credits:spend download library:read library:write offline_access profile:read"
RUNNING = ("queued", "generating", "uploading")


def source_id(url):
    u = urlsplit(url.strip())
    match = re.fullmatch(r"/song/([0-9a-fA-F-]{36})/?", u.path)
    if u.scheme != "https" or u.netloc.lower() not in {"suno.com", "www.suno.com"} or not match:
        raise ValueError("https://suno.com/song/ 으로 시작하는 Suno 원본 링크를 사용하세요.")
    return str(UUID(match[1]))


def parse_mcp_result(result):
    if result.get("isError"):
        raise RuntimeError("Suno가 요청을 거절했습니다. 계정 권한, 원본 커버 가능 여부, 크레딧을 확인하세요.")
    if result.get("structuredContent") is not None:
        data = result["structuredContent"]
        if isinstance(data, dict) and set(data) == {"result"}:
            return data["result"]
        return data
    for block in result.get("content", []):
        if block.get("type") == "text":
            try:
                return json.loads(block["text"])
            except (KeyError, ValueError):
                continue
    raise RuntimeError("Suno 응답에서 결과를 찾지 못했습니다.")


def _clip_id(payload):
    if isinstance(payload, str):
        return str(UUID(payload))
    if isinstance(payload, dict):
        if payload.get("id"):
            return str(UUID(payload["id"]))
        for name in ("clip", "audio", "clips", "clip_ids", "data"):
            if name in payload:
                return _clip_id(payload[name])
    if isinstance(payload, list) and len(payload) == 1:
        return _clip_id(payload[0])
    raise RuntimeError("Suno 응답에서 한 곡의 ID를 확인할 수 없습니다.")


class SunoMCP:
    def __init__(self, token):
        self.token = token
        self.session_id = None
        self.protocol = None
        self.request_id = 0

    def _request(self, method, params, notification=False):
        self.request_id += 1
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            payload["id"] = self.request_id
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        with requests.post(MCP_URL, headers=headers, json=payload, timeout=(10, 65),
                           stream=True, allow_redirects=False) as response:
            if not 200 <= response.status_code < 300:
                raise RuntimeError(f"Suno MCP 연결 실패 (HTTP {response.status_code}).")
            if notification:
                return None
            self.session_id = response.headers.get("Mcp-Session-Id", self.session_id)
            if response.headers.get("Content-Type", "").startswith("text/event-stream"):
                response.encoding = "utf-8"
                data = []
                result = None
                for line in response.iter_lines(decode_unicode=True):
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))
                    elif not line and data:
                        event = json.loads("\n".join(data))
                        data.clear()
                        if event.get("id") == self.request_id:
                            result = event
                            break
            else:
                result = response.json()
            if not isinstance(result, dict) or result.get("id") != self.request_id or "result" not in result:
                raise RuntimeError("Suno MCP의 응답을 확인할 수 없습니다.")
            return result["result"]

    def call(self, name, args):
        initialized = self._request("initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "Nostamelo Suno Studio", "version": "1.0"},
        })
        self.protocol = initialized["protocolVersion"]
        self._request("notifications/initialized", {}, notification=True)
        return parse_mcp_result(self._request("tools/call", {"name": name, "arguments": args}))


class MobileSuno:
    def __init__(self, data_dir, origin, client_id):
        self.db = Path(data_dir) / "mobile_suno.sqlite3"
        self.download_dir = Path(data_dir) / "mobile-suno-media"
        self.client_id = client_id
        self.redirect = origin + "/mobile/suno/callback"
        self.token_lock = threading.Lock()
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS authorization (state TEXT PRIMARY KEY, verifier TEXT, expires REAL);
                CREATE TABLE IF NOT EXISTS token (id INTEGER PRIMARY KEY CHECK (id = 1), value TEXT);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, request_id TEXT UNIQUE, created REAL, payload TEXT
                );
            """)
            for row in db.execute("SELECT id, payload FROM jobs").fetchall():
                job = json.loads(row["payload"])
                if job["status"] in RUNNING:
                    job.update(status="review", message="서버가 재시작했습니다. Suno와 YouTube Studio에서 기존 작업을 먼저 확인하세요.")
                    self._write_job(db, job)

    @contextmanager
    def _transaction(self, immediate=False):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if immediate:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def new_state(self):
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        now = time.time()
        with self._transaction() as db:
            db.execute("DELETE FROM authorization WHERE expires < ?", (now,))
            db.execute("INSERT INTO authorization VALUES (?, ?, ?)", (state, verifier, now + 600))
        return state, verifier

    def consume_state(self, state):
        with self._transaction(immediate=True) as db:
            row = db.execute("SELECT verifier, expires FROM authorization WHERE state = ?", (state,)).fetchone()
            db.execute("DELETE FROM authorization WHERE state = ?", (state,))
            return row["verifier"] if row and row["expires"] >= time.time() else None

    def login_url(self):
        state, verifier = self.new_state()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return OAUTH_URL + "/authorize/?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect,
            "response_type": "code", "scope": SCOPE, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "resource": MCP_URL,
        })

    def _exchange(self, fields, previous_refresh=None):
        response = requests.post(OAUTH_URL + "/token/", data={**fields, "client_id": self.client_id,
                                 "resource": MCP_URL}, timeout=(10, 25), allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"Suno OAuth 응답 오류 (HTTP {response.status_code}). 다시 연결해 주세요.")
        obj = response.json()
        if not isinstance(obj.get("access_token"), str) or not obj["access_token"]:
            raise RuntimeError("Suno 인증 토큰을 확인할 수 없습니다.")
        value = {"access_token": obj["access_token"], "refresh_token": obj.get("refresh_token") or previous_refresh,
                 "expires": time.time() + max(0, int(obj.get("expires_in", 900)))}
        with self._transaction() as db:
            db.execute("INSERT OR REPLACE INTO token VALUES (1, ?)", (json.dumps(value),))
        return value

    def complete_login(self, code, state):
        verifier = self.consume_state(state)
        if not verifier:
            raise RuntimeError("Suno 연결 요청이 만료되었습니다.")
        with self.token_lock:
            self._exchange({"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                            "redirect_uri": self.redirect})

    def _get_token(self):
        with self._transaction() as db:
            row = db.execute("SELECT value FROM token WHERE id = 1").fetchone()
        return json.loads(row["value"]) if row else None

    def connected(self):
        token = self._get_token()
        return bool(token and (token["refresh_token"] or token["expires"] > time.time()))

    def call(self, name, args):
        with self.token_lock:
            token = self._get_token()
            if not token:
                raise RuntimeError("먼저 Suno 계정을 연결하세요.")
            if token["expires"] < time.time() + 45:
                refresh = token["refresh_token"]
                if not refresh:
                    raise RuntimeError("Suno 연결이 만료되었습니다. 다시 승인해 주세요.")
                token = self._exchange({"grant_type": "refresh_token", "refresh_token": refresh}, refresh)
        return SunoMCP(token["access_token"]).call(name, args)

    @staticmethod
    def _write_job(db, data):
        db.execute("UPDATE jobs SET payload = ? WHERE id = ?", (json.dumps(data, ensure_ascii=False), data["id"]))

    def job(self, job_id):
        with self._transaction() as db:
            row = db.execute("SELECT payload FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def jobs(self):
        with self._transaction() as db:
            rows = db.execute("SELECT payload FROM jobs ORDER BY created DESC LIMIT 15").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def new_job(self, request_id, source, style, lyrics):
        with self._transaction(immediate=True) as db:
            row = db.execute("SELECT payload FROM jobs WHERE request_id = ?", (request_id,)).fetchone()
            if row:
                return json.loads(row["payload"]), False
            active = db.execute("SELECT payload FROM jobs ORDER BY created DESC LIMIT 1").fetchone()
            if active and json.loads(active["payload"])["status"] in RUNNING:
                raise RuntimeError("현재 작업이 끝나면 다음 곡을 요청할 수 있습니다.")
            record = {"id": str(uuid4()), "source_id": source, "style": style, "lyrics": lyrics,
                      "status": "queued", "message": "생성 대기 중", "outputs": []}
            db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?)",
                       (record["id"], request_id, time.time(), json.dumps(record, ensure_ascii=False)))
        return record, True

    def _save(self, job, **changes):
        job.update(changes)
        with self._transaction() as db:
            self._write_job(db, job)

    def run_job(self, job_id, start_batch, status_batch):
        job = self.job(job_id)
        try:
            self._save(job, status="generating", message="Suno에서 커버 2곡을 만들고 있습니다.")
            original = self.call("audio-retrieve", {"id": job["source_id"]})
            if not isinstance(original, dict) or original.get("status") != "complete":
                raise RuntimeError("원본 곡이 아직 완성되지 않았거나 이 계정에서 열 수 없습니다.")
            for index in range(2):
                args = {"id": job["source_id"], "style": job["style"],
                        "idempotency_key": f"{job_id}-cover-{index + 1}"}
                if job["lyrics"]:
                    args["lyrics"] = job["lyrics"]
                clip_id = _clip_id(self.call("audio-covers-create", args))
                if any(item["suno_id"] == clip_id for item in job["outputs"]):
                    raise RuntimeError("Suno가 두 요청에서 동일한 곡 ID를 반환했습니다.")
                job["outputs"].append({"suno_id": clip_id, "suno_url": f"https://suno.com/song/{clip_id}"})
                self._save(job)
            for item in job["outputs"]:
                deadline = time.monotonic() + 450
                while time.monotonic() < deadline:
                    clip = self.call("audio-retrieve", {"id": item["suno_id"]})
                    if clip.get("status") == "complete":
                        item["title"] = clip.get("title") or item["suno_id"]
                        self._save(job)
                        break
                    if clip.get("status") in {"error", "failed", "cancelled"}:
                        raise RuntimeError("Suno에서 곡 생성에 실패했습니다.")
                    time.sleep(10)
                else:
                    raise RuntimeError("Suno 생성 대기 시간이 초과됐습니다. 기존 Suno 링크에서 상태를 확인하세요.")
            self.run_upload(job_id, start_batch, status_batch)
        except RuntimeError as err:
            self._save(job, status="review", message=str(err))
        except (HTTPException, ValueError, KeyError, TypeError, requests.RequestException):
            self._save(job, status="review", message="외부 서비스의 요청 또는 응답을 확인하지 못했습니다. 기존 곡과 업로드를 먼저 확인하세요.")

    def claim_download_approval(self, job_id):
        with self._transaction(immediate=True) as db:
            row = db.execute("SELECT payload FROM jobs WHERE id = ?", (job_id,)).fetchone()
            job = json.loads(row["payload"]) if row else None
            if not job or job["status"] != "download_approval":
                raise RuntimeError("다운로드 승인을 기다리는 작업이 없습니다.")
            active = [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM jobs").fetchall()]
            if any(record["status"] in RUNNING for record in active):
                raise RuntimeError("진행 중인 작업이 끝난 뒤 승인하세요.")
            job.update(status="queued", message="다운로드 승인 완료")
            self._write_job(db, job)

    def _audio_download(self, song_id, approved):
        deadline = time.monotonic() + 240
        confirm = False
        sent_confirmation = False
        while time.monotonic() < deadline:
            args = {"id": song_id, "format": "mp3"}
            if confirm:
                args["confirm"] = True
                sent_confirmation = True
            payload = self.call("audio-download", args)
            if payload.get("status") == "requires_credit":
                if not approved:
                    return None
                if sent_confirmation:
                    raise RuntimeError("Suno 다운로드 크레딧 승인 결과를 확인할 수 없습니다.")
                confirm = True
            elif payload.get("url"):
                return payload["url"]
            elif payload.get("status") != "processing":
                raise RuntimeError("Suno 다운로드 링크를 받지 못했습니다.")
            else:
                # A confirmed request may already have spent the credit.
                confirm = False
            time.sleep(2)
        raise RuntimeError("Suno MP3 다운로드 준비가 지연되고 있습니다.")

    def _download_file(self, url, destination):
        target = urlsplit(url)
        host = target.hostname or ""
        allowed = host in {"suno.com", "suno.ai"} or host.endswith((".suno.com", ".suno.ai", ".amazonaws.com"))
        if target.scheme != "https" or not allowed or target.username or target.password or target.port not in {None, 443}:
            raise ValueError("Suno가 지원되지 않는 다운로드 호스트를 반환했습니다.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with requests.get(url, timeout=(10, 35), stream=True, allow_redirects=False) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"Suno 다운로드 실패 (HTTP {response.status_code}).")
                size = 0
                with destination.open("wb") as output:
                    for chunk in response.iter_content(256 * 1024):
                        size += len(chunk)
                        if size > 70 * 1024 * 1024:
                            raise RuntimeError("다운로드 음원 크기가 최대 70MB를 넘었습니다.")
                        output.write(chunk)
                if not size:
                    raise RuntimeError("Suno 다운로드 파일이 비어 있습니다.")
        except (RuntimeError, OSError, requests.RequestException):
            destination.unlink(missing_ok=True)
            raise

    def run_upload(self, job_id, start_batch, status_batch, approved=False):
        job = self.job(job_id)
        authorized_audio = {}
        batch_id = None
        try:
            self._save(job, status="uploading", message="Suno에서 MP3 다운로드를 준비하고 있습니다.")
            for index, item in enumerate(job["outputs"], start=1):
                url = self._audio_download(item["suno_id"], approved)
                if not url:
                    self._save(job, status="download_approval",
                               message="Suno가 다운로드 크레딧 사용 승인을 요청했습니다.")
                    return
                destination = self.download_dir / f"{job_id}-{item['suno_id']}.mp3"
                self._download_file(url, destination)
                authorized_audio[item["suno_url"]] = {
                    "file_path": str(destination), "title": f"{item['title']} - {index}",
                }
            self._save(job, status="uploading", message="MP4를 만들어 무지개 레코드에 전송하고 있습니다.")
            batch_id = start_batch([item["suno_url"] for item in job["outputs"]], authorized_audio)
            self._save(job, batch_id=batch_id)
            deadline = time.monotonic() + 780
            while time.monotonic() < deadline:
                batch = status_batch(batch_id)
                for item in batch["items"]:
                    out = job["outputs"][item["index"]]
                    out.update({key: item[key] for key in (
                        "youtube_id", "youtube_url", "youtube_studio_url", "youtube_privacy",
                    ) if item.get(key)})
                self._save(job)
                if batch["status"] != "processing":
                    ok = all(out.get("youtube_privacy") == "unlisted" and out.get("youtube_id")
                             for out in job["outputs"])
                    self._save(job, status="completed" if ok else "review",
                               message="2곡의 일부공개 업로드를 확인했습니다." if ok
                               else "두 영상의 일부공개 상태를 모두 확인하지 못했습니다. 기존 링크와 YouTube Studio를 확인하세요.")
                    return
                time.sleep(8)
            raise RuntimeError("YouTube 작업이 계속 진행 중일 수 있습니다. 배치와 YouTube Studio를 확인하세요.")
        except RuntimeError as err:
            self._save(job, status="review", message=str(err))
        except (HTTPException, ValueError, KeyError, TypeError, requests.RequestException):
            self._save(job, status="review", message="외부 서비스의 요청 또는 응답을 확인하지 못했습니다. 기존 곡과 업로드를 먼저 확인하세요.")
        finally:
            if not batch_id:
                for media in authorized_audio.values():
                    Path(media["file_path"]).unlink(missing_ok=True)


class MobileRequest(BaseModel):
    request_id: UUID
    source_url: str = Field(max_length=500)
    style: str = Field(min_length=2, max_length=1000)
    lyrics: str = Field(default="", max_length=5000)


def mobile_routes(service, page, youtube_ready, verify_youtube, start_batch, status_batch):
    router = APIRouter()

    @router.get("/mobile")
    def mobile_page():
        return FileResponse(page, media_type="text/html")

    @router.post("/mobile/suno/connect")
    def start_suno_login():
        return RedirectResponse(service.login_url(), status_code=303)

    @router.get("/mobile/suno/callback")
    def suno_callback(code: str = Query(default="", max_length=2048),
                      state: str = Query(default="", max_length=256)):
        if not code or not state:
            return RedirectResponse("/mobile?suno=error", status_code=303)
        try:
            service.complete_login(code, state)
        except (RuntimeError, ValueError, requests.RequestException):
            return RedirectResponse("/mobile?suno=error", status_code=303)
        return RedirectResponse("/mobile?suno=ok", status_code=303)

    @router.get("/mobile/api/status")
    def mobile_status():
        return {"suno_connected": service.connected(), "youtube_ready": youtube_ready(), "jobs": service.jobs()}

    @router.post("/mobile/api/jobs")
    def create_mobile_job(request: MobileRequest, background: BackgroundTasks):
        if not service.connected() or not youtube_ready():
            raise HTTPException(409, "먼저 Suno와 무지개 레코드 채널을 모두 연결하세요.")
        try:
            verify_youtube()
            source = source_id(request.source_url)
            style = request.style.strip()
            if len(style) < 2:
                raise ValueError("사용할 장르를 입력하세요.")
            job, created = service.new_job(str(request.request_id), source, style, request.lyrics.strip())
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        except RuntimeError as err:
            raise HTTPException(409, str(err)) from err
        if created:
            background.add_task(service.run_job, job["id"], start_batch, status_batch)
        return job

    @router.post("/mobile/api/jobs/{job_id}/approve-download")
    def approve_mobile_download(job_id: UUID, background: BackgroundTasks):
        if not service.connected() or not youtube_ready():
            raise HTTPException(409, "Suno와 무지개 레코드 연결을 확인하세요.")
        try:
            verify_youtube()
            service.claim_download_approval(str(job_id))
        except RuntimeError as err:
            raise HTTPException(409, str(err)) from err
        background.add_task(service.run_upload, str(job_id), start_batch, status_batch, True)
        return {"ok": True}

    return router
