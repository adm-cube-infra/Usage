"""On-demand calendar rollups from base facts and exact session interval union."""
import os
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import cached_property
from itertools import groupby
from operator import itemgetter
from zoneinfo import ZoneInfo

from .core import GIB, SECOND, Flag, Metric, union_duration
from .database import connect

GRANULARITIES = {"base": "基础桶", "hour": "小时", "day": "日", "week": "ISO 周",
                 "month": "月", "year": "年", "total": "区间汇总"}
SCOPES = {"users": "用户资源汇总", "gpu": "用户 × GPU 明细", "devices": "GPU 整卡",
          "login": "登录统计", "health": "采集覆盖"}
OPTIONS = {"cpu": "CPU", "ram": "RAM", "login": "登录", "gpu": "GPU 利用率",
           "vram": "显存", "occupied": "GPU 占用", "coverage": "覆盖质量"}
GPU_METRICS = {"gpu", "vram", "occupied"}
GPU_SCOPES = {"users", "gpu", "devices"}
USAGE_METRICS = {"users": set(OPTIONS) - {"coverage"}, "gpu": GPU_METRICS, "devices": {"gpu", "vram"},
                 "login": {"login"}, "health": set()}
FLAG_TEXT = {
    Flag.ESTIMATED: "采样估算", Flag.UNSUPPORTED: "接口不支持", Flag.UNATTRIBUTED: "部分或全部无法归属",
    Flag.FAILED: "采集失败", Flag.RESET: "计数器基线重置", Flag.GAP: "采集中断",
    Flag.CLOCK: "墙钟调整", Flag.PARTIAL: "覆盖不完整", Flag.INFERRED: "独占推断",
    Flag.IDLE_ESTIMATE: "含推定空闲",
    Flag.IDENTITY: "账户身份待核对", Flag.RAM_LEGACY: "RAM 旧口径",
}
CSV_LIMIT = 20_000
PREVIEW_SIZE = 200
PAGE_SIZES = (20, 50, 100, PREVIEW_SIZE)
MAX_PAGES = 100
TX_LIMIT = 120000


def default_excluded_users():
    names = os.environ.get("ADM_DEFAULT_EXCLUDED_USERS", "").split(",")
    return tuple(name for value in names if (name := value.strip()))


def epoch(value):
    return int(value.timestamp() * SECOND)


def zone_datetime(timestamp, zone):
    return datetime.fromtimestamp(timestamp / SECOND, zone)


