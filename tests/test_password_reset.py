import re

import pytest

from app import db
from app.config import settings
from app.security import token_hash, verify_password
from tests.conftest import login, csrf
from tests.test_web import ADMIN_PW, admin_client, create_user
from tests.test_two_step import _enable


@pytest.fixture
def recovery(client, monkeypatch, sent):
    monkeypatch.setattr(settings, "gmail_user", "sender@example.com")
    monkeypatch.setattr(settings, "gmail_password", "fake-app-password")
    with db.tx() as con:
        con.execute("UPDATE users SET email='admin@example.com' WHERE username='admin'")
    return sent


def request(client, username="admin"):
    return client.post("/reset-password/request", data={"username": username})


def code_from(sent):
    return re.search(r"<code>([^<]+)</code>", sent[-1][2]).group(1)


def complete(client, code, password="replacement-password", confirm=None):
    return client.post("/reset-password/complete", data={"code": code, "new": password,
                       "confirm": password if confirm is None else confirm}, follow_redirects=False)


def test_reset_flow_is_one_time_and_revokes_old_sessions(client, recovery):
    assert 'href="/reset-password"' in client.get("/login").text
    admin_client(client)
    old_cookie = client.cookies["swa_session"]
    client.cookies.clear()
    r = request(client)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert recovery[-1][0] == "admin@example.com"
    code = code_from(recovery)
    assert code not in r.text and db.one("SELECT token_hash FROM password_resets")[0] == token_hash(code)
    assert request(client, "ADMIN").status_code == 200 and len(recovery) == 1
    assert complete(client, code, "short").status_code == 400
    assert complete(client, code, confirm="different-password").status_code == 400
    assert complete(client, code).status_code == 303
    assert not db.one("SELECT * FROM password_resets")
    assert complete(client, code).status_code == 400
    assert login(client, "admin", ADMIN_PW).status_code == 401
    client.cookies.set("swa_session", old_cookie)
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert login(client, "admin", "replacement-password").status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 200


def test_unknown_revoked_and_missing_email_are_indistinguishable(client, recovery):
    t = admin_client(client)
    create_user(client, t)
    with db.tx() as con:
        con.execute("UPDATE users SET active=0 WHERE username='alice'")
    client.cookies.clear()
    unknown = request(client, "unknown")
    assert request(client, "alice").text == unknown.text
    with db.tx() as con:
        con.execute("UPDATE users SET active=1, email='' WHERE username='alice'")
    assert request(client, "alice").text == unknown.text
    assert not recovery
    assert not db.one("SELECT * FROM password_resets")


@pytest.mark.parametrize("mutation", [
    "UPDATE password_resets SET expires_at=0",
    "UPDATE users SET email='other@example.com'",
    "UPDATE users SET active=0",
    "UPDATE users SET pw_hash='replaced'",
    "UPDATE users SET expires_at='2000-01-01'",
])
def test_expired_or_invalidated_code(client, recovery, mutation):
    request(client)
    code = code_from(recovery)
    with db.tx() as con:
        con.execute(mutation)
    assert complete(client, code).status_code == 400


def test_request_throttling_and_smtp_disabled(client, recovery, monkeypatch):
    for i in range(5):
        request(client, f"unknown{i}")
    request(client)
    assert not recovery
    monkeypatch.setattr(settings, "gmail_password", "")
    from app.password_reset import request_reset
    request_reset("admin")
    assert not db.one("SELECT * FROM password_resets")


def test_reset_preserves_mfa_and_invalidates_pending_challenge(client, recovery):
    _enable(client)
    client.cookies.clear()
    assert login(client, "admin", ADMIN_PW).status_code == 200
    pending_cookie = client.cookies["swa_2step"]
    request(client)
    assert complete(client, code_from(recovery)).status_code == 303
    assert db.one("SELECT totp_secret FROM users WHERE username='admin'")[0]
    client.cookies.set("swa_2step", pending_cookie, path="/login")
    assert client.post("/login/code", data={"code": "000000"}, follow_redirects=False).status_code == 303
    client.cookies.clear()
    r = login(client, "admin", "replacement-password")
    assert r.status_code == 200 and "Enter your code" in r.text
    assert "swa_session" not in client.cookies


def test_email_change_requires_current_password(client, recovery):
    admin_client(client)
    token = csrf(client.get("/settings").text)
    form = {"csrf": token, "email": "new@example.com", "alert_mode": "daily"}
    r = client.post("/settings", data=form, follow_redirects=False)
    assert "current+password" in r.headers["location"]
    assert db.one("SELECT email FROM users WHERE username='admin'")[0] == "admin@example.com"
    r = client.post("/settings", data={**form, "current_password": ADMIN_PW}, follow_redirects=False)
    assert "ok=Saved" in r.headers["location"]
    assert db.one("SELECT email FROM users WHERE username='admin'")[0] == "new@example.com"
    assert verify_password(ADMIN_PW, db.one("SELECT pw_hash FROM users WHERE username='admin'")[0])
