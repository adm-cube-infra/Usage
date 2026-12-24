"""Instance-local account and node record links requested by Cube Portal."""

import hmac
import json
import os
import re
from pathlib import Path

from flask import abort, request

from . import auth
from .cube import ISSUER
from .database import connect
from .instances import canonical


def handle():
    token = Path("/run/adm/iam-bindings")
    if not ISSUER or not token.is_file():
        abort(404)
    key = token.read_text().strip()
    if not re.fullmatch("[a-f0-9]{64}", key) or not hmac.compare_digest(
        request.headers.get("Authorization", "").encode(), ("Bearer " + key).encode()
    ):
        abort(403)
    data = request.get_json()
    client = os.environ.get("CUBE_CLIENT")
    if not client or data.get("client") != client:
        abort(403)
    with connect("portal") as db, db.cursor() as cur:
        result = dispatch(data, cur)
        db.commit()
        return result


def dispatch(data, cur):
    op = data["op"]
    cur.execute("SELECT revision,run_id,sources FROM cube_scope WHERE id=1 FOR UPDATE")
    revision, run, raw = cur.fetchone()
    prior = json.loads(raw)
    # A pre-upgrade name-only scope confers no rights until Portal sends an authenticated mapping.
    sources = prior if isinstance(prior, dict) else {}
    if op == "probe":
        return dict(client=data["client"])
    if op == "scope":
        version = data["revision"], data["run"]
        nodes = data["sources"]
        mapping = data.get("node_uuids")
        if not isinstance(mapping, dict) or not isinstance(nodes, list) or sorted(mapping) != nodes:
            abort(409)
        try:
            if len(set(map(canonical, mapping.values()))) != len(mapping):
                abort(409)
        except ValueError:
            abort(409)
        if (any(type(v) is not int for v in version) or not isinstance(nodes, list)
                or not all(isinstance(n, str) and re.fullmatch(r"c[1-9][0-9]{0,2}", n) for n in nodes)
                or nodes != sorted(set(nodes)) or version < (revision, run)
                or (version == (revision, run) and isinstance(prior, dict) and sources != mapping)):
            abort(409)
        if version != (revision, run) or not isinstance(prior, dict):
            cur.execute("SELECT node_id,instance_uuid,retired FROM cluster_node FOR SHARE")
            for alias, uid, retired in cur.fetchall():
                if alias in mapping and (retired or mapping[alias] != uid):
                    abort(409)
            # Initial adoption also removes out-of-scope legacy grants.
            query = ("DELETE g FROM portal_grant g JOIN portal_account a ON a.name=g.account "
                     "WHERE a.issuer=%s")
            if nodes:
                query += " AND g.node_id NOT IN (" + ",".join(["%s"] * len(nodes)) + ")"
            cur.execute(query, (ISSUER, *nodes))
            cur.execute("UPDATE cube_scope SET revision=%s,run_id=%s,sources=%s WHERE id=1",
                        (*version, json.dumps(mapping)))
        return data
    if op != "list" and data.get("preview") is not True:
        tx = data.get("transaction", "")
        if not re.fullmatch("[0-9a-f]{32}", tx):
            abort(400)
        cur.execute("SELECT applied FROM cube_receipt WHERE tx=%s", (tx,))
        previous = cur.fetchone()
        if previous:
            return dict(ok=bool(previous[0]), settled=True)
        if op == "status":
            result = dict(ok=False)
        else:
            result = execute(data, cur, sources)
        cur.execute("INSERT INTO cube_receipt VALUES(%s,%s)", (tx, bool(result.get("ok"))))
        return dict(result, settled=True)
    return execute(data, cur, sources)


def execute(data, cur, sources):
    node = data["node"]
    if node is not None:
        if node not in sources:
            return dict(error="节点不在当前台账范围内")
        if data.get("node_uuid") != sources[node]:
            return dict(error="计算节点 UUID 与授权范围不符")
        cur.execute("SELECT enabled FROM cluster_node WHERE node_id=%s AND instance_uuid=%s AND NOT retired FOR UPDATE",
                    (node, sources[node]))
        row = cur.fetchone()
        if not row or not row[0]:
            return dict(error="请先在台账启用该节点")
    if data["op"] != "list":
        allowed = ({"free": ["bind"], "bound": ["freeze", "restore"], "frozen": ["bind", "restore"]}
                   if node is None else {"free": ["bind"], "past": ["bind"], "record": ["release"]})
        expected = data["expected"]
        if expected["id"] != data["id"] or data["op"] not in allowed.get(expected["state"], []):
            return dict(error="身份操作与预览不符")
    return perform(data, cur, sources)


