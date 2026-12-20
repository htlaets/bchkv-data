"""Учётные записи, хеширование паролей, сессии и CSRF-защита."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

COOKIE_NAME = 'bchkv_session'
VALID_ROLES = {'admin', 'steward', 'viewer'}


def _utc():
    return datetime.now(timezone.utc)


def password_hash(password: str, salt: bytes | None = None):
    if not isinstance(password, str) or len(password) < 12 or len(password) > 256:
        raise HTTPException(400, 'Пароль должен содержать от 12 до 256 символов')
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode('utf-8'), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ':' + digest.hex()


DUMMY_PASSWORD_HASH = password_hash(secrets.token_urlsafe(24))


def verify_password(password: str, expected: str):
    try:
        salt_hex, digest_hex = expected.split(':', 1)
        digest = hashlib.scrypt(
            password.encode('utf-8'), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1
        )
        return hmac.compare_digest(digest, bytes.fromhex(digest_hex))
    except (ValueError, TypeError, OverflowError):
        return False


def initialize(c: sqlite3.Connection):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS auth_user (
      id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
      password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','steward','viewer')),
      is_active INTEGER NOT NULL DEFAULT 1, failed_attempts INTEGER NOT NULL DEFAULT 0,
      locked_until TEXT, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS auth_session (
      token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES auth_user(id) ON DELETE CASCADE,
      csrf_token TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_auth_session_user ON auth_session(user_id);
    """)


def user_count(c):
    return c.execute('SELECT COUNT(*) FROM auth_user').fetchone()[0]


def create_user(c, username: str, password: str, role: str):
    username = username.strip()
    if not (3 <= len(username) <= 48 and username.replace('_', '').replace('-', '').isalnum()):
        raise HTTPException(400, 'Логин: 3–48 букв/цифр, допускаются _ и -')
    if role not in VALID_ROLES:
        raise HTTPException(400, 'Недопустимая роль')
    hashed = password_hash(password)
    try:
        cur = c.execute(
            'INSERT INTO auth_user(username,password_hash,role,created_at) VALUES (?,?,?,?)',
            (username, hashed, role, _utc().isoformat()),
        )
    except sqlite3.IntegrityError as e:
        raise HTTPException(409, 'Пользователь с таким логином уже существует') from e
    return cur.lastrowid


def authenticate(c, username: str, password: str):
    user = c.execute(
        'SELECT * FROM auth_user WHERE username=? AND is_active=1', (username.strip(),)
    ).fetchone()
    if user is None:
        # Для неизвестного логина выполняем тот же расчёт scrypt.
        verify_password(password, DUMMY_PASSWORD_HASH)
        raise HTTPException(401, 'Неверный логин или пароль')
    if user['locked_until'] and datetime.fromisoformat(user['locked_until']) > _utc():
        raise HTTPException(429, 'Вход временно заблокирован после неудачных попыток')
    if not verify_password(password, user['password_hash']):
        count = user['failed_attempts'] + 1
        lock = (_utc() + timedelta(minutes=5)).isoformat() if count >= 5 else None
        c.execute(
            'UPDATE auth_user SET failed_attempts=?,locked_until=? WHERE id=?',
            (0 if lock else count, lock, user['id']),
        )
        c.commit()  # Счётчик неудачных попыток сохраняем даже при отказе во входе.
        raise HTTPException(401, 'Неверный логин или пароль')
    c.execute('UPDATE auth_user SET failed_attempts=0,locked_until=NULL WHERE id=?', (user['id'],))
    return user


def create_session(c, user_id: int):
    token = secrets.token_urlsafe(48)
    csrf = secrets.token_urlsafe(32)
    c.execute(
        'INSERT INTO auth_session(token_hash,user_id,csrf_token,expires_at,created_at) VALUES (?,?,?,?,?)',
        (
            hashlib.sha256(token.encode()).hexdigest(),
            user_id,
            csrf,
            (_utc() + timedelta(hours=12)).isoformat(),
            _utc().isoformat(),
        ),
    )
    return token, csrf


def read_session(c, token: str | None):
    if not token or len(token) > 250:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    row = c.execute(
        'SELECT u.id,u.username,u.role,s.csrf_token,s.expires_at,s.token_hash FROM auth_session s '
        'JOIN auth_user u ON u.id=s.user_id WHERE s.token_hash=? AND u.is_active=1',
        (digest,),
    ).fetchone()
    if row and datetime.fromisoformat(row['expires_at']) > _utc():
        return row
    return None


def revoke_session(c, token: str | None):
    if token:
        c.execute(
            'DELETE FROM auth_session WHERE token_hash=?',
            (hashlib.sha256(token.encode()).hexdigest(),),
        )
