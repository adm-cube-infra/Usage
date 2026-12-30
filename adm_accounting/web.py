"""Portal, reports and monitoring share one Web application."""

import csv
import io
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby, islice
from pathlib import Path
from zoneinfo import ZoneInfo

import pymysql
from flask import (
    Blueprint,
    Flask,
    abort,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
)
from flask import send_file, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

from . import auth, cube
from flask import g
from .core import GIB, SECOND, Metric
from .database import connect
from .sparse import OBSERVATIONS
from .report import (
    CSV_LIMIT,
    GPU_METRICS,
    GPU_SCOPES,
    GRANULARITIES,
    MAX_PAGES,
    OPTIONS,
    PAGE_SIZES,
    SCOPES,
    Filters,
)
from .report import DEFAULT_EXCLUDED_USERS, choices, epoch, history_rows, local_string

STATIC = Path(__file__).parent / "static"
QUERY_SLOT = threading.BoundedSemaphore(1)
FILE_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
REPORT_DEFINITION = (
    "起始时刻包含，结束时刻排除。结束时间留空时包含整个结束日。资源汇总采用查询区间内的完整基础桶。"
    "工作日为周一至周五，工作时间为当地 08:00 至 18:00（含起点）。"
    "ISO 周从周一开始。覆盖 % 为该指标的有效观测时长除以筛选后纳入的统计时长。"
    "例如统计 10 小时，有效观测 8 小时，覆盖为 80%。平均值按有效观测时长加权。"
    "N/A 表示暂无可用观测，0 表示观测到零。",
    "CPU 100% 相当于一个逻辑核心。"
    "普通用户的系统 cron CPU 从补采启用时并入用户 CPU，cron RAM 估算另列。"
    "跨 RAM 口径的分组采用新口径数据，覆盖率对应纳入的时段。"
    "峰值为采样峰值。显存按设备归属，不包含厂商保留量。",
    "SM 综合每 5 秒汇总一次，完整窗口中每次正常查询无新样本时按推定空闲计 0%，总和除以 5。"
    "GPU 的 SM 实测与整卡独占推断分别展示。存在多个进程或共享时，只使用可以可靠归属的观测。"
    "用户汇总按所选 GPU 的共同有效观测计算平均占用与显存合计。一张卡占用全程为 100%，两张为 200%。"
    "占用表示观察到 GPU 上下文，设备利用率在 GPU 明细中展示。",
    "登录时长对观测到的会话先裁剪再取并集。会话异常结束时，以最后确认时间为下界。",
)