@dataclass(frozen=True)
class Filters:
    start: int
    stop: int
    granularity: str
    scope: str
    users: tuple
    devices: tuple
    metrics: tuple
    zone: ZoneInfo
    page: int
    start_time: str = ""
    end_time: str = ""
    workdays: bool = False
    workhours: bool = False
    selection_submitted: bool = False
    page_size: int = PREVIEW_SIZE

    @classmethod
    def from_args(cls, args, zone):
        today = datetime.now(zone).date()
        try:
            start = date.fromisoformat(args.get("start", today.isoformat()))
            end = date.fromisoformat(args.get("end", today.isoformat()))
            start_time, end_time = (args.get(name, "") for name in ("start_time", "end_time"))
            begin = time.fromisoformat(start_time) if start_time else time.min
            finish = time.fromisoformat(end_time) if end_time else time.min
            if any(t.tzinfo or t.microsecond for t in (begin, finish)):
                raise ValueError
            if not end_time:
                end += timedelta(days=1)
            start_dt, end_dt = datetime.combine(start, begin, zone), datetime.combine(end, finish, zone)
            granularity = args.get("grain", "total")
            scope = args.get("scope", "users")
            page = int(args.get("page", "1"))
            page_size = int(args.get("page_size", PREVIEW_SIZE))
            if (not start_dt < end_dt or end_dt - start_dt > timedelta(days=3660) or start.year < 2000
                    or granularity not in GRANULARITIES or scope not in SCOPES
                    or not 1 <= page <= MAX_PAGES or page_size not in PAGE_SIZES):
                raise ValueError
            if start_dt.utcoffset() != end_dt.utcoffset():
                raise ValueError
            users = tuple(dict.fromkeys(value for value in args.getlist("user") if value))
            devices = tuple(dict.fromkeys(value for value in args.getlist("device") if value))
            if len(users) > 100 or len(devices) > 64:
                raise ValueError
            metrics = tuple(key for key in dict.fromkeys(args.getlist("metric")) if key in OPTIONS)
            return cls(epoch(start_dt), epoch(end_dt), granularity, scope, users, devices,
                       metrics, zone, page, start_time, end_time,
                       args.get("workdays") == "1", args.get("workhours") == "1",
                       args.get("selection_submitted") == "1", page_size)
        except (ValueError, OverflowError) as exc:
            raise ValueError("请核对起止日期、时间、粒度及筛选条件。结束时刻须晚于开始时刻，单次查询最多十年。") from exc

    @property
    def default_users(self):
        return not self.selection_submitted and not self.users

    @property
    def missing_required_selection(self):
        return self.selection_submitted and (not self.users or (self.show_devices and not self.devices))

    @property
    def show_devices(self):
        return self.scope in GPU_SCOPES and bool(GPU_METRICS.intersection(self.metrics) or self.default_metrics)

    @property
    def default_metrics(self):
        return not self.selection_submitted and not self.metrics

    @property
    def show_coverage(self):
        return self.default_metrics or "coverage" in self.metrics

    @cached_property
    def selected_usage(self):
        available = USAGE_METRICS[self.scope]
        return available if self.default_metrics else available.intersection(self.metrics)

    @property
    def coverage_only(self):
        return self.show_coverage and not self.selected_usage

    @property
    def has_metrics(self):
        return bool(self.selected_usage) or self.show_coverage

    @cached_property
    def windows(self):
        if not (self.workdays or self.workhours):
            return ((self.start, self.stop),)
        first = zone_datetime(self.start, self.zone).date()
        last = zone_datetime(self.stop - 1, self.zone).date()
        windows = []
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            if self.workdays and day.weekday() >= 5:
                continue
            opens = datetime.combine(day, time(8) if self.workhours else time.min, self.zone)
            left = max(self.start, epoch(opens))
            if self.workhours:
                right = min(self.stop, epoch(datetime.combine(day, time(18), self.zone)))
            else:
                right = self.stop if day == last else epoch(opens + timedelta(days=1))
            if left < right:
                if windows and windows[-1][1] == left:
                    windows[-1] = (windows[-1][0], right)
                else:
                    windows.append((left, right))
        return tuple(windows)

    def intersections(self, start, stop):
        if start >= stop:
            return
        first = bisect_right(self.windows, start, key=itemgetter(1))
        for index in range(first, len(self.windows)):
            left, right = self.windows[index]
            if left >= stop:
                break
            yield max(start, left), min(stop, right)

    def duration(self, start, stop):
        return sum(right - left for left, right in self.intersections(start, stop))

    def interval(self, key, span=0):
        zone = self.zone
        if self.granularity == "total":
            return self.start, self.stop
        if self.granularity == "base":
            return max(self.start, int(key)), min(self.stop, int(key) + int(span))
        first = datetime.fromisoformat(key).replace(tzinfo=zone)
        if self.granularity == "hour":
            following = first + timedelta(hours=1)
        elif self.granularity == "week":
            following = first + timedelta(days=7)
        elif self.granularity == "month":
            following = first.replace(day=28) + timedelta(days=4)
            following = following.replace(day=1)
        elif self.granularity == "year":
            following = first.replace(year=first.year + 1)
        else:
            following = first + timedelta(days=1)
        return max(self.start, epoch(first)), min(self.stop, epoch(following))

    def row(self, key, values):
        if len(self.visible_columns) != len(self.columns):
            values = [values[index] for index in self.visible_columns]
        if self.granularity == "total":
            return ReportRow(None, values)
        if self.granularity == "base":
            return ReportRow(local_string(int(key), self.zone), values)
        moment = datetime.fromisoformat(key)
        patterns = {"hour": "%Y-%m-%d %H:%M", "day": "%Y-%m-%d", "week": "%G-W%V",
                    "month": "%Y-%m", "year": "%Y"}
        return ReportRow(moment.strftime(patterns[self.granularity]), values)

    def wants(self, *codes):
        return self.coverage_only or any(code in self.selected_usage for code in codes)

    @cached_property
    def visible_columns(self):
        if not self.has_metrics:
            return ()
        if self.scope == "health" or (self.show_coverage and not self.coverage_only):
            return tuple(range(len(self.columns)))
        identifiers = {"用户名", "UID", "身份状态", "设备编号", "厂商", "型号"}
        quality = {"采集质量", "登录质量"}
        return tuple(index for index, label in enumerate(self.columns)
                     if label in identifiers or (label in quality or label.endswith("覆盖 %")) == self.show_coverage)

    def headers(self):
        return [self.columns[index] for index in self.visible_columns]

    @cached_property
    def columns(self):
        common = []
        if self.scope in {"users", "gpu", "login"}:
            common += ["用户名", "UID", "身份状态"]
        if self.scope in {"devices", "gpu"}:
            common += ["设备编号", "厂商", "型号"]
        login = ["登录 小时", "登录质量"]
        if self.show_coverage:
            login.insert(1, "登录采集覆盖 %")
        series = {
            "users": {
                "cpu": ["CPU 平均 %（单核）", "CPU 峰值 %（单核）", "CPU 核·小时", "CPU 覆盖 %"],
                "ram": ["RAM 平均 GiB", "RAM 峰值 GiB", "RAM 最小 GiB", "RAM GiB·小时", "RAM 覆盖 %",
                        "cron RAM 估算平均 GiB", "cron RAM 采样覆盖 %"],
                "occupied": ["GPU 平均占用 %（单卡=100%）", "GPU 占用 卡·小时", "GPU 占用覆盖 %"],
                "vram": ["显存合计均值 GiB", "显存覆盖 %"],
                "login": login,
            },
            "gpu": {
                "gpu": ["SM 实测平均 %", "SM 实测峰值 %", "SM 实测覆盖 %", "SM 忙碌等效卡·小时",
                        "SM 综合平均 %", "SM 综合峰值 %", "SM 综合覆盖 %", "SM 综合忙碌等效卡·小时",
                        "独占推断平均 %", "独占推断峰值 %", "独占推断覆盖 %", "独占推断忙碌卡·小时"],
                "vram": ["显存平均 GiB", "显存峰值 GiB", "显存 GiB·小时", "显存覆盖 %"],
                "occupied": ["占用 卡·小时", "占用观测覆盖 %"],
            },
            "devices": {
                "gpu": ["整卡平均 %", "整卡峰值 %", "整卡忙碌卡·小时", "整卡利用率覆盖 %"],
                "vram": ["整卡显存平均 GiB", "整卡显存峰值 GiB", "整卡显存 GiB·小时", "整卡显存覆盖 %"],
            },
        }
        if self.scope == "login":
            return common + login
        if self.scope == "health":
            return common + ["Provider", "成功次数", "失败次数", "最大延迟 ms", "采样覆盖 %", "质量"]
        return common + [label for code, fields in series[self.scope].items()
                         if self.wants(code) or (self.scope == "users" and code == "occupied"
                                                 and self.wants("gpu")) for label in fields] + ["采集质量"]