def perform(d, cur, sources):
    uid = d["uid"]
    op = d["op"]
    cur.execute("""SELECT name,issuer,subject,enabled,generation,role FROM portal_account
                ORDER BY name FOR UPDATE""")
    accounts = cur.fetchall()
    target = next((x[0] for x in accounts if x[1] == ISSUER and x[2] == uid), None)
    if d["node"] is None:
        rows = []
        for name, issuer, sub, enabled, version, role in accounts:
            if name == "admin" or role != "user":
                continue
            if issuer == ISSUER and sub == uid:
                state = "bound"
            elif issuer == "cube:held":
                state = "frozen"
            elif not issuer and enabled:
                state = "free"
            else:
                continue
            rows.append(dict(id=name, label=name, state=state, version=version))
        if op == "list":
            return dict(rows=rows)
        name = d["id"]
        if d["expected"] not in rows or (op == "bind" and target):
            return dict(error="台账身份已变更")
        cur.execute("SELECT count(*) FROM portal_session WHERE account=%s", (name,))
        sessions = cur.fetchone()[0]
        cur.execute(
            "SELECT node_id,identity_id FROM portal_grant WHERE account=%s ORDER BY node_id,identity_id FOR UPDATE",
            (name,),
        )
        grants = cur.fetchall()
        if op == "bind" and any(node_id not in sources for node_id, _ in grants):
            return dict(error="请先清理独立账号中超出台账范围的授权")
        plan = [
            f"清理 {sessions} 个台账会话",
            f"{'保留' if op == 'bind' else '移除'} {len(grants)} 项记录查询授权。保留采集数据和历史归属。",
        ]
        if name.startswith("oidc:") and op != "bind":
            plan.append("将分配新的独立登录名。")
        if d["preview"]:
            return dict(plan=plan)
        if plan != d.get("plan"):
            return dict(error="会话或授权已变化，请重新预览")
        issuer = {"bind": ISSUER, "freeze": "cube:held", "restore": None}[op]
        hashed = auth.PASSWORDS.hash(d["password"]) if op == "restore" else "!"
        login = name
        if name.startswith("oidc:") and op != "bind":
            import secrets

            login = "usage-" + secrets.token_hex(6)
        cur.execute("DELETE FROM portal_session WHERE account=%s", (name,))
        # A newly independent identity must not inherit access to Cube records.
        if op != "bind":
            cur.execute("DELETE FROM portal_grant WHERE account=%s", (name,))
        cur.execute(
            """UPDATE portal_account SET name=%s,issuer=%s,subject=%s,display_name=%s,
                    password_hash=%s,enabled=%s,generation=generation+1 WHERE name=%s""",
            (
                login,
                issuer,
                uid if op == "bind" else None,
                d["name"] if op == "bind" else None,
                hashed,
                int(op != "freeze"),
                name,
            ),
        )
        return dict(ok=True, login=login)
    node = d["node"]
    if not target:
        return dict(error="请先关联 Usage 账号，或使用 Cube ID 首次登录 Usage")
    cur.execute(
        """SELECT i.id,i.uid,i.name,i.state,i.first_us,i.last_us,o.subject,g.account
        FROM node_identity i LEFT JOIN identity_owner o ON o.node_uuid=i.node_uuid AND o.identity_id=i.id
        LEFT JOIN portal_grant g ON g.node_uuid=i.node_uuid AND g.identity_id=i.id AND g.account=%s
        WHERE i.node_uuid=%s ORDER BY i.uid,i.id""",
        (target, sources[node]),
    )
    rows = []
    for key, number, name, status, first, last, owner, grant in cur.fetchall():
        if owner and owner != uid:
            continue
        state = "record" if owner and grant else "past" if owner else "free"
        rows.append(
            dict(
                id=key,
                node_uuid=sources[node],
                label=f"{name} · UID {number} · {status} · {key}",
                state=state,
                first=int(first or 0) // 1000000,
                last=int(last or 0) // 1000000,
            )
        )
    if op == "list":
        return dict(rows=rows)
    row = d["expected"]
    if not any(dict(x, last=None) == dict(row, last=None) for x in rows):
        return dict(error="记录已更新")
    plan = [
        f"台账账户 {target}",
        "仅停止此记录的查询共享，保留历史归属。"
        if op == "release"
        else "关联整条历史记录并开放查询。停止共享后仍会保留历史归属。",
    ]
    if d["preview"]:
        return dict(plan=plan)
    if plan != d.get("plan"):
        return dict(error="台账账户已变化，请重新预览")
    if op == "bind":
        if row["state"] == "free":
            cur.execute(
                "INSERT INTO identity_owner(node_id,identity_id,subject) VALUES(%s,%s,%s)",
                (node, d["id"], uid),
            )
        cur.execute(
            "INSERT IGNORE INTO portal_grant(node_id,account,identity_id) VALUES(%s,%s,%s)",
            (node, target, d["id"]),
        )
    elif op == "release":
        cur.execute(
            "DELETE FROM portal_grant WHERE node_id=%s AND account=%s AND identity_id=%s",
            (node, target, d["id"]),
        )
    else:
        return dict(error="无效操作")
    return dict(ok=True)
