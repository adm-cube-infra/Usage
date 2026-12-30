"""Host collector, independent provider cadence and UTC bucket commits."""
import json
import logging
import os
import queue
import signal
import sqlite3
import threading
import tomllib
import uuid
from collections import defaultdict
from pathlib import Path

from .core import Aggregate, Flag, Metric, SECOND, WindowSchedule, distribute
from .eligibility import eligible_uids, native_subject
from .gpu import GpuProcess, SmWindows, available, gpu_metrics
from .host import (BOOT_ID, account_list, audit_processes, cron_cpu_delta, cron_usage,
                   host_cpu, host_memory, mono_us, populated_uids, slices_for, wall_us)
from .login import Login
from .instances import node_uuid
from .sparse import partition_facts
from .store import Spool, SpoolFull, Writer, revision, stable_json

LOG = logging.getLogger(__name__)
PROVIDERS = ("cpu", "ram", "cron_ram", "nvidia", "metax", "login", "audit")


class Sampler(threading.Thread):
    def __init__(self, name, interval, sample, close=None):
        super().__init__(name=f"sample-{name}", daemon=True)
        self.interval = interval
        self.sample = sample
        self.close = close
        self.result = queue.Queue(maxsize=1)
        self.stop = threading.Event()

    def run(self):
        failures = 0
        try:
            while not self.stop.is_set():
                started = mono_us()
                try:
                    data, error = self.sample(), None
                    failures = 0
                except Exception as exc:
                    data, error = None, f"{type(exc).__name__}: {exc}"[:180]
                    failures += 1
                ended = mono_us()
                sample = (wall_us(), ended, ended - started, data, error)
                try:
                    self.result.put_nowait(sample)
                except queue.Full:
                    try:
                        self.result.get_nowait()
                    except queue.Empty:
                        pass
                    self.result.put_nowait(sample)
                period = self.interval if not failures else min(max(self.interval, 30), self.interval * 2 ** min(failures, 5))
                self.stop.wait(max(0.05, period - (ended - started) / SECOND))
        finally:
            if self.close:
                self.close()


class Identities:
    def __init__(self, spool, config):
        self.config = config
        self.current = spool.read("identities", {})
        self.discover = config.get("discover_active_uids", False) is True
        self.included = set(map(str, config.get("include", [])))
        self.excluded = set(map(str, config.get("exclude", [])))
        self.renames = config.get("renames", {})
        self.epochs = config.get("uid_epochs", {})
        self.names = []
        self.native = []

    def refresh(self, now, observed=(), busy=()):
        candidates = None
        if self.discover:
            candidates = {int(k) for k, v in self.current.items() if v["state"] != "removed"}
            candidates.update(observed)
            candidates.update(busy)
        active = account_list(self.included, self.excluded, candidates)
        allowed = eligible_uids(self.config, active, set(busy).union(populated_uids()))
        for uid, entry in active.items():
            if uid not in allowed:
                # Eligibility can change independently of NSS identity or UID epoch.
                # Retain historical bindings without extending the last observation.
                continue
            old = self.current.get(str(uid))
            epoch = str(self.epochs.get(str(uid), "1"))
            same = old and old["epoch"] == epoch and old["state"] != "removed"
            rename = same and old["name"] == self.renames.get(entry.pw_name)
            if same and old["name"] == entry.pw_name and old["home"] == entry.pw_dir:
                old["last"] = max(old["last"], now)
                continue
            if rename:
                old.update(name=entry.pw_name, last=max(old["last"], now), home=entry.pw_dir, state="active")
                self.names.append((old["id"], now, old["name"]))
                continue
            identity = {
                "id": uuid.uuid4().hex, "uid": uid, "name": entry.pw_name, "home": entry.pw_dir,
                "epoch": epoch, "first": now, "last": now,
                "state": "review" if same else "active",
            }
            if old is None and (subject := native_subject(uid, entry)):
                self.native.append((identity["id"], uid, entry.pw_name, now, subject))
            self.current[str(uid)] = identity
            self.names.append((identity["id"], now, identity["name"]))
            if old:
                LOG.warning("UID %s identity changed, current state %s", uid, identity["state"])
        for key, entry in self.current.items():
            if int(key) not in active:
                entry["state"] = "removed"
        return {int(uid): item["id"] for uid, item in self.current.items() if int(uid) in allowed and item["state"] != "removed"}

    def rows(self):
        return [(r["id"], r["uid"], r["name"], r["first"], r["last"], r["state"])
                for r in self.current.values()]