@dataclass(frozen=True)
class ReportRow:
    period: str | None
    values: list


def local_string(value, zone):
    return zone_datetime(value, zone).strftime("%Y-%m-%d %H:%M:%S")


def choices(role):
    with connect(role, autocommit=True) as db, db.cursor() as cur:
        cur.execute("SELECT id,uid,name,state,first_us,last_us FROM identity ORDER BY uid,first_us,id")
        users = {r[0]: r[1:] for r in cur.fetchall()}
        cur.execute("""SELECT g.id,g.vendor,g.model,g.pci,g.first_us,g.last_us,
             CAST((SELECT JSON_UNQUOTE(JSON_EXTRACT(c.details,'$.device_index'))
                   FROM gpu_capability c WHERE c.device_id=g.id
                   AND JSON_CONTAINS_PATH(c.details,'one','$.device_index')
                   ORDER BY c.last_us DESC LIMIT 1) AS UNSIGNED) AS device_index
             FROM gpu_device g""")
        ordered = sorted(cur.fetchall(), key=lambda r: (r[1], r[6] is None, r[6] or 0, r[3]))
        devices = {r[0]: r[1:] for r in ordered}
    return users, devices


def group_expression(f):
    if f.granularity == "base":
        return "bucket_us", "span_us", []
    if f.granularity == "total":
        return "CAST('total' AS CHAR)", "CAST(0 AS UNSIGNED)", []
    if f.granularity == "year":
        start_year = zone_datetime(f.start, f.zone).year
        if start_year == zone_datetime(f.stop - 1, f.zone).year:
            return "CAST(%s AS CHAR)", "CAST(0 AS UNSIGNED)", [f"{start_year:04d}-01-01 00:00:00"]
    offset = int(zone_datetime(f.start, f.zone).utcoffset().total_seconds())
    local = "TIMESTAMPADD(SECOND,%s,FROM_UNIXTIME(bucket_us DIV 1000000))"
    fmt = {"hour": "%Y-%m-%d %H:00:00", "day": "%Y-%m-%d 00:00:00",
           "month": "%Y-%m-01 00:00:00", "year": "%Y-01-01 00:00:00"}
    if f.granularity == "week":
        return (f"DATE_FORMAT(DATE_SUB(DATE({local}), INTERVAL WEEKDAY({local}) DAY),%s)",
                "CAST(0 AS UNSIGNED)", [offset, offset, "%Y-%m-%d 00:00:00"])
    return f"DATE_FORMAT({local},%s)", "CAST(0 AS UNSIGNED)", [offset, fmt[f.granularity]]


