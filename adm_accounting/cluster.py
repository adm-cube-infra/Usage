"""Node selection, scoped cluster totals and trusted identity joins."""

import csv, io, json, re, time

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import os

from flask import abort, g, request, render_template, jsonify, Response
from . import auth
from .core import SECOND, union_duration
from .database import connect
from .sparse import OBSERVATIONS
from .report import Filters, session_index, DEFAULT_EXCLUDED_USERS


def change_node(cur):
    node = request.form.get("node", "")
    if "cube_scope" in g and node not in g.cube_scope:
        abort(403)
    label = request.form.get("label", "").strip()
    if not re.fullmatch("[a-z][a-z0-9]{0,15}", node) or not 1 <= len(label) <= 80:
        raise ValueError(
            "节点标识应为小写字母开头的 1–16 位英文或数字，名称最长 80 字。"
        )
    generation = request.form.get("version")
    if generation is None:
        raise ValueError("请先按 IAM 登记信息准备采集连接。")
    enabled = request.form.get("enabled") == "1"
    if enabled:
        with connect("report", node=node) as report, report.cursor() as verify:
            verify.execute("SELECT 1 FROM identity LIMIT 1")
    cur.execute(
        """UPDATE cluster_node SET label=%s, enabled=%s,generation=generation+1
        WHERE node_id=%s AND instance_uuid=%s AND generation=%s AND NOT retired""",
        (label, enabled, node, request.form.get("node_uuid"), int(generation)),
    )
    if not cur.rowcount:
        abort(409)


def link_native(subject, scope):
    """Honor confirmed ownership and stopped sharing; never adopt historical UIDs."""
    from .cube import ISSUER

    if not ISSUER or not scope or not subject:
        return
    with connect("portal") as db, db.cursor() as cur:
        # Use the same lock order as manual binding and source changes.
        cur.execute("SELECT sources FROM cube_scope WHERE id=1 FOR SHARE")
        sources = json.loads(cur.fetchone()[0])
        if not isinstance(sources, dict):
            return
        cur.execute("SELECT name FROM portal_account WHERE issuer=%s AND subject=%s AND enabled FOR UPDATE",
                    (ISSUER, subject))
        account = cur.fetchone()
        if not account:
            return
        cur.execute("""SELECT i.node_id,i.node_uuid,i.id FROM node_native_identity p
            JOIN node_identity i ON i.node_uuid=p.node_uuid AND i.id=p.identity_id
              AND i.uid=p.uid AND BINARY i.name=BINARY p.name AND i.first_us=p.first_us
            JOIN cluster_node n ON n.instance_uuid=i.node_uuid AND n.node_id=i.node_id
            WHERE p.subject=%s AND n.enabled AND NOT n.retired AND i.state='active'
              AND NOT EXISTS (SELECT 1 FROM identity_owner o
                              WHERE o.node_uuid=i.node_uuid AND o.identity_id=i.id)
              AND NOT EXISTS (SELECT 1 FROM node_identity prior
                              WHERE prior.node_uuid=i.node_uuid AND prior.uid=i.uid AND prior.id<>i.id)
            ORDER BY i.node_uuid,i.id""", (subject,))
        for node, instance, identity in cur.fetchall():
            if node not in scope or sources.get(node) != instance:
                continue
            cur.execute("INSERT INTO identity_owner(node_id,identity_id,subject) VALUES(%s,%s,%s)",
                        (node, identity, subject))
            cur.execute("SELECT 1 FROM portal_grant WHERE node_uuid=%s AND account=%s AND identity_id=%s",
                        (instance, account[0], identity))
            if not cur.fetchone():
                cur.execute("INSERT INTO portal_grant(node_id,account,identity_id) VALUES(%s,%s,%s)",
                            (node, account[0], identity))
        db.commit()


