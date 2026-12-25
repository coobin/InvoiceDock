from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.requests import Request

from app import security
from app.db import Base
from app.models import User
from app.security import (
    client_ip,
    current_user,
    is_reserved_username,
    rotate_user_sessions,
    session_auth_marker,
    throttle_limit,
    throttle_reset,
)


def test_throttle_allows_up_to_limit_then_blocks():
    key = "test:login-ip"
    throttle_reset(key)
    for _ in range(3):
        assert throttle_limit(key, 3, 60) is False
    assert throttle_limit(key, 3, 60) is True


def test_throttle_reset_clears_bucket():
    key = "test:register-ip"
    throttle_reset(key)
    for _ in range(3):
        throttle_limit(key, 3, 60)
    assert throttle_limit(key, 3, 60) is True
    throttle_reset(key)
    assert throttle_limit(key, 3, 60) is False


def test_throttle_keys_are_independent():
    throttle_reset("test:a")
    throttle_reset("test:b")
    throttle_limit("test:a", 1, 60)
    assert throttle_limit("test:a", 1, 60) is True
    assert throttle_limit("test:b", 1, 60) is False


def test_reserved_username_blocks_email_local_part_and_aliases(monkeypatch):
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(admin_username="admin", additional_reserved_usernames=set()),
    )
    assert is_reserved_username("admin@example.com") is True
    assert is_reserved_username("Admin+test@example.com") is True
    assert is_reserved_username("a.d_m-i-n@example.com") is True
    assert is_reserved_username("root@example.com") is True
    assert is_reserved_username("normal-user@example.com") is False


def test_reserved_username_blocks_sensitive_display_names(monkeypatch):
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(admin_username="admin", additional_reserved_usernames=set()),
    )
    assert is_reserved_username("系统 管理员") is True
    assert is_reserved_username("官方") is True
    assert is_reserved_username("普通用户") is False


def test_environment_can_add_reserved_usernames(monkeypatch):
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            admin_username="admin",
            additional_reserved_usernames={"finance", "财务"},
        ),
    )
    assert is_reserved_username("finance@example.com") is True
    assert is_reserved_username("财务") is True


def _request(peer: str, forwarded: str = "") -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": headers,
            "client": (peer, 1234),
            "session": {},
        }
    )


def test_client_ip_ignores_forwarded_header_from_untrusted_peer(monkeypatch):
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(trusted_proxy_networks=()),
    )
    assert client_ip(_request("203.0.113.8", "1.2.3.4")) == "203.0.113.8"


def test_client_ip_walks_only_trusted_proxy_chain(monkeypatch):
    from ipaddress import ip_network

    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            trusted_proxy_networks=(ip_network("10.0.0.0/8"),),
        ),
    )
    assert client_ip(_request("10.0.0.2", "198.51.100.9, 10.0.0.3")) == "198.51.100.9"


def test_rotating_session_version_invalidates_existing_session(monkeypatch):
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(app_secret="test-secret"),
    )
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        user = User(username="session-user", email="session@example.com")
        db.add(user)
        db.commit()
        request = _request("127.0.0.1")
        request.scope["session"] = {
            "user_id": user.id,
            "auth_marker": session_auth_marker(user),
        }
        assert current_user(request, db) is user
        rotate_user_sessions(user)
        db.commit()
        assert current_user(request, db) is None
        assert request.session == {}


async def test_origin_guard_rejects_direct_requests_and_allows_approved_proxy(monkeypatch):
    import httpx

    from app import main

    monkeypatch.setattr(main.settings, "origin_token", "synthetic-" * 4)
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        assert (await client.get("/admin")).status_code == 403
        proxied = await client.get("/admin", headers={"X-InvoiceDock-Origin": "synthetic-" * 4})
        assert proxied.status_code == 200
        assert "synthetic-" not in proxied.text


def test_key_transition_reissues_once_and_fails_closed(tmp_path, monkeypatch):
    import json
    import time

    import pytest
    from itsdangerous import BadSignature, TimestampSigner

    from app import key_rotation
    from app.config import Settings

    path = tmp_path / "previous.json"
    old = "old-synthetic-" * 4
    new = "new-synthetic-" * 4
    path.write_text(json.dumps({"retired": int(time.time()), "secret": old}))
    cfg = Settings(_env_file=None, app_secret=old, session_transition_file=str(path))
    monkeypatch.setattr(security, "get_settings", lambda: cfg)
    monkeypatch.setattr(key_rotation, "get_settings", lambda: cfg)
    db = Session(create_engine("sqlite:///:memory:"), expire_on_commit=False)
    Base.metadata.create_all(db.bind)
    user = User(username="returning", email="returning@example.com")
    db.add(user)
    db.commit()
    request = _request("127.0.0.1")
    security.start_user_session(request, user)
    legacy_session = request.session.copy()
    original = security.encrypt_secret("synthetic-mail")
    signed = TimestampSigner(old).sign(b"test")
    cfg.app_secret = new
    signer = key_rotation.TransitionSigner(new)
    assert signer.unsign(signed, max_age=43200) == b"test"
    assert security.decrypt_secret(original) == "synthetic-mail"
    assert current_user(request, db) is user
    assert request.session != legacy_session
    assert request.session["auth_marker"] == session_auth_marker(user)
    rotate_user_sessions(user)
    request.scope["session"] = legacy_session.copy()
    assert current_user(request, db) is None
    path.write_text(json.dumps({"retired": int(time.time()) - 43220, "secret": old}))
    with pytest.raises(BadSignature):
        signer.unsign(signed, max_age=43200)
    assert security.decrypt_secret(original) == ""
    db.close()


def test_credential_migration_rollback_and_idempotence():
    import sqlite3

    import pytest
    from cryptography.fernet import InvalidToken

    from app.key_rotation import credential_key, reencrypt

    old, new = "old-synthetic-" * 4, "new-synthetic-" * 4
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE mailboxes (password_encrypted TEXT);
        CREATE TABLE app_settings(value TEXT, encrypted BOOLEAN);
        CREATE TABLE user_integrations(value TEXT, encrypted BOOLEAN);
    """)
    token = credential_key(old).encrypt(b"mail").decode()
    conn.execute("INSERT INTO mailboxes VALUES (?)", (token,))
    conn.execute("INSERT INTO app_settings VALUES ('unchanged', 0)")
    conn.execute("INSERT INTO user_integrations VALUES ('broken', 1)")
    conn.commit()
    with pytest.raises(InvalidToken):
        reencrypt(conn, old, new)
    assert conn.execute("SELECT password_encrypted FROM mailboxes").fetchone()[0] == token
    conn.execute("UPDATE user_integrations SET value=?", (token,))
    conn.commit()
    assert reencrypt(conn, old, new) == 2
    assert reencrypt(conn, old, new) == 0
    assert conn.execute("SELECT value FROM app_settings").fetchone()[0] == "unchanged"
    rotated = conn.execute("SELECT password_encrypted FROM mailboxes").fetchone()[0]
    assert credential_key(new).decrypt(rotated.encode()) == b"mail"
    conn.close()