def placeholders(count):
    return ",".join(["%s"] * count)


def ranges(f, first, last):
    """Generate calendar keys only where an observed login can overlap."""
    first = max(first, f.start)
    last = min(last, f.stop)
    if f.granularity == "total":
        if first < last:
            yield "total", 0
        return
    if f.granularity == "base":
        return
    dt = zone_datetime(first, f.zone)
    point = dt.replace(minute=0, second=0, microsecond=0)
    if f.granularity != "hour":
        point = point.replace(hour=0)
    if f.granularity == "week":
        point -= timedelta(days=point.weekday())
    elif f.granularity == "month":
        point = point.replace(day=1)
    elif f.granularity == "year":
        point = point.replace(month=1, day=1)
    while epoch(point) < last:
        key = point.strftime("%Y-%m-%d %H:%M:%S")
        yield key, 0
        _, right = f.interval(key)
        point = zone_datetime(right, f.zone)


def session_index(cur, f):
    where = "start_us<%s AND confirmed_us>=%s"
    args = [f.stop, f.start - 80 * SECOND]
    if f.users:
        where += f" AND identity_id IN ({placeholders(len(f.users))})"
        args += list(f.users)
    cur.execute(f"""SELECT /*+ MAX_EXECUTION_TIME(15000) */ identity_id,start_us,end_us,confirmed_us,quality
                 FROM login_session WHERE {where} ORDER BY start_us LIMIT 200001""", args)
    rows = cur.fetchall()
    if len(rows) > 200000:
        raise ValueError("登录会话过多，请缩小查询区间。")
    now = epoch(datetime.now(timezone.utc))
    result = {}
    for uid, start, ended, seen, quality in rows:
        right = ended if ended is not None else now if now - seen <= 35 * SECOND else seen
        if right > f.start:
            result.setdefault(uid, []).append((start, right,
                "active_stale" if ended is None and now - seen > 35 * SECOND else quality))
    return result


def cell(item, expected, scale=1, extra=0):
    integral, valid, low, high, flags = item or (None, 0, None, None, 0)
    if integral is None and extra > 0:
        integral, low, high = 0, 0, 0
    elif extra and low is not None:
        low = 0
    covered = min(expected, valid + extra)
    valid += extra
    rate = integral / valid / scale if integral is not None and valid else None
    return (rate, high / scale if high is not None else None, low / scale if low is not None else None,
            (integral / Decimal(SECOND * 3600) / scale) if integral is not None else None,
            100 * int(covered) / expected if expected else None, flags)