def create_app(role=None):
    role = role or os.environ.get("ADM_ROLE", "web")
    if role not in {"web", "portal", "report", "monitor"}:
        raise ValueError("invalid service role")
    zone = ZoneInfo(os.environ.get("ADM_TZ", "Asia/Shanghai"))
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    app.config["MAX_FORM_MEMORY_SIZE"] = 16 * 1024
    app.config["FOOTER_TEXT"] = os.getenv("ADM_FOOTER_TEXT", "")
    app.jinja_env.globals["server_ms"] = lambda: time.time_ns() // 1000000
    app.config["HOST_LABEL"] = os.environ.get("ADM_SERVER", "ADM Cube")
    expected = os.environ.get("ADM_HOST")
    if expected:
        from .cube import BROWSER_SSO
        app.config["TRUSTED_HOSTS"] = [expected,*BROWSER_SSO]
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    app.url_map.strict_slashes = False
    if role in {"web", "portal"}:
        from .bindings import handle
        app.add_url_rule("/internal/cube-bindings", "cube_bindings", handle, methods=["POST"])

    def binary_request():
        route = request.path
        return any(fragment in route for fragment in ("/api", "/export", "/live")) or (
            request.headers.get("Upgrade", "").lower() == "websocket"
        )

    @app.before_request
    def access():
        service = role
        if role == "web":
            service = request.blueprint or request.path.lstrip("/").partition("/")[0]
        if service in {"report", "monitor"}:
            return auth.require_session(service, binary_request())

    @app.after_request
    def headers(response):
        response.headers["X-Cube-Time"] = str(time.time_ns() // 1000000)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        avatar = " " + g.avatar_portal if response.mimetype == "text/html" and g.get("avatar_portal") else ""
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
            f"connect-src 'self'{avatar}; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        return response

    @app.errorhandler(pymysql.MySQLError)
    def database_failure(exc):
        app.logger.warning(
            "Database unavailable or query interrupted (%s)",
            getattr(exc, "args", [None])[0],
        )
        return error_content("服务暂时无法完成请求，请稍后重试。", 503)

    @app.errorhandler(ValueError)
    def invalid_args(exc):
        return error_content(str(exc), 400)

    @app.errorhandler(401)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    @app.errorhandler(429)
    def request_error(error):
        text = {
            401: "请先登录。",
            403: "请求未获授权。",
            404: "页面不存在。",
            413: "请求内容超过大小限制。",
            429: "请求过于频繁，请稍后重试。",
        }
        return error_content(text[error.code], error.code)

    def error_content(message, status):
        if binary_request():
            return jsonify(error=message), status
        return render_template("error.html", message=message), status

    @app.template_filter("display")
    def display(value):
        if value is None:
            return "N/A"
        if isinstance(value, (float, Decimal)):
            return f"{value:,.4f}".rstrip("0").rstrip(".")
        return value

    if role in {"web", "portal"}:
        add_portal(app)
    if role in {"web", "report"}:
        report = Blueprint("report", __name__)
        add_report(report, zone)
        app.register_blueprint(report)
    if role in {"web", "monitor"}:
        monitor = Blueprint("monitor", __name__)
        add_monitor(monitor, zone)
        app.register_blueprint(monitor)
    return app


def add_portal(app):
    def with_csrf_cookie(response, cookie):
        response.set_cookie(
            auth.CSRF, cookie, secure=True, httponly=True, samesite="Lax", path="/"
        )
        return response

    def page(template="portal.html", status=200, **details):
        cookie, token = auth.csrf_token()
        response = make_response(
            render_template(template, csrf=token, **details), status
        )
        return with_csrf_cookie(response, cookie)

    cube.setup(app, page)
    from . import cluster

    cluster.setup(app)

    @app.get("/assets/<name>")
    def assets(name):
        if name not in {"style.css", "account-menu.js", "ui.js"}:
            abort(404)
        return send_from_directory(STATIC, name)

    @app.get("/")
    def index():
        identity = auth.lookup("portal")
        g.principal = identity
        if identity and g.get("external"):
            cluster.link_native(g.get("cube_subject"), g.get("cube_scope"))
        return page(
            nodes=cluster.visible_nodes() if identity else {},
            identity=identity,
            account_menu=bool(identity),
            registration=not identity and cube.registered(),
            next_url=auth.safe_next(request.args.get("next")),
        )

    @app.post("/auth/login")
    def login():
        auth.require_csrf()
        name, password = (
            request.form.get("username", ""),
            request.form.get("password", ""),
        )
        next_url = auth.safe_next(request.form.get("next"))
        if len(name) > 64 or len(password) > 256:
            abort(400)
        token, code = auth.authenticate(
            name, password, request.remote_addr or "unknown"
        )
        if code != 200:
            errors = {
                401: "用户名或密码不正确。",
                429: "尝试次数过多，请五分钟后重试。",
                503: "登录服务暂未就绪。",
            }
            return page(
                identity=None,
                next_url=next_url,
                status=code,
                notice=errors[code],
                registration=cube.registered(),
            )
        return auth.signed_in(token, next_url)

    @app.get("/auth/api/session")
    def check_session():
        auth.require_session("portal", True)
        return jsonify(subject=g.get("cube_subject")), {"Cache-Control": "no-store"}

    @app.get("/auth/api/csrf")
    def issue_csrf():
        auth.require_session("portal", True)
        cookie, token = auth.csrf_token()
        return with_csrf_cookie(jsonify(csrf=token), cookie)

    @app.post("/auth/logout")
    def logout():
        auth.require_csrf()
        auth.revoke(logout=True)
        response = redirect("/", code=303)
        response.delete_cookie(
            auth.SESSION, secure=True, httponly=True, samesite="Lax", path="/"
        )
        response.delete_cookie(
            auth.CSRF, secure=True, httponly=True, samesite="Lax", path="/"
        )
        return response

    @app.route("/auth/password", methods=("GET", "POST"))
    def password():
        if denied := auth.require_session("portal", False):
            return denied
        if g.get("external"):
            abort(403)
        if request.method == "GET":
            return page("password.html")
        auth.require_csrf()
        old, new, confirm = (
            request.form.get(key, "") for key in ("old", "new", "confirm")
        )
        if len(old) > 256 or not auth.password_policy(new) or new != confirm:
            return page(
                "password.html",
                status=400,
                notice="新密码须为 10–256 个字符，并与确认值一致。",
            )
        identity = auth.lookup("portal")
        if identity is None:
            abort(401)
        if not auth.change_password(identity[0], old, new):
            return page("password.html", status=400, notice="原密码不正确。")
        response = redirect("/?changed=1", code=303)
        response.delete_cookie(
            auth.SESSION, secure=True, httponly=True, samesite="Lax", path="/"
        )
        response.delete_cookie(
            auth.CSRF, secure=True, httponly=True, samesite="Lax", path="/"
        )
        return response


def protect_sheet(value, csv_mode=False):
    if not isinstance(value, str):
        return value
    if (
        csv_mode
        and value
        and (value[0] in "\t\r\n" or value.lstrip().startswith(("=", "+", "-", "@")))
    ):
        return "'" + value
    return value


def definitions(personal):
    if not personal:
        return REPORT_DEFINITION
    return (
        "计算范围仅包含分配给你的记录。起始时刻包含，结束时刻排除。时间留空时包含整个结束日。",
        "CPU 100% 相当于一个逻辑核心。平均值按有效观测时长加权。N/A 表示暂无有效观测。",
        REPORT_DEFINITION[-1],
    )


def report_metadata(f, personal=False):
    start_day, start_clock = local_string(f.start, f.zone).split()
    end_day, end_clock = local_string(f.stop, f.zone).split()
    return [
        ("服务器", g.nodes[g.node]),
        ("节点 UUID", g.node_uuids[g.node]),
        ("生成时间", datetime.now(f.zone).isoformat(timespec="seconds")),
        ("开始日期", start_day),
        ("开始时间（含）", start_clock),
        ("结束日期", end_day),
        ("结束时间（不含）", end_clock),
        ("时区", str(f.zone)),
        ("粒度", GRANULARITIES[f.granularity]),
        ("日期筛选", "周一至周五" if f.workdays else "全部日期"),
        ("时段筛选", "08:00–18:00" if f.workhours else "全天"),
        ("报表", SCOPES[f.scope]),
        (
            "指标",
            "、".join(OPTIONS[k] for k in f.metrics)
            or ("默认" if f.default_metrics else "未选择"),
        ),
        *[("口径", line) for line in definitions(personal)],
    ]


def report_sections(rows):
    for period, group in groupby(rows, key=lambda row: row.period):
        yield period, [row.values for row in group]


def export_report(f, rows, format):
    metadata = report_metadata(f)
    sections = list(report_sections(rows)) or [(None, [])]
    if format == "csv":
        stream = io.StringIO(newline="")
        stream.write("\ufeff")
        writer = csv.writer(stream)
        for row in metadata:
            writer.writerow([protect_sheet(field, True) for field in row])
        for period, records in sections:
            writer.writerow([])
            if period:
                writer.writerow([period])
            writer.writerow(f.headers())
            for row in records:
                writer.writerow(
                    [
                        "N/A" if value is None else protect_sheet(value, True)
                        for value in row
                    ]
                )
        file = io.BytesIO(stream.getvalue().encode())
    else:
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell

        wb = Workbook(write_only=True)

        def write(sheet, row):
            cells = []
            for value in row:
                cell = WriteOnlyCell(sheet, value=value if value is not None else "N/A")
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cells.append(cell)
            sheet.append(cells)

        sheet = wb.create_sheet("台账")
        for row in metadata:
            write(sheet, row)
        for period, records in sections:
            sheet.append([])
            if period:
                write(sheet, [period])
            write(sheet, f.headers())
            for row in records:
                write(sheet, row)
        file = tempfile.TemporaryFile()
        wb.save(file)
        file.seek(0)
    return send_file(
        file,
        mimetype=FILE_TYPES[format],
        as_attachment=True,
        download_name=f"adm-accounting-{f.scope}.{format}",
        max_age=0,
    )


def add_report(app, zone):
    def preview(f):
        if not f.has_metrics or f.missing_required_selection:
            return [], False, ()
        offset = (f.page - 1) * f.page_size
        last_visible = min(f.page + 2, MAX_PAGES)
        limit = last_visible * f.page_size + int(last_visible < MAX_PAGES)
        if not QUERY_SLOT.acquire(blocking=False):
            abort(429)
        try:
            data = list(islice(history_rows(f, "report", limit), offset, limit))
        finally:
            QUERY_SLOT.release()
        last_seen = min(
            last_visible, (offset + len(data) + f.page_size - 1) // f.page_size
        )
        nearby = sorted({1, f.page, *range(max(2, f.page - 2), last_seen + 1)})
        pages = []
        for page in nearby:
            if pages and page > pages[-1] + 1:
                pages.append(None)
            pages.append(page)
        if offset + len(data) > last_visible * f.page_size:
            pages.append(None)
        return (
            data[: f.page_size],
            f.page < MAX_PAGES and len(data) > f.page_size,
            pages,
        )

    @app.get("/report/")
    def index():
        f = cube.narrow(Filters.from_args(request.args, zone))
        personal = g.principal[1] != "admin"
        users, devices = ({}, {}) if personal else choices("report")
        if personal and not f.users:
            return redirect("/", 303)
        queried = request.args.get("query") == "1" and f.has_metrics
        rows, more, pages = preview(f) if queried else ([], False, ())
        start_date = local_string(f.start, zone)[:10]
        end_date = local_string(f.stop if f.end_time else f.stop - SECOND, zone)[:10]
        return render_template(
            "report.html",
            f=f,
            users=users,
            devices=devices,
            sections=list(report_sections(rows)),
            row_count=len(rows),
            more=more,
            pages=pages,
            page_sizes=PAGE_SIZES,
            queried=queried,
            account_menu=True,
            start_date=start_date,
            end_date=end_date,
            granularities=GRANULARITIES,
            scopes={"users": "我的资源用量", "login": "我的登录统计"}
            if personal
            else {k:v for k,v in SCOPES.items() if devices or k not in ("gpu","devices")},
            metrics={k: OPTIONS[k] for k in ("cpu", "ram", "login")}
            if personal
            else {k:v for k,v in OPTIONS.items() if devices or k not in GPU_METRICS},
            personal=personal,
            gpu_metrics=GPU_METRICS,
            gpu_scopes=GPU_SCOPES,
            default_excluded_users=DEFAULT_EXCLUDED_USERS,
            definitions=definitions(personal),
            headers=f.headers(),
        )

    @app.get("/report/assets/<path:name>")
    def assets(name):
        if name not in {
            "style.css",
            "report.js",
            "table-sort.js",
            "vendor/flatpickr.min.js",
            "vendor/flatpickr.min.css",
            "vendor/flatpickr.zh.js",
        }:
            abort(404)
        return send_from_directory(STATIC, name)

    @app.get("/report/api/preview")
    def json_preview():
        f = cube.narrow(Filters.from_args(request.args, zone))
        rows, more, _ = preview(f)
        result = [
            [float(v) if isinstance(v, Decimal) else v for v in row.values]
            for row in rows
        ]
        return jsonify(
            columns=f.headers(),
            rows=result,
            periods=[row.period for row in rows],
            page=f.page,
            page_size=f.page_size,
            more=more,
            metadata=report_metadata(f, g.principal[1] != "admin"),
        )

    @app.get("/report/export/<format>")
    def download(format):
        if format not in FILE_TYPES:
            abort(404)
        f = cube.narrow(Filters.from_args(request.args, zone))
        if not f.has_metrics:
            raise ValueError("请先选择当前报表的指标。")
        if f.missing_required_selection:
            raise ValueError("请先选择用户。" if not f.users else "请先选择 GPU 设备。")
        if not QUERY_SLOT.acquire(blocking=False):
            abort(429)
        try:
            rows = list(islice(history_rows(f, "report", CSV_LIMIT + 1), CSV_LIMIT + 1))
            if len(rows) > CSV_LIMIT:
                raise ValueError(
                    "导出超过 20,000 行。请缩小日期范围、筛选用户或调整粒度。"
                )
            return export_report(f, rows, format)
        finally:
            QUERY_SLOT.release()


def add_monitor(app, zone):
    @app.get("/monitor/")
    def index():
        return render_template(
            "monitor.html",
            zone=str(zone),
            account_menu=True,
            default_excluded_users=DEFAULT_EXCLUDED_USERS,
        )

    @app.get("/monitor/assets/<path:name>")
    def assets(name):
        if name not in {
            "style.css",
            "monitor.js",
            "table-sort.js",
            "vendor/chart.umd.min.js",
        }:
            abort(404)
        return send_from_directory(STATIC, name)

    @app.get("/monitor/api/live")
    def live():
        now = auth.clock()
        try:
            path = Path("/run/adm-live") / g.node / "snapshot.json"
            with path.open() as stream:
                payload = json.load(stream)
                if payload.get("node_uuid") != g.node_uuids[g.node]:
                    raise ValueError("快照来自其他节点")
        except (OSError, ValueError):
            return jsonify(stale=True, reason="暂无采集器快照。"), 503
        stale_secs = int(os.environ.get("ADM_LIVE_STALE_SECONDS", "10"))
        payload["stale"] = not 0 <= now - payload["at_us"] <= stale_secs * SECOND
        for name, provider in payload["providers"].items():
            stale = max(stale_secs, 3 * provider["interval"]) * SECOND
            last = payload["live"].get(name, {}).get("at_us", provider["at_us"])
            provider["stale"] = bool(provider["error"]) or not 0 <= now - last <= stale
        return jsonify(payload)

    @app.get("/monitor/api/history")
    def history():
        hours = int(request.args.get("hours", "6"))
        uid, device, metric = (
            request.args.get(key, "") for key in ("user", "device", "metric")
        )
        kinds = {
            "cpu": (Metric.CPU if uid else Metric.HOST_CPU, 1 if uid else 1000),
            "ram": (Metric.RAM if uid else Metric.HOST_RAM, GIB),
            "ram_legacy": (Metric.RAM_WITH_RECLAIMABLE_SLAB, GIB),
            "cron_ram": (Metric.CRON_RAM, GIB),
            "device_busy": (Metric.GPU_BUSY, 1000),
            "vram": (Metric.VRAM, GIB),
            "combined": (Metric.GPU_SM_COMBINED, 1000),
            "sm": (Metric.GPU_SM, 1000),
            "exclusive": (Metric.GPU_INFERRED, 1000),
        }
        if hours not in (1, 6, 24, 72, 168) or metric not in kinds:
            raise ValueError("请选择有效的历史范围与指标。")
        kind, scale = kinds[metric]
        stop = datetime.now(zone)
        start = stop - timedelta(hours=hours)
        # Rising display duration uses coarser time groups but continues to read only base facts.
        cadence = (60 if hours <= 24 else 600) * SECOND
        with connect("monitor", autocommit=True) as db, db.cursor() as cur:
            if not uid and metric in {"ram_legacy", "cron_ram", "sm", "combined", "exclusive"}:
                return jsonify(points=[])
            cur.execute(
                f"""SELECT /*+ MAX_EXECUTION_TIME(8000) */ bucket_us DIV %s AS k,
                SUM(integral),SUM(valid_us) FROM {OBSERVATIONS if uid else "metric"} AS m WHERE bucket_us >= %s AND bucket_us < %s
                AND identity_id=%s AND device_id=%s AND metric_type=%s GROUP BY k ORDER BY k""",
                (cadence, epoch(start), epoch(stop), uid, device, int(kind)),
            )
            values = dict(
                (k, (integral, valid)) for k, integral, valid in cur.fetchall()
            )
        points = []
        for key in range(epoch(start) // cadence, epoch(stop) // cadence + 1):
            integral, valid = values.get(key, (None, 0))
            value = (
                None
                if integral is None or not valid
                else float(integral / valid / scale)
            )
            if value is not None and metric == "cpu" and uid:
                value *= 100
            points.append([key * cadence // 1000, value])
        return jsonify(points=points, zone=str(zone), cadence=cadence // SECOND)
