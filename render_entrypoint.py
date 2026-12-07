"""Run the studio behind Render's HTTPS endpoint with private access."""
import base64
import binascii
import hmac
import os
import re
import shutil
from pathlib import Path

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
NO_CACHE = {"Cache-Control": "private, no-store"}


def protect_studio(studio, username, password, hostname):
    if not re.fullmatch(r"[A-Za-z0-9_.@-]+", username):
        raise ValueError("Set a valid STUDIO_USER.")
    if len(password) < 24 or not password.isascii() or not password.isprintable():
        raise ValueError("Set STUDIO_PASSWORD to a strong generated password.")
    if not re.fullmatch(r"[a-z0-9-]+\.onrender\.com", hostname):
        raise ValueError("RENDER_EXTERNAL_HOSTNAME must contain the Render hostname.")

    expected = f"{username}:{password}".encode("ascii")
    public_origin = f"https://{hostname}"
    public_host = hostname.encode("ascii")

    async def private_studio(scope, receive, send):
        if scope["type"] == "lifespan":
            await studio(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        method = scope["method"]
        if scope["path"] == "/healthz" and method in {"GET", "HEAD"}:
            commit = os.environ.get("RENDER_GIT_COMMIT", "")
            health_headers = {**NO_CACHE, "X-Studio-Commit": commit} if re.fullmatch(r"[0-9a-f]{40}", commit) else NO_CACHE
            await PlainTextResponse("OK", headers=health_headers)(scope, receive, send)
            return

        headers = Headers(scope=scope)
        scheme, _, encoded = headers.get("authorization", "").partition(" ")
        supplied = b""
        if scheme.lower() == "basic":
            try:
                supplied = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                pass
        if not hmac.compare_digest(supplied, expected):
            challenge = {**NO_CACHE, "WWW-Authenticate": 'Basic realm="Suno Master Studio"'}
            await PlainTextResponse("Authentication required", 401, challenge)(scope, receive, send)
            return

        origin = headers.get("origin")
        fetch_site = headers.get("sec-fetch-site")
        if method not in SAFE_METHODS and (
            origin not in {None, public_origin} or fetch_site not in {None, "none", "same-origin"}
        ):
            await PlainTextResponse("Cross-origin request denied", 403, NO_CACHE)(scope, receive, send)
            return

        app_headers = [(name, value) for name, value in scope["headers"] if name not in {b"host", b"authorization"}]
        app_headers.append((b"host", public_host))
        app_scope = {**scope, "scheme": "https", "headers": app_headers, "server": (hostname, 443)}

        async def send_without_caching(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = NO_CACHE["Cache-Control"]
            await send(message)

        await studio(app_scope, receive, send_without_caching)

    return private_studio


def main():
    import uvicorn

    username = os.environ.get("STUDIO_USER", "")
    password = os.environ.get("STUDIO_PASSWORD", "")
    hostname = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")

    async def load_studio(scope, receive, send):
        await app(scope, receive, send)

    service = protect_studio(load_studio, username, password, hostname)
    base = Path(__file__).resolve().parent
    data = base / "data"
    data.mkdir(exist_ok=True)
    for seed in (base / "data-seed").glob("*.json"):
        target = data / seed.name
        if not target.exists():
            shutil.copyfile(seed, target)

    oauth_file = Path("/etc/secrets/client_secret.json")
    if oauth_file.is_file():
        os.environ.setdefault("STUDIO_YOUTUBE_OAUTH_FILE", str(oauth_file))

    from app import BatchStartRequest, app, get_batch_status, _start_batch_job

    client_id = os.environ.get("STUDIO_SUNO_CLIENT_ID")
    if client_id:
        from core.mobile_suno import MobileSuno, mobile_routes
        from core.youtube_uploader import (
            TOKEN_PATH, get_youtube_config, get_youtube_service, verify_upload_channel,
        )

        def youtube_ready():
            expected = os.environ.get("STUDIO_YOUTUBE_CHANNEL_ID")
            return bool(expected and TOKEN_PATH.is_file()
                        and get_youtube_config().get("channel_id") == expected)

        def verify_youtube():
            try:
                verify_upload_channel(get_youtube_service())
            except Exception as err:
                raise RuntimeError("무지개 레코드의 YouTube 연결을 다시 확인해 주세요.") from err

        def begin_batch(urls, authorized_audio):
            batch = _start_batch_job(BatchStartRequest(
                urls=urls, export_mp4=False, apply_mastering=False,
                upload_youtube=True, youtube_privacy="unlisted", use_cooldown=False,
            ), authorized_suno_audio=authorized_audio)
            if not isinstance(batch, dict) or not batch.get("ok"):
                raise RuntimeError("MP4 배치 작업을 시작할 수 없습니다.")
            return batch["batch_id"]

        mobile = MobileSuno(data, f"https://{hostname}", client_id)
        app.include_router(mobile_routes(mobile, base / "static/mobile-suno.html",
                                        youtube_ready, verify_youtube, begin_batch, get_batch_status))

    os.environ.pop("OAUTHLIB_INSECURE_TRANSPORT", None)
    uvicorn.run(service, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")),
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