def flags_text(bits):
    return "；".join(label for flag, label in FLAG_TEXT.items() if bits & flag) or "正常"


def login_result(f, sessions, start, end, coverage, expected):
    relevant = [(left, right, quality) for left, right, quality in sessions
                if next(f.intersections(max(start, left), min(end, right)), None)]
    labels = {"active": "在线", "terminal_logout": "终端退出", "closing_bound": "关闭时间下界",
              "end_bound": "结束时间下界", "boot_gap": "重启前最后确认", "active_stale": "采集过期"}
    quality = "、".join(sorted({labels.get(q, q) for _, _, q in relevant}))
    if not relevant and coverage <= 0:
        return None, "登录数据缺失"
    quality = quality or "无会话记录"
    if coverage < expected * 0.995:
        quality += "；覆盖不完整"
    duration = union_duration(((a, b) for a, b, _ in relevant), start, end, measure=f.duration)
    return duration / (3600 * SECOND), quality


def datum(row):
    return tuple(row[5:10])


def bucket_filter(f, prefix=""):
    """Keep only complete base buckets within an included time window."""
    bucket, span = f"{prefix}bucket_us", f"{prefix}span_us"
    interval = f"({bucket} >= %s AND {bucket} < %s AND {bucket}+{span} <= %s)"
    clause = " OR ".join(interval for _ in f.windows)
    return f"({clause})" if clause else "0=1", [v for left, right in f.windows for v in (left, right, right)]


def fact_query(cur, f, limit):
    group, span, args = group_expression(f)
    where, window_args = bucket_filter(f)
    filters = [where]
    args += window_args
    if f.scope == "users":
        filters += ["device_id=''", "identity_id<>''", "metric_type IN (%s,%s,%s,%s)"]
        args += [int(Metric.CPU), int(Metric.RAM), int(Metric.CRON_RAM), int(Metric.RAM_WITH_RECLAIMABLE_SLAB)]
    elif f.scope == "devices":
        filters += ["identity_id=''", "device_id<>''", "metric_type IN (3,4)"]
    else:
        filters += ["device_id<>''", "((identity_id='' AND metric_type=8) OR "
                    "(identity_id<>'' AND metric_type IN (4,5,6,7,9,15)))"]
    if f.users and f.scope != "devices":
        users = f"identity_id IN ({placeholders(len(f.users))})"
        filters.append(f"(identity_id='' OR {users})" if f.scope == "gpu" else users)
        args += list(f.users)
    if f.devices and f.scope != "users":
        filters.append(f"device_id IN ({placeholders(len(f.devices))})")
        args += list(f.devices)
    args.append(limit)
    cur.execute(f"""SELECT /*+ MAX_EXECUTION_TIME({TX_LIMIT}) */ {group} AS k, {span} AS w,
        device_id,identity_id,metric_type,SUM(integral),SUM(valid_us),MIN(low_value),MAX(high_value),BIT_OR(flags)
        FROM metric WHERE {' AND '.join(filters)} GROUP BY k,w,device_id,identity_id,metric_type
        ORDER BY k,w,device_id,identity_id,metric_type LIMIT %s""", args)
    return cur.fetchall()


