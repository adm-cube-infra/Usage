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
from flask import abort, redirect, request, url_for, g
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
    return (
        int(os.environ.get("ADM_SESSION_HOURS", "12")) * 3_600_000_000,
        int(os.environ.get("ADM_IDLE_MINUTES", "30")) * 60_000_000,
    )


def lookup(role):
    token = request.cookies.get(SESSION, "")
    if not TOKEN.fullmatch(token):
        return None
    now = clock()
    absolute, idle = session_limits()
    with connect(role, autocommit=True) as db, db.cursor() as cur:
        key = digest(token)
        # Report and monitor accounts have no SELECT grant for display_name.
        label = "a.display_name" if role == "portal" else "NULL"
        cur.execute(
            f"""SELECT a.name,a.role,s.seen_us,a.issuer,a.subject,s.cube_session,{label} FROM portal_session s
           JOIN portal_account a ON a.name=s.account AND a.generation=s.generation
           WHERE a.enabled=1 AND s.token_hash=%s AND s.created_us>%s AND s.seen_us>%s""",
            (key, now - absolute, now - idle),
        )
        row = cur.fetchone()
        if row and row[2] <= now - min(15_000_000, idle // 4):
            cur.execute(
                "UPDATE portal_session SET seen_us=GREATEST(seen_us,%s) WHERE token_hash=%s",
                (now, key),
            )
    if not row:
        return None
    if row[3] is not None:
        from .cube import AVATAR_PORTALS, external_role, web_session

        if not web_session(row[4], row[5]):
            return None

        current = external_role(row[3], row[4])
        if not current:
            revoke()
            return None
        g.external = True
        g.cube_username = row[6] if row[6] and row[6] != row[4] else None
        g.avatar_portal = AVATAR_PORTALS.get(request.host)
        g.cube_subject = row[4]
        return row[0], current
    return row[:2]


def authenticate(username, password, remote):
    now = clock()
    window = 300_000_000
    origin = digest(remote)
    absolute, _ = session_limits()
    with connect("portal") as db, db.cursor() as cur:
        cur.execute(
            """INSERT INTO login_throttle VALUES (%s,%s,1) AS incoming
            ON DUPLICATE KEY UPDATE attempts=IF(login_throttle.window_start_us<%s,1,login_throttle.attempts+1),
            window_start_us=IF(login_throttle.window_start_us<%s,incoming.window_start_us,login_throttle.window_start_us)""",
            (origin, now, now - window, now - window),
        )
        cur.execute("SELECT attempts FROM login_throttle WHERE origin=%s", (origin,))
        (attempts,) = cur.fetchone()
        db.commit()
        if attempts > 8:
            return None, 429
        username = username.lower()
        cur.execute(
            "SELECT name,password_hash,generation FROM portal_account WHERE name=%s AND enabled=1 AND issuer IS NULL",
            (username,),
        )
        row = cur.fetchone()
        found = bool(row)
        if not found:
            cur.execute(
                "SELECT name,password_hash,generation FROM portal_account WHERE name='admin'"
            )
            row = cur.fetchone()
        if not row:
            return None, 503
        try:
            valid = PASSWORDS.verify(row[1], password)
        except VerificationError:
            valid = False
        if (
            not found
            or not valid
            or not hmac.compare_digest(username.encode(), row[0].encode())
        ):
            return None, 401
        token = new_session(cur, row[0], row[2])
        cur.execute(
            "DELETE FROM login_throttle WHERE window_start_us<%s LIMIT 1000",
            (now - window,),
        )
        db.commit()
        return token, 200


def new_session(cur, name, generation, cube_session=None):
    now = clock()
    absolute, _ = session_limits()
    token = secrets.token_urlsafe(32)
    old = request.cookies.get(SESSION, "")
    if TOKEN.fullmatch(old):
        cur.execute("DELETE FROM portal_session WHERE token_hash=%s", (digest(old),))
    cur.execute(
        "INSERT INTO portal_session (token_hash,account,generation,created_us,seen_us,cube_session) VALUES (%s,%s,%s,%s,%s,%s)",
        (digest(token), name, generation, now, now, cube_session),
    )
    cur.execute(
        "DELETE FROM portal_session WHERE created_us<=%s LIMIT 1000", (now - absolute,)
    )
    return token


def signed_in(token, destination):
    response = redirect(destination, code=303)
    response.set_cookie(
        SESSION,
        token,
        max_age=session_limits()[0] // 1_000_000,
        secure=True,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    response.delete_cookie(CSRF, secure=True, httponly=True, samesite="Lax", path="/")
    return response


def revoke(*, logout=False):
    token = request.cookies.get(SESSION, "")
    if TOKEN.fullmatch(token):
        with connect("portal", autocommit=True) as db, db.cursor() as cur:
            if logout:
                from .cube import web_session
                cur.execute("""SELECT a.subject,s.cube_session FROM portal_session s
                    JOIN portal_account a ON a.name=s.account AND a.generation=s.generation
                    WHERE s.token_hash=%s AND a.issuer IS NOT NULL""", (digest(token),))
                linked = cur.fetchone()
                if linked and linked[1] and not web_session(*linked, action="logout"):
                    abort(503)
            cur.execute(
                "DELETE FROM portal_session WHERE token_hash=%s", (digest(token),)
            )


def change_password(name, old, new):
    with connect("portal") as db, db.cursor() as cur:
        cur.execute(
            "SELECT password_hash FROM portal_account WHERE name=%s FOR UPDATE", (name,)
        )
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
    cur.execute(
        """UPDATE portal_account SET password_hash=%s,generation=generation+1
                   WHERE name=%s""",
        (PASSWORDS.hash(new), name),
    )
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
        if "//" not in value and not any(
            part in {".", ".."} for part in value.split("/")
        ):
            return value
    return "/"


def require_session(role, api):
    identity = lookup(role)
    if identity is None:
        if api:
            abort(401)
        return redirect(
            url_for("index", next=safe_next(request.path))
            if role == "portal"
            else "/?next=" + safe_next(request.path),
            code=303,
        )
    if identity[1] not in ("admin", "user"):
        abort(403)
    g.principal = identity
    if role in ("report", "monitor"):
        from .cluster import select_node

        select_node(role)
    if g.principal[1] != "admin" and (
        role == "monitor" or request.endpoint == "report.download"
    ):
        abort(403)
    return None


def initialize():
    with connect("portal", autocommit=True) as db, db.cursor() as cur:
        cur.execute("SELECT 1 FROM portal_account WHERE name='admin'")
        if not cur.fetchone():
            cur.execute(
                "INSERT IGNORE INTO portal_account(name,password_hash,role,generation) VALUES ('admin',%s,'admin',0)",
                (PASSWORDS.hash("admin"),),
            )
