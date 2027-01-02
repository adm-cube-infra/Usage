"""External identities are issuer + opaque subject. Local logins never match by email."""

import json, time
from datetime import datetime
from zoneinfo import ZoneInfo
import hashlib
import hmac
import http.client
import os
import re
import secrets
import socket
from pathlib import Path
from uuid import UUID

import pymysql
from flask import abort, g, redirect, request, session
from .database import connect
from . import auth

# Only an explicit same-directory move may retain the original database namespace.
TOKEN_ISSUER = os.environ.get("CUBE_ISSUER", "")
ISSUER = (os.environ.get("CUBE_ACCOUNT_NAMESPACE") or TOKEN_ISSUER) if TOKEN_ISSUER else ""
HOST_SUFFIX = os.environ.get("CUBE_HOST_SUFFIX","")
BROWSER_SSO = {}
AVATAR_PORTALS = {}
PUBLIC_HOST = None
for side in ("INTERNAL", "EXTERNAL"):
    domain = os.environ.get(f"CUBE_{side}_DOMAIN")
    if domain:
        host = os.environ.get(f"CUBE_{side}_HOST") or "usage" + HOST_SUFFIX + "." + domain
        BROWSER_SSO[host] = "https://id" + HOST_SUFFIX + "." + domain
        AVATAR_PORTALS[host] = "https://portal" + HOST_SUFFIX + "." + domain
        if side == "EXTERNAL":
            PUBLIC_HOST = host

REGEX = re.compile(r"[a-z][a-z0-9_.-]{2,39}")


class StatusConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect("/cube/status.sock")


class WebSessionConnection(StatusConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(7)
        self.sock.connect("/cube/slo.sock")


def web_session(subject, sid, action="check"):
    if not sid:
        return False
    conn = WebSessionConnection("localhost")
    try:
        conn.request("POST", "/slo/" + action, headers={
            "Authorization": "Bearer " + os.environ["CUBE_SLO_TOKEN"],
            "X-Cube-Subject": subject, "X-Cube-Session": str(UUID(sid)),
        })
        status = conn.getresponse().status
        if status >= 500:
            abort(503)
        return status == 204
    except (OSError, http.client.HTTPException, KeyError, ValueError):
        abort(503)
    finally:
        conn.close()


def external_role(issuer, subject):
    if (
        not ISSUER
        or issuer != ISSUER
        or not re.fullmatch("[a-f0-9-]{36}", subject or "")
    ):
        return None
    conn = StatusConnection("localhost")
    try:
        public = PUBLIC_HOST and request.host == PUBLIC_HOST
        conn.request("GET", ("/usage/external/" if public else "/usage/") + subject)
        response = conn.getresponse()
        scope = set(filter(None, response.getheader("X-Cube-Usage-Scope", "").split(",")))
        with connect("portal", autocommit=True) as db, db.cursor() as cur:
            cur.execute("SELECT sources FROM cube_scope WHERE id=1")
            mapping = json.loads(cur.fetchone()[0])
            cur.execute("SELECT node_id,instance_uuid FROM cluster_node WHERE NOT retired")
            g.cube_scope = {n for n, uid in cur.fetchall()
                            if n in scope and isinstance(mapping, dict) and mapping.get(n) == uid}
        g.managed = set(
            filter(None, response.getheader("X-Cube-Usage-Nodes", "").split(","))
        )
        return {200: "user", 201: "admin"}.get(response.status)
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def registered():
    with connect("portal", autocommit=True) as db, db.cursor() as cur:
        cur.execute("SELECT registration FROM portal_setting WHERE id=1")
        return bool(cur.fetchone()[0])


def register_local():
    auth.require_csrf()
    name = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "")
    if (
        not REGEX.fullmatch(name)
        or not auth.password_policy(password)
        or password != request.form.get("confirm")
    ):
        raise ValueError(
            "用户名需为 3–40 位，以小写字母开头。密码需 10–256 位，两次输入须一致。"
        )
    with connect("portal") as db, db.cursor() as cur:
        cur.execute("SELECT registration FROM portal_setting WHERE id=1 FOR SHARE")
        if not cur.fetchone()[0]:
            abort(403)
        origin = auth.digest("register:" + (request.remote_addr or ""))
        now = auth.clock()
        window = now - 300_000_000
        cur.execute(
            """INSERT INTO login_throttle VALUES (%s,%s,1) AS incoming
            ON DUPLICATE KEY UPDATE attempts=IF(login_throttle.window_start_us<%s,1,login_throttle.attempts+1),
            window_start_us=IF(login_throttle.window_start_us<%s,incoming.window_start_us,login_throttle.window_start_us)""",
            (origin, now, window, window),
        )
        cur.execute("SELECT attempts FROM login_throttle WHERE origin=%s", (origin,))
        if cur.fetchone()[0] > 8:
            abort(429)
        try:
            cur.execute(
                "INSERT INTO portal_account(name,password_hash,role) VALUES(%s,%s,'user')",
                (name, auth.PASSWORDS.hash(password)),
            )
        except pymysql.IntegrityError:
            db.commit()
            raise ValueError("该用户名已被使用。") from None
        db.commit()
    return redirect("/?registered=1", 303)