def visible_nodes():
    with connect("portal", autocommit=True) as db, db.cursor() as cur:
        # Determine global role before per-node managers are elevated for a single report.
        history = request.args.get("history") == "1"
        if history and g.principal[1] != "admin":
            abort(403)
        g.history = history
        if history:
            # Global admins can inspect retired nodes. Header links must still
            # target enabled, in-scope nodes, even when history is empty.
            cur.execute("SELECT node_id FROM cluster_node WHERE enabled AND NOT retired ORDER BY node_id")
            g.nav_nodes = [row[0] for row in cur.fetchall()
                           if "cube_scope" not in g or row[0] in g.cube_scope]
        cur.execute(
            "SELECT node_id,label,instance_uuid,retired FROM cluster_node "
            "WHERE IF(%s,retired,enabled AND NOT retired) ORDER BY node_id", (history,)
        )
        rows = [row for row in cur.fetchall() if history or "cube_scope" not in g or row[0] in g.cube_scope]
        g.node_uuids = {k: uid for k, _, uid, _ in rows}
        g.retired_nodes = {k for k, _, _, retired in rows if retired}
        nodes = {k: label + (" · 已移除" if retired else "") for k, label, _, retired in rows}
        if g.principal[1] == "admin":
            g.managed = set(nodes)
            return nodes
        g.managed = g.get("managed", set()) & nodes.keys()
        cur.execute(
            "SELECT DISTINCT node_uuid FROM portal_grant WHERE account=%s",
            (g.principal[0],),
        )
        granted = {r[0] for r in cur.fetchall()}
        allowed = g.managed | {n for n, uid in g.node_uuids.items() if uid in granted}
        return {k: v for k, v in nodes.items() if k in allowed}


def select_node(role):
    g.usage_global_admin = g.principal[1] == "admin"
    g.nodes = visible_nodes()
    if role == "monitor":
        g.nodes = {k: v for k, v in g.nodes.items() if k in g.managed and k not in g.retired_nodes}
    if len(request.args.getlist("node")) > 1:
        abort(400)
    node = request.args.get("node", next(iter(g.nodes), None))
    if node not in g.nodes:
        abort(403)
    if request.args.get("node_uuid", g.node_uuids[node]) != g.node_uuids[node]:
        abort(409)
    g.node = node
    if node in g.managed:
        g.principal = g.principal[0], "admin"


def live_status(node, uid):
    try:
        value = json.loads((Path("/run/adm-live") / node / "snapshot.json").read_text())
        if value.get("node_uuid") == uid and 0 <= time.time() - value["at_us"] / SECOND <= 10:
            return "在线" if value["writer"]["db"] == "ok" else "写入异常"
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return "离线"


def node_totals(node, f, admin, instance):
    """Use verified ownership only. A personal grant is a read right, not proof of ownership."""
    with connect("report", node=node, autocommit=True) as db, db.cursor() as cur:
        clause = (
            ""
            if admin
            else """AND EXISTS(SELECT 1 FROM portal_grant p
            WHERE p.node_uuid=%s AND p.identity_id=i.id AND p.account=%s)"""
        )
        cur.execute(
            """SELECT i.id,i.uid,i.name,o.subject FROM identity i LEFT JOIN identity_owner o
            ON o.node_uuid=%s AND o.identity_id=i.id WHERE i.first_us<%s AND i.last_us>=%s """
            + clause,
            [instance, f.stop, f.start] + ([] if admin else [instance, g.principal[0]]),
        )
        ids = {
            k: (uid, name, sub)
            for k, uid, name, sub in cur.fetchall()
            if not admin or (uid and name not in DEFAULT_EXCLUDED_USERS)
        }
        if not ids:
            return []
        slots = ",".join(["%s"] * len(ids))
        cur.execute(
            f"""SELECT /*+ MAX_EXECUTION_TIME(15000) */ identity_id,
            SUM(IF(metric_type=1 AND device_id='',integral,NULL)),
            SUM(IF(metric_type=7 AND device_id<>'',integral,NULL)),
            MAX(IF(metric_type=14 AND device_id='',high_value,NULL))
            FROM {OBSERVATIONS} AS m WHERE bucket_us>=%s AND bucket_us<%s AND bucket_us+span_us<=%s
            AND identity_id IN ({slots}) AND metric_type IN (1,7,14) GROUP BY identity_id""",
            [f.start, f.stop, f.stop, *ids],
        )
        metrics = {k: (cpu, gpu, ram) for k, cpu, gpu, ram in cur.fetchall()}
        from dataclasses import replace

        sessions = session_index(cur, replace(f, users=tuple(ids)))
        cur.execute(
            "SELECT SUM(covered_us) FROM provider_health WHERE provider='login' AND bucket_us>=%s AND bucket_us+span_us<=%s",
            (f.start, f.stop),
        )
        observed = bool(cur.fetchone()[0])
    groups = {}
    for key, (uid, name, subject) in ids.items():
        owner = subject or f"{instance}:{key}"
        row = groups.setdefault(
            owner,
            dict(
                owner=owner,
                names=set(),
                uids=set(),
                cpu=None,
                gpu=None,
                ram=None,
                intervals=[],
            ),
        )
        row["names"].add(name)
        row["uids"].add(str(uid))
        if key in metrics:
            cpu, gpu, ram = metrics[key]
            for field, val in (("cpu", cpu), ("gpu", gpu)):
                if val is not None:
                    row[field] = (row[field] or 0) + int(val)
            if ram is not None:
                row["ram"] = max(ram, row["ram"] or 0)
        row["intervals"].extend((a, b) for a, b, _ in sessions.get(key, []))
    for row in groups.values():
        spans = row.pop("intervals")
        row["login"] = (
            union_duration(spans, f.start, f.stop) if spans or observed else None
        )
    return list(groups.values())