def gpu_rollups(cur, f, devices, limit):
    """Sum card occupancy and VRAM on shared, verified observation intervals."""
    selected = {key: meta for key, meta in devices.items()
                if (not f.devices or key in f.devices) and meta[3] < f.stop and meta[4] >= f.start}
    providers = {meta[0].lower() for meta in selected.values()}
    if len(providers) != 1:
        return {}
    slots = placeholders(len(selected))
    user_filter = f"WHERE i.id IN ({placeholders(len(f.users))})" if f.users else ""
    group, span, period_args = group_expression(f)
    where, window_args = bucket_filter(f, "g.")
    cur.execute(f"""WITH shared_parts AS (
        SELECT g.bucket_us,g.span_us,g.part,MIN(g.valid_us) AS coverage
        FROM metric g JOIN provider_health h
          ON h.bucket_us=g.bucket_us AND h.span_us=g.span_us AND h.part=g.part
        WHERE {where}
          AND g.device_id IN ({slots}) AND g.identity_id='' AND g.metric_type=%s
          AND h.provider=%s AND g.valid_us>0 AND g.valid_us=h.covered_us
        GROUP BY g.bucket_us,g.span_us,g.part HAVING COUNT(*)=%s
    ), measured AS (
        SELECT m.bucket_us,m.span_us,m.part,m.identity_id,
          COALESCE(SUM(CASE WHEN m.metric_type={int(Metric.GPU_OCCUPIED)} THEN m.integral END),0) AS occupied_us,
          COALESCE(SUM(CASE WHEN m.metric_type={int(Metric.VRAM)} THEN m.integral END),0) AS vram_byte_us,
          SUM(CASE WHEN m.metric_type={int(Metric.GPU_OCCUPIED)} THEN CAST(m.valid_us AS SIGNED)
                   ELSE -CAST(m.valid_us AS SIGNED) END) AS missing_vram
        FROM shared_parts p JOIN metric m
          ON m.bucket_us=p.bucket_us AND m.span_us=p.span_us AND m.part=p.part
        WHERE m.device_id IN ({slots}) AND m.identity_id<>'' AND m.metric_type IN (%s,%s)
        GROUP BY m.bucket_us,m.span_us,m.part,m.identity_id
    )
    SELECT /*+ MAX_EXECUTION_TIME({TX_LIMIT}) */ {group} AS k,{span} AS w,identity_id,
      SUM(occupied_us),SUM(coverage),SUM(vram_byte_us),SUM(vram_coverage)
    FROM (SELECT p.bucket_us,p.span_us,i.id AS identity_id,p.coverage,
            COALESCE(m.occupied_us,0) AS occupied_us,
            CASE WHEN COALESCE(m.missing_vram,0)=0 THEN COALESCE(m.vram_byte_us,0) END AS vram_byte_us,
            CASE WHEN COALESCE(m.missing_vram,0)=0 THEN p.coverage ELSE 0 END AS vram_coverage
          FROM shared_parts p JOIN identity i ON i.first_us<=p.bucket_us AND i.last_us>=p.bucket_us
          LEFT JOIN measured m
            ON m.bucket_us=p.bucket_us AND m.span_us=p.span_us AND m.part=p.part AND m.identity_id=i.id
          {user_filter}) AS observations
    GROUP BY k,w,identity_id ORDER BY k,w,identity_id LIMIT %s""",
                [*window_args, *selected, int(Metric.GPU_KNOWN), providers.pop(), len(selected),
                 *selected, int(Metric.GPU_OCCUPIED), int(Metric.VRAM), *period_args, *f.users, limit])
    return {(k, w, uid): (occupied, covered, vram, vram_covered)
            for k, w, uid, occupied, covered, vram, vram_covered in cur.fetchall()}


def gpu_rollup_columns(measurement, expected):
    occupied, covered, vram, vram_covered = measurement or (0, 0, None, 0)
    return (
        (100 * occupied / covered if covered else None,
         occupied / Decimal(3600 * SECOND) if covered else None,
         min(100, 100 * covered / expected)),
        (vram / vram_covered / GIB if vram_covered else None,
         min(100, 100 * vram_covered / expected)),
    )