def issue_external(claims):
    if not claims or claims.get("iss") != TOKEN_ISSUER:
        abort(403)
    try:
        subject = str(UUID(claims["sub"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        abort(403)
    sid = claims.get("cube_session")
    if not web_session(subject, sid):
        abort(403)
    role = external_role(ISSUER, subject)
    if not role:
        abort(403)
    name = "oidc:" + subject
    label = str(claims.get("preferred_username") or claims.get("name") or subject)[:100]
    with connect("portal") as db, db.cursor() as cur:
        cur.execute(
            """INSERT INTO portal_account(name,password_hash,role,issuer,subject,display_name)
              VALUES(%s,'!','user',%s,%s,%s) AS incoming
              ON DUPLICATE KEY UPDATE display_name=incoming.display_name""",
            (name, ISSUER, subject, label),
        )
        cur.execute(
            "SELECT generation,name FROM portal_account WHERE enabled AND issuer=%s AND subject=%s FOR UPDATE",
            (ISSUER, subject),
        )
        row = cur.fetchone()
        if not row:
            abort(403)
        token = auth.new_session(cur, row[1], row[0], sid)
        db.commit()
    return auth.signed_in(token, "/")


def setup(app, page):
    app.add_url_rule("/auth/register", view_func=register_local, methods=["POST"])
    app.add_url_rule(
        "/settings",
        view_func=lambda: settings(page),
        endpoint="settings",
        methods=["GET", "POST"],
    )
    if not ISSUER:
        return
    from authlib.integrations.flask_client import OAuth, FlaskOAuth2App
    from authlib.integrations.base_client.errors import OAuthError
    from joserfc.errors import JoseError
    from requests import RequestException

    secret = Path("/run/adm/csrf").read_bytes()
    app.secret_key = hmac.new(secret, b"oidc-flow", hashlib.sha256).digest()
    app.config.update(
        SESSION_COOKIE_NAME="__Host-cube_flow",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        CUBE_LOGIN=True,
    )
    class CubeClient(FlaskOAuth2App):
        # Discovery only advertises the current signer. During overlap the
        # actual issuer JWKS determines which of our profiles may be used.
        def load_server_metadata(self):
            meta = super().load_server_metadata()
            if meta.get("issuer") != TOKEN_ISSUER or meta.get("jwks_uri") != TOKEN_ISSUER + "jwks/":
                raise ValueError("unexpected Cube issuer")
            return dict(meta, id_token_signing_alg_values_supported=["ES384", "ES256", "RS256"])

        def fetch_jwk_set(self, force=False):
            # Called on SSO callback only. Never retain retired signing keys.
            keys = super().fetch_jwk_set(force=True)["keys"]
            accepted = [k for k in keys if k.get("use") == "sig" and k.get("kid") and
                        (k.get("alg"), k.get("kty"), k.get("crv")) in
                        {("ES256", "EC", "P-256"), ("ES384", "EC", "P-384"), ("RS256", "RSA", None)}]
            if not accepted or len({k["kid"] for k in accepted}) != len(accepted):
                raise ValueError("invalid Cube signing keys")
            return {"keys": accepted}

    client = OAuth(app).register(
        "cube",
        client_cls=CubeClient,
        client_id=os.environ["CUBE_CLIENT"],
        client_secret=Path("/run/adm/oidc").read_text().strip(),
        server_metadata_url=TOKEN_ISSUER + ".well-known/openid-configuration",
        client_kwargs={
            "scope": "openid profile email",
            "code_challenge_method": "S256",
            "token_endpoint_auth_method": "client_secret_basic",
        },
    )

    @app.get("/auth/cube")
    def cube_login():
        session.clear()
        try:
            sso = BROWSER_SSO.get(request.host)
            site = "https://" + request.host if sso else os.environ["CUBE_ORIGIN"]
            session["cube_site"] = site
            result = client.authorize_redirect(
                site + "/auth/callback",
                nonce=secrets.token_urlsafe(24),
            )
            if sso:
                # Authlib owns state, nonce, PKCE and discovery. Only change the
                # browser destination, never the issuer used for verification.
                from urllib.parse import urlsplit
                target=urlsplit(result.headers["Location"])
                if target.path!="/application/o/authorize/":
                    abort(503)
                result.headers["Location"]=sso+target.path+"?"+target.query
            return result
        except (OAuthError, RequestException, ValueError):
            abort(503)

    @app.get("/auth/callback")
    def callback():
        try:
            if session.get("cube_site") != "https://" + request.host:
                abort(403)
            token = client.authorize_access_token()
        except (OAuthError, RequestException, JoseError, ValueError, KeyError):
            abort(403)
        finally:
            session.clear()
        return issue_external(token.get("userinfo"))


def sync_status():
    """Read the dispatcher's non-secret snapshot. A dead dispatcher cannot look online."""
    try:
        report = json.loads(Path("/run/cube-report/status.json").read_text())
        now = time.time()
        if not -2 <= now - report["at"] < 16:
            return None
        rows = []
        for n,item in report["nodes"].items():
            if "cube_scope" in g and n not in g.cube_scope:
                continue
            online = item["online"] and now - item.get("seen", 0) < 16
            last = item["last_ok"]
            rows.append(
                (
                    item.get("title",n),item.get("revision",0),
                    online,
                    {
                        "ok": "已复核",
                        "draining": "等待进程退出",
                        "conditional": "有条件生效，继续清理",
                        "failed": "复核失败，等待重试",
                        "pending": "复核中",
                    }.get(item["result"], "待重连")
                    if online
                    else "待重连",
                    datetime.fromtimestamp(last, ZoneInfo("Asia/Shanghai")).strftime(
                        "%m-%d %H:%M:%S"
                    )
                    if last
                    else "暂无",
                )
            )
        return {"roles": report["roles"], "rows": rows}
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return None


def settings(page):
    principal = auth.lookup("portal")
    if not principal or principal[1] != "admin":
        abort(403)
    from .cluster import change_node

    with connect("portal", autocommit=True) as db, db.cursor() as cur:
        cur.execute(
            "SELECT node_id,label,enabled,generation,instance_uuid,retired FROM cluster_node ORDER BY retired,node_id"
        )
        nodes = [r for r in cur.fetchall() if "cube_scope" not in g or r[0] in g.cube_scope]
        cur.execute(
            "SELECT node_id,id,uid,name,state,first_us,last_us FROM node_identity WHERE node_uuid IN (SELECT instance_uuid FROM cluster_node WHERE NOT retired) ORDER BY node_id,uid,first_us"
        )
        users = {r[0] + ":" + r[1]: r[2:] for r in cur.fetchall() if "cube_scope" not in g or r[0] in g.cube_scope}
    with connect("portal") as db, db.cursor() as cur:
        if request.method == "POST":
            auth.require_csrf()
            action = request.form.get("action")
            if action == "owner":
                abort(403)
            elif action == "node":
                change_node(cur)
            elif action == "registration":
                cur.execute(
                    "UPDATE portal_setting SET registration=%s WHERE id=1",
                    (request.form.get("open") == "1",),
                )
            elif action == "account":
                target = request.form.get("account", "")
                if target in ("admin", principal[0]):
                    abort(403)
                cur.execute(
                    "SELECT issuer,role,generation FROM portal_account WHERE BINARY name=BINARY %s FOR UPDATE",
                    (target,),
                )
                current = cur.fetchone()
                if not current:
                    abort(404)
                if current[0]:
                    abort(403)
                if str(current[2]) != request.form.get("generation"):
                    abort(409)
                role = request.form.get("role", "user")
                if role not in ("user", "admin"):
                    abort(403)
                selected = set(request.form.getlist("identity"))
                if selected - users.keys() or len(selected) > 100:
                    abort(400)
                cur.execute(
                    "UPDATE portal_account SET role=%s,enabled=%s,generation=generation+1 WHERE name=%s",
                    (role, request.form.get("enabled") == "1", target),
                )
                if "cube_scope" in g:
                    cur.execute("SELECT node_id FROM portal_grant WHERE account=%s FOR UPDATE", (target,))
                    if any(row[0] not in g.cube_scope for row in cur.fetchall()):
                        abort(403)
                cur.execute("DELETE FROM portal_grant WHERE account=%s", (target,))
                if selected:
                    cur.executemany(
                        "INSERT INTO portal_grant(node_id,account,identity_id) VALUES(%s,%s,%s)",
                        [(x.split(":")[0], target, x.split(":")[1]) for x in selected],
                    )
                cur.execute("DELETE FROM portal_session WHERE account=%s", (target,))
            else:
                abort(400)
            db.commit()
            return redirect("/settings?saved=1", 303)
        cur.execute(
            "SELECT name,role,issuer,display_name,enabled,generation FROM portal_account ORDER BY name"
        )
        accounts = cur.fetchall()
        cur.execute("SELECT account,CONCAT(node_id,':',identity_id) FROM portal_grant")
        grants = {r for r in cur.fetchall() if "cube_scope" not in g or r[1].split(":")[0] in g.cube_scope}
    return page(
        "settings.html",
        sync=sync_status(),
        nodes=nodes,
        accounts=accounts,
        users=users,
        grants=grants,
        identity=principal,
        account_menu=True,
        registration=registered(),
    )


def assigned():
    with connect("report", autocommit=True) as db, db.cursor() as cur:
        cur.execute(
            "SELECT identity_id FROM portal_grant WHERE account=%s AND node_uuid=%s",
            (g.principal[0], g.node_uuids[g.node]),
        )
        return {x[0] for x in cur.fetchall()}


def narrow(f):
    """Apply the allowlist even if no user is requested, before each query."""
    from dataclasses import replace

    if g.principal[1] == "admin":
        return f
    if (
        f.scope not in ("users", "login")
        or f.devices
        or set(f.metrics) - {"cpu", "ram", "login"}
    ):
        abort(403)
    allowed = assigned()
    if set(f.users) - allowed:
        abort(403)
    metrics = f.metrics
    if f.scope == "login":
        metrics = ("login",)
    elif not metrics and not f.selection_submitted:
        metrics = ("cpu", "ram")
    return replace(
        f,
        users=f.users or tuple(sorted(allowed)),
        metrics=metrics,
        selection_submitted=True,
    )
