"""Shared server-side session store. Only the portal may issue or revoke sessions."""
import hashlib
import hmac
import os
import re
import secrets
import time
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from flask import abort, redirect, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .database import connect

SESSION = "__Host-adm_session"
CSRF = "__Host-adm_csrf"
PASSWORDS = PasswordHasher(time_cost=2, memory_cost=32_768, parallelism=2)
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def clock():
    return time.time_ns() // 1000


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def session_limits():
    return (int(os.environ.get("ADM_SESSION_HOURS", "12")) * 3_600_000_000,
            int(os.environ.get("ADM_IDLE_MINUTES", "30")) * 60_000_000)


def lookup(role):
    token = request.cookies.get(SESSION, "")
    if not TOKEN.fullmatch(token):
        return None
    now = clock()
    absolute, idle = session_limits()
    with connect(role, autocommit=True) as db, db.cursor() as cur:
        key = digest(token)
        cur.execute("""SELECT a.name,a.role,s.seen_us FROM portal_session s
           JOIN portal_account a ON a.name=s.account AND a.generation=s.generation
           WHERE s.token_hash=%s AND s.created_us>%s AND s.seen_us>%s""",
                    (key, now - absolute, now - idle))
        row = cur.fetchone()
        if row and row[2] <= now - min(15_000_000, idle // 4):
            cur.execute("UPDATE portal_session SET seen_us=GREATEST(seen_us,%s) WHERE token_hash=%s",
                        (now, key))
    return row[:2] if row else None


def authenticate(username, password, remote):
    now = clock()
    window = 300_000_000
    origin = digest(remote)
    absolute, _ = session_limits()
    with connect("portal") as db, db.cursor() as cur:
        cur.execute("""INSERT INTO login_throttle VALUES (%s,%s,1) AS incoming
            ON DUPLICATE KEY UPDATE attempts=IF(login_throttle.window_start_us<%s,1,login_throttle.attempts+1),
            window_start_us=IF(login_throttle.window_start_us<%s,incoming.window_start_us,login_throttle.window_start_us)""",
                    (origin, now, now - window, now - window))
        cur.execute("SELECT attempts FROM login_throttle WHERE origin=%s", (origin,))
        (attempts,) = cur.fetchone()
        db.commit()
        if attempts > 8:
            return None, 429
        # Always verify against the sole account hash to keep response timing comparable.
        cur.execute("SELECT name,password_hash,generation FROM portal_account WHERE name='admin'")
        row = cur.fetchone()
        if not row:
            return None, 503
        try:
            valid = PASSWORDS.verify(row[1], password)
        except VerificationError:
            valid = False
        if not valid or not hmac.compare_digest(username.encode(), row[0].encode()):
            return None, 401
        token = secrets.token_urlsafe(32)
        old = request.cookies.get(SESSION, "")
        if TOKEN.fullmatch(old):
            cur.execute("DELETE FROM portal_session WHERE token_hash=%s", (digest(old),))
        cur.execute("INSERT INTO portal_session VALUES (%s,%s,%s,%s,%s)",
                    (digest(token), row[0], row[2], now, now))
        cur.execute("DELETE FROM portal_session WHERE created_us<=%s LIMIT 1000", (now - absolute,))
        cur.execute("DELETE FROM login_throttle WHERE window_start_us<%s LIMIT 1000", (now - window,))
        db.commit()
        return token, 200


def revoke():
    token = request.cookies.get(SESSION, "")
    if TOKEN.fullmatch(token):
        with connect("portal", autocommit=True) as db, db.cursor() as cur:
            cur.execute("DELETE FROM portal_session WHERE token_hash=%s", (digest(token),))


def change_password(name, old, new):
    with connect("portal") as db, db.cursor() as cur:
        cur.execute("SELECT password_hash FROM portal_account WHERE name=%s FOR UPDATE", (name,))
        row = cur.fetchone()
        try:
            if not row or not PASSWORDS.verify(row[0], old):
                return False
        except VerificationError:
            return False
        update_password(cur, name, new)
        db.commit()
        return True


def update_password(cur, name, new):
    cur.execute("""UPDATE portal_account SET password_hash=%s,generation=generation+1
                   WHERE name=%s""", (PASSWORDS.hash(new), name))
    cur.execute("DELETE FROM portal_session WHERE account=%s", (name,))


def csrf_serializer():
    secret = Path(os.environ.get("ADM_CSRF_FILE", "/run/adm/csrf")).read_text().strip()
    return URLSafeTimedSerializer(secret, salt="adm-csrf-1")


def csrf_token():
    value = request.cookies.get(CSRF, "")
    if TOKEN.fullmatch(value):
        return value, csrf_serializer().dumps(value)
    value = secrets.token_urlsafe(32)
    return value, csrf_serializer().dumps(value)


def require_csrf():
    submitted = request.form.get("csrf", "")
    cookie = request.cookies.get(CSRF, "")
    if not TOKEN.fullmatch(cookie) or len(submitted) > 512:
        abort(403)
    try:
        valid = csrf_serializer().loads(submitted, max_age=7200)
    except BadSignature:
        abort(403)
    if not isinstance(valid, str) or not hmac.compare_digest(valid, cookie):
        abort(403)


def password_policy(password):
    return 10 <= len(password) <= 256


def safe_next(value):
    if re.fullmatch(r"/(?:report|monitor)(?:/[A-Za-z0-9_.~/-]*)?", value or ""):
        if "//" not in value and not any(part in {".", ".."} for part in value.split("/")):
            return value
    return "/"


def require_session(role, api):
    identity = lookup(role)
    if identity is None:
        if api:
            abort(401)
        return redirect(url_for("index", next=safe_next(request.path)) if role == "portal"
                        else "/?next=" + safe_next(request.path), code=303)
    if identity[1] != "admin":
        abort(403)
    return None


def initialize():
    with connect("portal", autocommit=True) as db, db.cursor() as cur:
        cur.execute("SELECT 1 FROM portal_account WHERE name='admin'")
        if not cur.fetchone():
            cur.execute("INSERT IGNORE INTO portal_account VALUES ('admin',%s,'admin',0)",
                        (PASSWORDS.hash("admin"),))