class Collector:
    def __init__(self, config, directory):
        default = float(config.get("interval", 1))
        seconds = int(config.get("bucket_seconds", 60))
        if not 1 <= seconds <= 3600 or 3600 % seconds:
            raise ValueError("bucket_seconds must be a positive divisor of 3600")
        self.started = wall_us()
        self.directory = directory
        self.instance = node_uuid() if os.getenv("ADM_NODE_ID") else None
        spooldir = directory / "instances" / self.instance if self.instance else directory
        spooldir.mkdir(mode=0o700, exist_ok=True, parents=True)
        self.spool = Spool(spooldir / "outbox.sqlite", int(config.get("spool_mib", 256)) << 20,
                           self.instance)
        self.schedule = WindowSchedule.setup(seconds * SECOND, self.started, self.spool.read("window", None))
        self.config = {**config, "window_schedule_us": self.schedule.fields()}
        self.revision = revision(self.config)
        self.writer = Writer(self.spool)
        self.users = Identities(self.spool, config)
        self.identities = self.users.refresh(self.started)
        self.spool.put({"identities": self.users.rows(), "native": self.users.native, "names": self.users.names},
                       {"identities": self.users.current, "window": self.schedule.fields()})
        self.users.names = []
        self.users.native = []
        self.sessions = self.spool.read("open_sessions", {})
        self.session_updates = {}
        self.logged_in = set()
        self.outside = {}
        self.outside_checked = 0
        self.known_gpu = {}
        self.facts = {}
        self.health = defaultdict(lambda: [0, 0, 0, 0, 0])
        self.live = {}
        self.status = {}
        self.previous = {}
        self.frontiers = self.spool.read("frontiers", {})
        self.closed = self.spool.read("closed_before", 0)
        self.stop = threading.Event()
        self.providers = {}
        self.live_gid = int(config.get("live_gid", 10001))
        helper = os.environ.get("ADM_METAX_HELPER", str(Path("build/metax-probe").resolve()))
        options = config.get("providers", {})
        for name in PROVIDERS:
            opt = options.get(name, {})
            interval = float(opt.get("interval", 10 if name in ("audit", "cron_ram") else default))
            if not 0.1 <= interval <= 300:
                raise ValueError(f"invalid {name} interval")
            automatic = name not in ("nvidia", "metax") or available(name, helper)
            if not opt.get("enabled", automatic):
                continue
            close = None
            if name in ("nvidia", "metax"):
                if not automatic:
                    LOG.warning("%s is configured but native device or helper is unavailable", name)
                timeout = float(opt.get("timeout", 2))
                if not 0.1 <= timeout <= 30:
                    raise ValueError("invalid GPU timeout")
                provider = GpuProcess(name, timeout, helper)
                sample, close = provider.sample, provider.close
            elif name == "login":
                provider = Login()
                counter = iter(range(0, 10**12))
                sample = lambda p=provider, c=counter: p.sample(wall_us(), next(c) % 30 == 0)
                close = provider.close
            elif name == "audit":
                sample = audit_processes
            elif name == "cron_ram":
                sample = self.cron_ram_sample
            else:
                sample = lambda n=name: self.host_sample(n)
            self.providers[name] = Sampler(name, interval, sample, close)
        self.sm_windows = SmWindows()
        self.delay = max([7 * SECOND] + [
            int(2 * p.interval * SECOND) for n, p in self.providers.items() if n != "audit"])
        self.dropped = 0


    def host_sample(self, name):
        users = self.identities.copy()
        audited = ("audit" in self.providers and self.outside_checked > 0 and
                   0 < mono_us() - self.outside_checked < 3 * self.providers["audit"].interval * SECOND)
        values = slices_for(tuple(users), name, self.outside, audited)
        if name == "ram":
            return values, host_memory(), users, {}
        try:
            cron = cron_usage(users)
        except (OSError, ValueError, IndexError, StopIteration) as exc:
            LOG.debug("Cron CPU sampling failed: %s", type(exc).__name__)
            cron = None
        return values, host_cpu(), users, cron

    def cron_ram_sample(self):
        users = self.identities.copy()
        return cron_usage(users, memory=True), users

    def health_row(self, bucket, span, name):
        return self.health[bucket, span, name]

    def refresh_users(self, now, observed=()):
        busy = set()
        if "audit" in self.providers and 0 <= mono_us() - self.outside_checked <= 3 * self.providers["audit"].interval * SECOND:
            busy.update(self.outside)
        for name in ("nvidia", "metax"):
            snapshot = self.live.get(name)
            if snapshot and 0 <= now - snapshot["at_us"] <= 3 * self.providers[name].interval * SECOND:
                busy.update(row["uid"] for dev in snapshot["devices"] for row in dev["processes"]
                            if row.get("uid") is not None)
        self.identities = self.users.refresh(now, observed, busy)

    def ingest(self, name, observation):
        end, monotonic, elapsed, data, error = observation
        previous = self.previous.get(name)
        self.previous[name] = observation
        old_error = self.status.get(name, {}).get("error")
        if error and error != old_error:
            LOG.warning("%s provider: %s", name, error)
        self.status[name] = {
            "at_us": end, "latency_us": elapsed, "error": error,
            "interval": self.providers[name].interval,
        }
        if name == "nvidia":
            if (error or not previous or previous[4] or end <= self.closed
                    or not 750_000 <= monotonic - previous[1] <= 1_250_000
                    or abs(end - previous[0] - (monotonic - previous[1])) > 50_000):
                self.sm_windows.reset()
        if end <= self.closed:
            return
        bucket, span = self.schedule.bucket(end - 1)
        h = self.health_row(bucket, span, name)
        h[bool(error)] += 1
        h[2] = max(h[2], elapsed)
        if error:
            h[4] |= Flag.FAILED
            return
        if name == "audit":
            self.outside = data
            self.outside_checked = monotonic
        elif name == "login":
            # A short session can begin and end between two cgroup scans.
            if self.users.discover:
                missing = {row["uid"] for row in data.values()} - self.identities.keys()
                if missing:
                    self.refresh_users(end, missing)
            self.reconcile(data, end)
        samples = self.facts_for(name, data, end, previous)
        if not previous or previous[4]:
            return
        start, prev_mono, _, _, _ = previous
        delta = monotonic - prev_mono
        max_gap = int(self.providers[name].interval * 2.5 * SECOND)
        if not 0 < delta <= max_gap:
            h[4] |= Flag.GAP
            return
        if end <= start or abs(end - start - delta) > max(50_000, delta // 8):
            h[4] |= Flag.CLOCK
            return
        left_edge = max(start, self.closed, self.frontiers.get(name, 0))
        if end <= left_edge:
            h[4] |= Flag.CLOCK
            return
        for bucket, span, left, right in self.schedule.portions(left_edge, end):
            duration = distribute(delta, start, end, left, right)
            self.health_row(bucket, span, name)[3] += duration
            split = left != start or right != end
            for user, device, kind, value, flags, total in samples:
                if total is not None:
                    total = distribute(total, start, end, left, right)
                key = (bucket, span, user, device, int(kind))
                entry = self.facts.setdefault(key, Aggregate())
                entry.add(value, duration, flags | (Flag.ESTIMATED if split else 0), total)
        self.frontiers[name] = end

    def facts_for(self, name, data, now, previous):
        if name in ("cpu", "ram"):
            return self.host_facts(name, data, now, previous)
        if name == "cron_ram":
            return self.cron_ram_facts(data, now)
        if name not in ("nvidia", "metax"):
            return []
        for dev in data:
            self.known_gpu[dev["id"]] = {k: dev[k] for k in
                                        ("id", "index", "vendor", "model", "pci", "driver", "capacity", "quality")}
            self.known_gpu[dev["id"]]["at_us"] = now
        self.live[name] = {"at_us": now, "devices": data}
        metrics = gpu_metrics(data, self.identities)
        if name == "nvidia":
            window = self.sm_windows.observe(data, now)
            if window:
                start, facts = window
                for bucket, span, left, right in self.schedule.portions(max(start, self.closed), now):
                    for user, device, value, flags in facts:
                        key = (bucket, span, user, device, int(Metric.GPU_SM_COMBINED))
                        self.facts.setdefault(key, Aggregate()).add(value, right - left, flags)
        return metrics

    def host_facts(self, name, data, now, previous):
        values, system, observed_users, cron = data
        results = []
        live = {}
        old, old_system, old_users, old_cron = previous[3] if previous and previous[3] else ({}, None, {}, None)
        # Only sampling timestamps enter the counter rate, excluding flush queue latency.
        delta = self.previous[name][1] - previous[1] if previous and previous[3] else 0
        ram = name == "ram"
        for uid, (generation, value, flags) in values.items():
            identity = self.identities.get(uid)
            if identity is None or observed_users.get(uid) != identity:
                continue
            if self.users.current[str(uid)]["state"] == "review":
                flags |= Flag.IDENTITY
            total = None
            if not ram:
                supplement = None
                if value is not None:
                    old_generation, old_value, _ = old.get(uid, (None, None, 0))
                    if (old_value is not None and generation == old_generation
                            and value >= old_value and delta > 0 and old_users.get(uid) == identity):
                        total = value - old_value
                    else:
                        flags |= Flag.RESET
                processes = (cron or {}).get(uid, {})
                if uid and (cron is None or processes):
                    flags |= Flag.PARTIAL
                if delta > 0 and old_users.get(uid) == identity and processes:
                    supplement = cron_cpu_delta(processes, (old_cron or {}).get(uid, {}))
                    if supplement is not None:
                        total = (total or 0) + supplement
                        flags |= Flag.ESTIMATED | Flag.PARTIAL
                if delta > self.providers[name].interval * 2.5 * SECOND:
                    total, supplement = None, None
                    flags |= Flag.GAP
                value = round(total * SECOND / delta) if total is not None else None
            live[identity] = {"value": value, "flags": int(flags)}
            if not ram and supplement is not None:
                live[identity]["cron_value"] = round(supplement * SECOND / delta)
            results.append((identity, "", Metric.RAM if ram else Metric.CPU, value,
                            flags | (Flag.ESTIMATED if ram else 0), total))
        swap = None
        if ram:
            (system_value, capacity), swap = system
        else:
            capacity = os.cpu_count()
            system_value = (round(100_000 * (system[0] - old_system[0]) / (system[1] - old_system[1]))
                            if old_system and system[1] > old_system[1] and system[0] >= old_system[0] else None)
        results.append(("", "", Metric.HOST_RAM if ram else Metric.HOST_CPU, system_value, Flag.ESTIMATED, None))
        self.live[name] = {"at_us": now, "users": live, "value": system_value, "capacity": capacity}
        if swap is not None:
            self.live[name]["swap"] = {"value": swap[0], "capacity": swap[1]}
        return results

    def cron_ram_facts(self, data, now):
        values, observed_users = data
        live = {}
        results = []
        for uid, identity in observed_users.items():
            if uid == 0 or self.identities.get(uid) != identity:
                continue
            samples = values.get(uid, {}).values()
            missing = None in samples
            value = None if missing else sum(samples)
            flags = Flag.ESTIMATED if samples else 0
            if missing:
                flags |= Flag.PARTIAL
            if self.users.current[str(uid)]["state"] == "review":
                flags |= Flag.IDENTITY
            live[identity] = {"value": value, "flags": int(flags)}
            results.append((identity, "", Metric.CRON_RAM, value, flags, None))
        self.live["cron_ram"] = {"at_us": now, "users": live}
        return results

    def reconcile(self, data, now):
        incoming = {f"{BOOT_ID}:{key}": row for key, row in data.items()
                    if row["uid"] in self.identities}
        self.logged_in = set()
        known = self.sessions.copy()
        for key, row in incoming.items():
            identity = self.identities[row["uid"]]
            old = known.pop(key, None)
            if old:
                identity = old[2]
            if row["closing"]:
                if old or row.get("wtmp_end"):
                    end = row.get("wtmp_end") or (old[5] if old else now)
                    if "wtmp_end" in row or now - end <= 5 * SECOND:
                        label = "terminal_logout" if "wtmp_end" in row else "closing_bound"
                        self.session_updates[key] = (BOOT_ID, row["id"], identity, row["start"], end,
                                                     end, now, row["kind"], "wtmpdb" if "wtmp_end" in row else "logind", label)
                    self.sessions.pop(key, None)
                continue
            self.logged_in.add(identity)
            if old is None or now - old[6] >= 25 * SECOND:
                updated = (BOOT_ID, row["id"], identity, row["start"], None, now, now,
                           row["kind"], "logind", "active")
                self.sessions[key] = updated
                self.session_updates[key] = updated
            elif old:
                current = list(old)
                current[5] = now
                self.sessions[key] = current
        for key, old in known.items():
            self.session_updates[key] = (*old[:4], old[5], old[5], now, old[7], old[8],
                                         "boot_gap" if old[0] != BOOT_ID else "end_bound")
            self.sessions.pop(key, None)
        if self.session_updates:
            self.persist({}, 0)

    def persist(self, metrics, closed):
        payload = metrics.copy()
        includes_facts = bool(metrics)
        if includes_facts or self.users.native:
            payload.update(identities=self.users.rows(), native=self.users.native, names=self.users.names)
        if includes_facts:
            payload["config"] = (self.revision, self.started, stable_json(self.config))
            payload["devices"] = [
                (r["id"], r["vendor"], r["model"], r["pci"], r["capacity"], r["at_us"], r["at_us"])
                for r in self.known_gpu.values()]
            capabilities = []
            for row in self.known_gpu.values():
                details = {"device_index": row["index"], "driver": row["driver"], **row["quality"]}
                # Stable capability revisions omit sample-dependent statuses.
                if details.get("process_utilization") == "no_new_sample":
                    details["process_utilization"] = "exposed_no_new_sample"
                capabilities.append((row["id"], revision(details), row["at_us"], row["at_us"], stable_json(details)))
            payload["capabilities"] = capabilities
        if self.session_updates:
            payload["sessions"] = list(self.session_updates.values())
        state = {"identities": self.users.current, "open_sessions": self.sessions}
        if includes_facts:
            state["frontiers"] = self.frontiers
            state["closed_before"] = max(self.closed, closed)
        try:
            self.spool.put(payload, state)
        except (SpoolFull, sqlite3.Error) as exc:
            if self.dropped == 0:
                LOG.error("Cannot persist local accounting records (%s)", type(exc).__name__)
            self.dropped += 1
            return False
        self.dropped = 0
        if includes_facts or self.users.native:
            self.users.names = []
            self.users.native = []
        self.session_updates = {}
        self.writer.wake.set()
        self.closed = max(self.closed, closed)
        return True

    def flush(self, now, force=False):
        through, active_width = self.schedule.bucket(max(0, now - self.delay))
        final = lambda bucket: force or bucket < through
        facts = [[bucket, span, user, device, kind, *entry.fields()]
                 for (bucket, span, user, device, kind), entry in self.facts.items() if final(bucket)]
        health = [[bucket, span, provider, self.revision, *values]
                  for (bucket, span, provider), values in self.health.items() if final(bucket)]
        if not (facts or health):
            return
        facts, coverage = partition_facts(facts)
        payload = {"facts": facts, "zero_coverage": coverage, "health": health}
        if self.persist(payload, 0 if force else through):
            self.facts = {key: val for key, val in self.facts.items() if not final(key[0])}
            self.health = defaultdict(lambda: [0, 0, 0, 0, 0],
                                      {key: val for key, val in self.health.items() if not final(key[0])})
        elif through > self.closed + 2 * active_width:
            # Bound the open working set; a prolonged spool failure is reported as a gap.
            keep = through - 2 * active_width
            removed = sum(key[0] < keep for key in self.facts)
            if removed:
                LOG.error("Persistence unavailable, discarded %s fact rows before UTC µs %s", removed, keep)
                self.facts = {key: val for key, val in self.facts.items() if key[0] >= keep}
                self.health = defaultdict(lambda: [0, 0, 0, 0, 0],
                                          {key: val for key, val in self.health.items() if key[0] >= keep})
                self.closed = max(self.closed, keep)

    def snapshot(self, now):
        directory = self.directory / "live"
        temp = directory / "snapshot.tmp"
        payload = {
            "node_uuid": self.instance,
            "at_us": now, "started_us": self.started, "live": self.live, "providers": self.status,
            "users": [dict(id=r[0], uid=r[1], name=r[2], state=r[5], online=r[0] in self.logged_in,
                           outside_processes=self.outside.get(r[1], 0))
                      for r in self.users.rows() if r[1] in self.identities],
            "writer": self.writer.status, "spool": self.spool.status(), "spool_errors": self.dropped,
        }
        with temp.open("w") as fd:
            json.dump(payload, fd, separators=(",", ":"))
        os.chown(temp, -1, self.live_gid)
        temp.chmod(0o640)
        temp.replace(directory / "snapshot.json")

    def run(self):
        self.writer.start()
        for sampler in self.providers.values():
            sampler.start()
        LOG.info("Started config %s with providers %s", self.revision, ", ".join(self.providers))
        scan_at = draw_at = 0
        try:
            while not self.stop.wait(0.1):
                now = wall_us()
                monotonic = mono_us()
                if monotonic >= scan_at:
                    self.refresh_users(now)
                    scan_at = monotonic + 10 * SECOND
                for name, sampler in self.providers.items():
                    try:
                        item = sampler.result.get_nowait()
                    except queue.Empty:
                        continue
                    self.ingest(name, item)
                if monotonic >= draw_at:
                    self.flush(now)
                    try:
                        self.snapshot(now)
                    except OSError as exc:
                        LOG.warning("Live snapshot write failed: %s", type(exc).__name__)
                    draw_at = monotonic + SECOND
        finally:
            for sampler in self.providers.values():
                sampler.stop.set()
            self.flush(wall_us(), force=True)
            self.writer.stop.set()
            self.writer.join(9)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = Path(os.environ.get("ADM_COLLECTOR_CONFIG", "/etc/adm-accounting/collector.toml"))
    directory = Path(os.environ.get("ADM_STATE", "/var/lib/adm-accounting"))
    (directory / "live").mkdir(parents=True, exist_ok=True)
    collector = Collector(tomllib.loads(config.read_text()), directory)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: collector.stop.set())
    collector.run()


if __name__ == "__main__":
    main()
