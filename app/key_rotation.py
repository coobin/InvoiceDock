"""Bounded cutover for signed sessions and encrypted settings.

The temporary file is supplied by the operator, never copied into the image.
The offline/one-shot command uses a write transaction and checks every row.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from itsdangerous import BadSignature, TimestampSigner
from starlette.middleware.sessions import SessionMiddleware

from app.config import get_settings

SESSION_SECONDS = 12 * 60 * 60


def previous_key() -> tuple[str, int] | None:
    path = getattr(get_settings(), "session_transition_file", None)
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text())
        retired = int(data["retired"])
        secret = data["secret"]
    except (OSError, TypeError, ValueError, KeyError):
        return None
    # The timestamp is the planned traffic switch, not the process start time.
    if not -300 <= time.time() - retired < SESSION_SECONDS:
        return None
    if not isinstance(secret, str) or len(secret) < 32:
        return None
    return secret, retired


class TransitionSigner(TimestampSigner):
    def unsign(self, signed_value, max_age=None, return_timestamp=False):
        try:
            return super().unsign(signed_value, max_age=max_age, return_timestamp=return_timestamp)
        except BadSignature:
            old = previous_key()
            if not old:
                raise
            value, issued = TimestampSigner(old[0]).unsign(
                signed_value, max_age=SESSION_SECONDS if max_age is None else max_age,
                return_timestamp=True,
            )
            if issued.timestamp() > old[1]:
                raise BadSignature("retired signing key") from None
            return (value, issued) if return_timestamp else value


class RotatingSessions(SessionMiddleware):
    def __init__(self, app, secret_key, **kwargs):
        super().__init__(app, secret_key, **kwargs)
        self.signer = TransitionSigner(str(secret_key))


def credential_key(secret: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def reencrypt(db: sqlite3.Connection, old: str, new: str) -> int:
    if new == old or min(len(old), len(new)) < 32:
        raise ValueError("需要两把不同且满足长度要求的密钥")
    target = credential_key(new)
    reader = MultiFernet([target, credential_key(old)])
    migrated = 0
    if db.in_transaction:
        raise ValueError("迁移需要独占写事务")
    with db:
        db.execute("BEGIN IMMEDIATE")
        for table, field, where in (
            ("mailboxes", "password_encrypted", "1"),
            ("app_settings", "value", "encrypted = 1"),
            ("user_integrations", "value", "encrypted = 1"),
        ):
            rows = db.execute(
                f"SELECT rowid, {field} FROM {table} WHERE {where} AND length({field}) > 0"
            ).fetchall()
            for rowid, token in rows:
                try:
                    target.decrypt(token.encode())
                except InvalidToken:
                    rotated = reader.rotate(token.encode())
                    if target.decrypt(rotated) != reader.decrypt(token.encode()):
                        raise ValueError("迁移校验失败") from None
                    db.execute(
                        f"UPDATE {table} SET {field} = ? WHERE rowid = ?",
                        (rotated.decode("ascii"), rowid),
                    )
                    migrated += 1
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("数据库外键校验失败")
    return migrated


if __name__ == "__main__":
    settings = get_settings()
    old = previous_key()
    if not old or not settings.database_url.startswith("sqlite:///"):
        raise SystemExit("缺少有效的过渡密钥文件或 SQLite 路径")
    path = Path(settings.database_url.removeprefix("sqlite:///")).resolve(strict=True)
    if not os.access(path, os.W_OK):
        raise SystemExit("无法写入凭据数据库")
    with sqlite3.connect(path, timeout=30) as connection:
        print("Migrated credentials:", reencrypt(connection, old[0], settings.app_secret))
