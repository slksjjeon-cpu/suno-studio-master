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
            await PlainTextResponse("OK", headers=NO_CACHE)(scope, receive, send)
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

    from app import app

    os.environ.pop("OAUTHLIB_INSECURE_TRANSPORT", None)
    uvicorn.run(service, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")),
                proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