def aggregate(details):
    by_person = {}
    for node, row in details:
        total = by_person.setdefault(
            row["owner"],
            dict(
                names=set(),
                uids=set(),
                nodes=set(),
                cpu=None,
                gpu=None,
                login=None,
                ram=None,
                owner=row["owner"],
            ),
        )
        total["nodes"].add(node)
        total["names"].update(row["names"])
        total["uids"].update(row["uids"])
        for key in ("cpu", "gpu", "login"):
            if row[key] is not None:
                total[key] = (total[key] or 0) + row[key]
        if row["ram"] is not None:
            total["ram"] = max(total["ram"] or 0, row["ram"])
    return list(by_person.values())


def setup(app):
    from .web import protect_sheet, QUERY_SLOT
    from werkzeug.datastructures import MultiDict

    zone = ZoneInfo(os.getenv("ADM_TZ", "Asia/Shanghai"))

    @app.template_filter("sample_time")
    def sample_time(value):
        return datetime.fromtimestamp(value / SECOND, zone).strftime(
            "%Y-%m-%d %H:%M:%S"
        )

    @app.post("/internal/personal-usage")
    def personal_usage():
        import hmac
        from .cube import external_role, ISSUER

        secret = Path("/run/adm/iam-summary")
        if not secret.exists() or not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(),
            b"Bearer " + secret.read_bytes().strip(),
        ):
            abort(403)
        sub = request.json["subject"]
        if not external_role(ISSUER, sub):
            abort(403)
        link_native(sub, g.cube_scope)
        with connect("portal", autocommit=True) as db, db.cursor() as cur:
            cur.execute(
                "SELECT enabled,name FROM portal_account WHERE issuer=%s AND subject=%s",
                (ISSUER, sub),
            )
            status = cur.fetchone()
            if not status or not status[0]:
                return jsonify(state="disabled" if status else "unlinked")
            account = status[1]
            cur.execute(
                """SELECT DISTINCT p.node_id,p.node_uuid FROM portal_grant p JOIN cluster_node n ON n.instance_uuid=p.node_uuid
                WHERE n.enabled AND p.account=%s""",
                (account,),
            )
            nodes = {n: uid for n, uid in cur.fetchall() if n in g.cube_scope}
        g.principal = (account, "user")
        if not nodes:
            return jsonify(state="no_nodes")
        today = datetime.now(zone).date()
        f = Filters.from_args(
            MultiDict(dict(start=str(today - timedelta(days=6)), end=str(today))), zone
        )
        if not QUERY_SLOT.acquire(blocking=False):
            abort(429)
        try:
            # A read grant for a colleague's record does not make it the viewer's usage.
            totals = aggregate(
                [
                    (node, row)
                    for node in nodes
                    for row in node_totals(node, f, False, nodes[node])
                    if row["owner"] == sub
                ]
            )
        finally:
            QUERY_SLOT.release()
        if not totals:
            return jsonify(state="empty")
        row = totals[0]
        return jsonify(
            state="ok",
            **{
                key: None
                if row[key] is None
                else round(row[key] / (2**30 if key == "ram" else 3600 * SECOND), 6)
                for key in ("cpu", "gpu", "ram", "login")
            },
        )

    @app.get("/cluster")
    @app.get("/cluster/api/summary")
    @app.get("/cluster/export/csv")
    def overview():
        response = auth.require_session("portal", request.path != "/cluster")
        if response is not None:
            return response
        nodes = visible_nodes()
        if not nodes and not g.history:
            abort(403)
        if len(request.args.getlist("node")) > 1:
            abort(400)
        export = request.path.endswith("/csv")
        selected = request.args.get("node", "")
        if selected and selected not in nodes:
            abort(403)
        if export:
            nodes = {k: v for k, v in nodes.items() if k in g.managed}
            if not nodes or (selected and selected not in nodes):
                abort(403)
        included = [selected] if selected else list(nodes)
        today = datetime.now(zone).date()
        start = request.args.get("start", str(today - timedelta(days=6)))
        end = request.args.get("end", str(today))
        f = Filters.from_args(MultiDict(dict(start=start, end=end)), zone)
        if f.stop - f.start > 366 * 86400 * SECOND:
            raise ValueError("集群汇总最多查询 366 天。")
        if not QUERY_SLOT.acquire(blocking=False):
            abort(429)
        try:
            details = [
                (node, row)
                for node in included
                for row in node_totals(node, f, node in g.managed, g.node_uuids[node])
            ]
        finally:
            QUERY_SLOT.release()
        order = request.args.get("sort", "cpu")
        if order not in ("cpu", "gpu", "ram", "login"):
            abort(400)

        def fmt(row, node):
            def num(key):
                value = row[key]
                return (
                    round(value / (2**30 if key == "ram" else 3600 * SECOND), 6)
                    if value is not None
                    else None
                )

            return dict(
                node=node,
                node_uuid=", ".join(g.node_uuids[n] for n in node.split(", ")),
                name=" / ".join(sorted(row["names"])),
                uid=", ".join(sorted(row.get("uids", []))),
                ref=row["owner"][:8]
                if ":" not in row["owner"]
                else row["owner"].split(":")[1][:8],
                **{k: num(k) for k in ("cpu", "gpu", "ram", "login")},
            )

        totals = [fmt(x, ", ".join(sorted(x["nodes"]))) for x in aggregate(details)]
        totals.sort(
            key=lambda x: (x[order] is None, -(x[order] or 0), x["name"], x["ref"])
        )
        records = [fmt(row, n) for n, row in details]
        if export:
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow(
                [
                    "范围",
                    "开始",
                    "结束",
                    "节点",
                    "节点 UUID",
                    "名称",
                    "UID",
                    "身份标识",
                    "CPU 核小时",
                    "GPU 卡小时",
                    "RAM 峰值 GiB",
                    "登录节点小时",
                ]
            )
            for title, rows in [("汇总", totals), ("明细", records)]:
                for row in rows:
                    writer.writerow(
                        [title, start, end]
                        + [
                            "N/A" if x is None else protect_sheet(x, True)
                            for x in row.values()
                        ]
                    )
            return Response(
                "\ufeff" + output.getvalue(),
                mimetype="text/csv",
                headers={"Content-Disposition": "attachment; filename=cube-usage.csv"},
            )
        data = dict(
            nodes=nodes,
            selected=selected,
            start=start,
            end=end,
            sort=order,
            totals=totals,
            records=records,
            node_uuids={n: g.node_uuids[n] for n in included},
            status={n: "已移除" if n in g.retired_nodes else live_status(n, g.node_uuids[n])
                    for n in included if n in g.managed},
        )
        if request.path.endswith("summary"):
            return jsonify(data)
        return render_template("cluster.html", account_menu=True, **data)
