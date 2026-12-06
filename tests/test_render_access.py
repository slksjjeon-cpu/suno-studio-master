import unittest

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from render_entrypoint import protect_studio


async def studio(request):
    return PlainTextResponse(str(request.url))


class RenderAccessTest(unittest.TestCase):
    def setUp(self):
        app = Starlette(routes=[Route("/{path:path}", studio, methods=["GET", "POST"])])
        self.password = "example-test-password-with-length"
        self.client = TestClient(
            protect_studio(app, "owner", self.password, "studio-example.onrender.com"),
            base_url="https://studio-example.onrender.com",
        )
        self.auth = ("owner", self.password)

    def test_healthcheck_is_anonymous_but_studio_paths_are_protected(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        for route in ("/", "/docs", "/outputs/song.wav", "/api/youtube/status"):
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 401)
                self.assertTrue(response.headers["www-authenticate"].startswith("Basic "))
        self.assertEqual(self.client.post("/healthz").status_code, 401)

    def test_correct_credentials_reach_app_through_https(self):
        response = self.client.get("/", auth=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "https://studio-example.onrender.com/")
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        self.assertEqual(self.client.get("/", auth=("owner", "wrong")).status_code, 401)

    def test_public_url_does_not_trust_supplied_proxy_headers(self):
        response = self.client.get("/", auth=self.auth, headers={
            "Host": "example.org", "X-Forwarded-Proto": "http",
        })
        self.assertEqual(response.text, "https://studio-example.onrender.com/")

    def test_cross_origin_browser_requests_cannot_write(self):
        for headers in (
            {"Origin": "https://example.org"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.post("/api/write", auth=self.auth, headers=headers).status_code, 403)
        self.assertEqual(self.client.post("/api/write", auth=self.auth, headers={
            "Origin": "https://studio-example.onrender.com",
            "Sec-Fetch-Site": "same-origin",
        }).status_code, 200)
        self.assertEqual(self.client.post("/api/write", auth=self.auth).status_code, 200)

    def test_missing_or_weak_configuration_cannot_start(self):
        for user, password, hostname in (
            ("", self.password, "studio-example.onrender.com"),
            ("owner", "", "studio-example.onrender.com"),
            ("owner", "short", "studio-example.onrender.com"),
            ("owner", self.password, ""),
            ("owner", self.password, "https://studio-example.onrender.com"),
        ):
            with self.subTest(user=user, hostname=hostname):
                with self.assertRaises(ValueError):
                    protect_studio(None, user, password, hostname)
