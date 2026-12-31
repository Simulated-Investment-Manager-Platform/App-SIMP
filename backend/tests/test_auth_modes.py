"""Who may do what in each auth mode. Public mode is what the online site runs."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from simp.settings import Settings, get_settings

SECRET = "x" * 40


@pytest.fixture
def online(db, monkeypatch):  # type: ignore[no-untyped-def]
    """Start the app in a given online mode; the settings cache is cleared before and after."""

    def start(mode: str) -> TestClient:
        monkeypatch.setenv("SIMP_AUTH_MODE", mode)
        monkeypatch.setenv("SIMP_SESSION_SECRET", SECRET)
        monkeypatch.setenv("SIMP_WEB_ORIGIN", "https://simp.example")
        monkeypatch.setenv("SIMP_OAUTH_CLIENT_ID", "client")
        monkeypatch.setenv("SIMP_OAUTH_CLIENT_SECRET", "shh")
        get_settings.cache_clear()
        from simp.api.app import app

        return TestClient(app, base_url="https://simp.example", follow_redirects=False)

    yield start
    monkeypatch.undo()
    get_settings.cache_clear()


def sign_in(client: TestClient, name: str) -> None:
    from simp.api.deps import COOKIE, serializer

    client.cookies.set(COOKIE, serializer().dumps({"u": name}))


def test_guest_can_look_but_not_download_or_change(online) -> None:  # type: ignore[no-untyped-def]
    c = online("public")
    me = c.get("/api/me").json()
    assert me == {"username": "guest", "role": "viewer", "auth_mode": "public"}
    for path in ["/api/runs", "/api/funds", "/api/overview", "/api/data/coverage", "/api/desk-policies"]:
        assert c.get(path).status_code == 200, path
    assert c.get("/api/users").status_code == 403
    blocked = [
        ("/api/exports", {"run_id": "r", "table": "fill"}),
        ("/api/runs", {}),
        ("/api/runs/check", {}),
        ("/api/studies", {}),
        ("/api/data/pull", {}),
        ("/api/users", {"username": "me", "role": "admin"}),
        ("/api/desk-policies/validate", {"yaml": ""}),
    ]
    for path, body in blocked:
        assert c.post(path, json=body).status_code == 403, path
    assert c.put("/api/desk-policies/default", json={"yaml": ""}).status_code == 403
    assert c.delete("/api/runs/anything").status_code == 403


def test_public_mode_ignores_the_dev_header_and_forged_cookies(online) -> None:  # type: ignore[no-untyped-def]
    c = online("public")
    assert c.get("/api/me", headers={"x-simp-user": "admin"}).json()["username"] == "guest"
    assert c.post("/api/auth/dev-login", json={"username": "admin"}).status_code == 403
    c.cookies.set("simp_session", "forged.value")
    assert c.get("/api/me").json()["username"] == "guest"


def test_signed_in_users_keep_their_role(online) -> None:  # type: ignore[no-untyped-def]
    c = online("public")
    sign_in(c, "admin")
    assert c.get("/api/me").json()["role"] == "admin"
    assert c.post("/api/exports", json={"run_id": "missing", "table": "fill"}).status_code == 404
    sign_in(c, "someone-not-on-the-list")
    assert c.get("/api/me").json()["username"] == "guest"


def test_oauth_mode_still_requires_sign_in(online) -> None:  # type: ignore[no-untyped-def]
    c = online("oauth")
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/runs").status_code == 401


def test_github_sign_in_needs_the_matching_state(online, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from simp.api.routers import admin

    class Reply:
        def __init__(self, body: dict[str, str]) -> None:
            self.body = body

        def json(self) -> dict[str, str]:
            return self.body

    monkeypatch.setattr(admin.httpx, "post", lambda *a, **k: Reply({"access_token": "t"}))
    monkeypatch.setattr(admin.httpx, "get", lambda *a, **k: Reply({"login": "admin"}))
    c = online("public")
    assert c.get("/api/auth/callback", params={"code": "c", "state": "guess"}).status_code == 400
    r = c.get("/api/auth/login")
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    assert "secure" in r.headers["set-cookie"].lower()
    assert c.get("/api/auth/callback", params={"code": "c", "state": "guess"}).status_code == 400
    r = c.get("/api/auth/callback", params={"code": "c", "state": state})
    assert r.status_code == 307 and r.headers["location"] == "https://simp.example"
    assert c.get("/api/me").json() == {"username": "admin", "role": "admin", "auth_mode": "public"}


@pytest.mark.parametrize(
    "secret", ["dev-only-change-me", "change-me", "short", "replace-with-a-long-random-string"]
)
def test_online_modes_refuse_a_weak_session_secret(secret: str) -> None:
    with pytest.raises(RuntimeError, match="SIMP_SESSION_SECRET"):
        Settings(auth_mode="public", session_secret=secret).check_safe_to_serve()  # type: ignore[arg-type]
    Settings(auth_mode="dev", session_secret=secret).check_safe_to_serve()  # type: ignore[arg-type]


def test_guest_never_sees_tracebacks() -> None:
    from simp.api.deps import GUEST, User
    from simp.api.routers.runs import _event_payload

    e = {"payload": {"message": "boom", "traceback": "File /home/me/simp/x.py"}}
    assert _event_payload(e, User(GUEST, "viewer")) == {"message": "boom"}
    assert "traceback" in _event_payload(e, User("admin", "admin"))