def history_rows(f, role, limit=CSV_LIMIT):
    if not f.has_metrics or f.missing_required_selection or not f.windows:
        return
    users, devices = choices(role)
    if f.devices and not f.show_devices:
        f = replace(f, devices=())
    if f.default_users and f.scope in {"users", "gpu", "login"}:
        excluded_users = default_excluded_users()
        users = {uid: account for uid, account in users.items()
                 if account[0] != 0 and account[1] not in excluded_users}
        if not users:
            return
        f = replace(f, users=tuple(users))
    where, window_args = bucket_filter(f)
    per_row = {"users": 4, "gpu": 6, "devices": 2, "login": 1, "health": 1}[f.scope]
    with connect(role, autocommit=True) as db, db.cursor() as cur:
        sessions = session_index(cur, f) if f.scope in {"users", "login"} else {}
        if f.scope == "health":
            key, span, params = group_expression(f)
            cur.execute(f"""SELECT /*+ MAX_EXECUTION_TIME({TX_LIMIT}) */ {key} AS k,{span} AS w,
                provider,SUM(success_count),SUM(error_count),MAX(latency_max_us),SUM(covered_us),BIT_OR(flags)
                FROM provider_health WHERE {where}
                GROUP BY k,w,provider ORDER BY k,w,provider LIMIT %s""",
                        [*params, *window_args, limit + 1])
            for k, w, name, good, error, latency, coverage, flag in cur.fetchall():
                a, b = f.interval(k, w)
                yield f.row(k, [name, int(good), int(error), latency / 1000,
                                min(100, 100 * float(coverage) / f.duration(a, b)), flags_text(flag)])
            return
        raw = fact_query(cur, f, (limit + 2) * per_row) if f.scope != "login" else []
        login_coverage = {}
        if f.scope in {"users", "login"}:
            key, span, args = group_expression(f)
            cur.execute(f"""SELECT /*+ MAX_EXECUTION_TIME(10000) */ {key} AS k,{span} AS w,SUM(covered_us)
                FROM provider_health WHERE {where}
                AND provider='login' GROUP BY k,w ORDER BY k,w LIMIT %s""",
                        [*args, *window_args, limit + 1])
            login_coverage = {(k, w): float(t) for k, w, t in cur.fetchall()}
        base_keys = login_coverage if f.granularity == "base" else ()
        gpu_totals = (gpu_rollups(cur, f, devices, limit + 1)
                      if f.scope == "users" and f.wants("occupied", "gpu", "vram") else {})

    state_labels = {"active": "正常", "review": "待核对", "removed": "已移除"}
    if f.scope in {"users", "login"}:
        grouped = {(k, w, uid): {row[4]: datum(row) for row in group}
                   for (k, w, _, uid), group in groupby(raw, key=lambda row: row[:4])}
        for key in gpu_totals:
            grouped.setdefault(key, {})
        for uid, intervals in sessions.items():
            for left, right, _ in intervals:
                for key, w in (base_keys if f.granularity == "base" else ranges(f, left, right)):
                    a, b = f.interval(key, w)
                    if next(f.intersections(max(left, a), min(right, b)), None):
                        grouped.setdefault((key, w, uid), {})
                    if len(grouped) > limit + 10_000:
                        break
        for (key, w, uid), data in sorted(grouped.items()):
            if uid not in users:
                continue
            a, b = f.interval(key, w)
            expected = f.duration(a, b)
            linux_uid, name, state, *_ = users[uid]
            items = [name, linux_uid, state_labels.get(state, state)]
            login_observed = login_coverage.get((key, w), 0)
            login = login_result(f, sessions.get(uid, []), a, b, login_observed, expected)
            if f.show_coverage:
                login = (login[0], min(100, 100 * login_observed / expected) if expected else None, login[1])
            if f.scope == "login":
                yield f.row(key, items + list(login))
                continue
            cpu_fact = data.get(Metric.CPU)
            cpu = cell(
                (cpu_fact[0] * SECOND if cpu_fact[0] is not None else None, *cpu_fact[1:])
                if cpu_fact else None, expected, 10_000)
            occupied, vram = gpu_rollup_columns(gpu_totals.get((key, w, uid)), expected)
            coverage = []
            bits = 0
            if f.wants("cpu"):
                items += [cpu[0], cpu[1], cpu[3] / 100 if cpu[3] is not None else None, cpu[4]]
                coverage.append(cpu[4])
                bits |= cpu[5]
            if f.wants("ram"):
                ram_kind = Metric.RAM
                if ram_kind not in data and Metric.RAM_WITH_RECLAIMABLE_SLAB in data:
                    ram_kind = Metric.RAM_WITH_RECLAIMABLE_SLAB
                    bits |= Flag.RAM_LEGACY
                ram = cell(data.get(ram_kind), expected, GIB)
                cron = cell(data.get(Metric.CRON_RAM), expected, GIB)
                items += [*ram[:5], cron[0], cron[4]]
                coverage.append(ram[4])
                bits |= ram[5]
                if Metric.CRON_RAM in data:
                    coverage.append(cron[4])
                    bits |= cron[5]
            if f.wants("occupied", "gpu"):
                items += list(occupied)
                coverage.append(occupied[-1])
            if f.wants("vram"):
                items += list(vram)
                coverage.append(vram[-1])
            if f.wants("login"):
                items += list(login)
            if any(value != 100 for value in coverage):
                bits |= Flag.PARTIAL
            yield f.row(key, items + [flags_text(bits)])
        return

    device_order = {device: rank for rank, device in enumerate(devices)}
    ordered = sorted(raw, key=lambda row: (row[0], row[1], device_order.get(row[2], len(devices))))
    for (key, w, device), group in groupby(ordered, key=lambda row: row[:3]):
        if device not in devices:
            continue
        groups = {uid: {r[4]: datum(r) for r in rows}
                  for uid, rows in groupby(group, key=lambda row: row[3])}
        a, b = f.interval(key, w)
        windows = tuple(f.intersections(a, b))
        expected = sum(right - left for left, right in windows)
        vendor, model, _, _, _, index = devices[device]
        suffix = [index, vendor, model]
        if f.scope == "devices":
            series = groups.get("", {})
            busy = cell(series.get(Metric.GPU_BUSY), expected, 1000)
            ram = cell(series.get(Metric.VRAM), expected, GIB)
            values = suffix.copy()
            if f.wants("gpu"):
                values += [busy[0], busy[1], busy[3] / 100 if busy[3] is not None else None, busy[4]]
            if f.wants("vram"):
                values += [ram[0], ram[1], ram[3], ram[4]]
            yield f.row(key, values + [flags_text(busy[5] | ram[5] | (Flag.PARTIAL if min(busy[4], ram[4]) < 100 else 0))])
            continue
        known = groups.get("", {}).get(Metric.GPU_KNOWN, (None, 0, None, None, 0))
        for uid, data in groups.items():
            if not uid or uid not in users:
                continue
            linux_uid, name, state, since, checked = users[uid]
            present = data.get(Metric.GPU_PRESENT_KNOWN, (None, 0, None, None, 0))
            covers_window = since <= windows[0][0] and checked >= windows[-1][1]
            zeros = max(0, int(known[1] - present[1])) if covers_window else 0
            combined = cell(data.get(Metric.GPU_SM_COMBINED), expected, 1000)
            actual = data.get(Metric.GPU_SM)
            inferred = data.get(Metric.GPU_INFERRED)
            sm = cell(actual, expected, 1000, zeros if actual and actual[1] else 0)
            exclusive = cell(inferred, expected, 1000, zeros if inferred and inferred[1] else 0)
            ram = cell(data.get(Metric.VRAM), expected, GIB, zeros)
            occupied = cell(data.get(Metric.GPU_OCCUPIED), expected, 1, zeros)
            values = [name, linux_uid, state_labels.get(state, state)] + suffix
            if f.wants("gpu"):
                values += [sm[0], sm[1], sm[4], sm[3] / 100 if sm[3] is not None else None,
                           combined[0], combined[1], combined[4],
                           combined[3] / 100 if combined[3] is not None else None,
                           exclusive[0], exclusive[1], exclusive[4],
                           exclusive[3] / 100 if exclusive[3] is not None else None]
            if f.wants("vram"):
                values += [ram[0], ram[1], ram[3], ram[4]]
            if f.wants("occupied"):
                values += [occupied[3], occupied[4]]
            bits = sm[5] | combined[5] | exclusive[5] | ram[5] | occupied[5] | known[4]
            if min(ram[4], occupied[4], sm[4] + exclusive[4]) < 100:
                bits |= Flag.PARTIAL
            yield f.row(key, values + [flags_text(bits)])
