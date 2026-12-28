"""Host-scoped process identity and cgroup counters."""
import os
import pwd
import re
import time
from pathlib import Path

from .core import Flag, SECOND

CGROUP = Path("/sys/fs/cgroup/user.slice")
CRON_CGROUP = "/system.slice/cron.service"
CRON_PROCS = Path("/sys/fs/cgroup" + CRON_CGROUP) / "cgroup.procs"
PROC = Path("/proc")
SLICE = re.compile(r"^/user\.slice/user-(\d+)\.slice(?:/|$)")
TICKS = os.sysconf("SC_CLK_TCK")
BOOT_ID = (PROC / "sys/kernel/random/boot_id").read_text().strip()


def wall_us():
    return time.time_ns() // 1000


def mono_us():
    return time.monotonic_ns() // 1000


def active_uids():
    for directory in CGROUP.glob("user-*.slice"):
        match = re.fullmatch(r"user-([0-9]+)\.slice", directory.name)
        if match:
            yield int(match[1])


def populated_uids():
    """An empty, lingering user slice is not evidence of a running process."""
    for uid in active_uids():
        try:
            events = (CGROUP / f"user-{uid}.slice" / "cgroup.events").read_text()
        except OSError:
            continue
        if "populated 1" in events.splitlines():
            yield uid


def account_list(include, exclude, observed=None):
    limits = {"UID_MIN": 1000, "UID_MAX": 60000}
    for line in Path("/etc/login.defs").read_text().splitlines():
        words = line.split()
        if len(words) > 1 and words[0] in limits:
            limits[words[0]] = int(words[1])
    accounts = {}
    entries = list(pwd.getpwall())
    # SSSD enumeration can be disabled. Resolve only the explicit allowlist.
    for login in sorted(include):
        try:
            entries.append(pwd.getpwuid(int(login)) if login.isdecimal() else pwd.getpwnam(login))
        except KeyError:
            continue
    for entry in entries:
        key = {str(entry.pw_uid), entry.pw_name}
        if key & exclude:
            continue
        regular = (limits["UID_MIN"] <= entry.pw_uid <= limits["UID_MAX"]
                   and Path(entry.pw_shell).name not in {"false", "nologin", "sync"})
        if key & include or (not include and (entry.pw_uid == 0 or regular)):
            accounts.setdefault(entry.pw_uid, entry)
    # NSS enumeration may omit directory users. Resolve observed UIDs directly.
    if observed is not None:
        for uid in set(observed).union(active_uids()):
            if uid in accounts or not limits["UID_MIN"] <= uid <= limits["UID_MAX"]:
                continue
            try:
                entry = pwd.getpwuid(uid)
                if (entry.pw_uid == uid and not {str(uid), entry.pw_name} & exclude
                        and Path(entry.pw_shell).name not in {"false", "nologin", "sync"}
                        and pwd.getpwnam(entry.pw_name).pw_uid == uid):
                    accounts[uid] = entry
            except KeyError:
                continue
    return accounts


def process(pid, sampled_us=None, reject_mps=False):
    path = PROC / str(int(pid))
    try:
        before = (path / "stat").read_text().rsplit(")", 1)[1].split()[19]
        if reject_mps:
            comm = (path / "comm").read_text().strip()
            if comm.startswith(("nvidia-cuda-mps", "nvidia-cuda-mp")):
                return None
        with (path / "status").open() as fd:
            uids = next(line.split()[1:] for line in fd if line.startswith("Uid:"))
        cgroup = (path / "cgroup").read_text().split("0::", 1)[1].strip()
        match = SLICE.match(cgroup)
        real, effective = map(int, uids[:2])
        owner = int(match[1]) if match else None
        uid = real if real == effective and (real != 0 or owner == 0) else None
        if owner is not None and uid != owner:
            mapping = (path / "uid_map").read_text().splitlines()
            if owner != 0 and mapping and mapping[0].split() == ["0", str(owner), "1"]:
                uid = owner
            else:
                uid = None
        system_container = not match and ("docker" in cgroup or (
            cgroup.startswith("/system.slice/") and "containerd" in cgroup))
        if system_container:
            uid = None
        after = (path / "stat").read_text().rsplit(")", 1)[1].split()[19]
        if before != after:
            return None
        if sampled_us is not None:
            start_us = wall_us() - time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000
            start_us += int(before) * SECOND // TICKS
            if sampled_us + SECOND // TICKS < start_us:
                return None
        # CPU and memory are charged to the cgroup even when setuid obscures GPU ownership.
        charged_uid = uid if uid is not None else real
        return {"uid": uid, "real_uid": real, "start": int(before), "boot": BOOT_ID,
                "in_slice": owner == charged_uid, "system_container": system_container}
    except (OSError, IndexError, StopIteration, ValueError):
        return None


def audit_processes():
    outside = {}
    for path in PROC.iterdir():
        if path.name.isdecimal() and (info := process(int(path.name))):
            if not info["in_slice"] and not info["system_container"]:
                uid = info["uid"] if info["uid"] is not None else info["real_uid"]
                outside[uid] = outside.get(uid, 0) + 1
    return outside


def cron_owner(directory, users):
    uids = next(line.split()[1:3] for line in directory.read("status").splitlines() if line.startswith("Uid:"))
    real, effective = map(int, uids)
    if real == effective and real in users and real != 0:
        if f"0::{CRON_CGROUP}" in directory.read("cgroup").splitlines():
            return real
    return None


def cron_pss(directory):
    fields = {}
    for line in directory.read("smaps_rollup").splitlines():
        key, _, raw = line.partition(":")
        if key in ("Pss_Anon", "Pss_Shmem"):
            fields[key] = int(raw.split()[0])
    return (fields["Pss_Anon"] + fields["Pss_Shmem"]) * 1024


def cron_usage(users, memory=False):
    """Sample processes directly in the system cron cgroup, grouped by host UID and birth."""
    try:
        pids = set(map(int, CRON_PROCS.read_text().split()))
    except FileNotFoundError:
        return {}
    result = {}
    for pid in pids:
        try:
            # An open proc directory cannot begin referring to a replacement PID.
            with Directory(PROC / str(pid)) as directory:
                uid = cron_owner(directory, users)
                if uid is None:
                    continue
                stat = directory.read("stat").rsplit(")", 1)[1].split()
                if stat[0] in ("Z", "X", "x"):
                    continue
                if memory:
                    try:
                        value = cron_pss(directory)
                    except (OSError, KeyError, ValueError, IndexError):
                        value = None
                else:
                    value = int(stat[11]) + int(stat[12])
                if cron_owner(directory, users) == uid:
                    result.setdefault(uid, {})[pid, int(stat[19])] = value
        except (FileNotFoundError, ProcessLookupError):
            # The process can exit between enumeration and any of the reads.
            continue
    return result


def cron_cpu_delta(current, previous):
    deltas = [ticks - previous[key] for key, ticks in current.items()
              if key in previous and ticks >= previous[key]]
    return sum(deltas) * SECOND // TICKS if deltas else None


def slices_for(uids, resource, outside, audited):
    result = {}
    for uid in uids:
        base = CGROUP / f"user-{uid}.slice"
        flags = Flag.PARTIAL if outside.get(uid) or not audited else 0
        try:
            with Directory(base) as directory:
                if resource == "cpu":
                    value = int(directory.read("cpu.stat").split("usage_usec ", 1)[1].split()[0])
                else:
                    value = ram_without_reclaimable_cache(directory)
                result[uid] = (directory.inode, value, flags)
        except FileNotFoundError:
            if base.exists():
                result[uid] = (None, None, int(flags | Flag.GAP))
            else:
                # An absent slice has no counters of its own. Outside processes still
                # make user coverage partial and are sampled separately where supported.
                result[uid] = (0, 0, int(flags))
        except (OSError, ValueError, IndexError, KeyError):
            result[uid] = (None, None, int(flags | Flag.FAILED))
    return result


def ram_without_reclaimable_cache(directory):
    statistics = dict(line.split() for line in directory.read("memory.stat").splitlines())
    # cgroup v2 includes tmpfs and shared memory in both file and shmem.
    page_cache = int(statistics["file"]) - int(statistics["shmem"])
    reclaimable_slab = int(statistics["slab_reclaimable"])
    current = int(directory.read("memory.current"))
    if page_cache < 0 or reclaimable_slab < 0 or page_cache + reclaimable_slab > current:
        raise ValueError("cgroup memory counters changed between reads")
    return current - page_cache - reclaimable_slab


class Directory:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.fd = os.open(self.path, os.O_DIRECTORY | os.O_RDONLY)
        self.inode = os.fstat(self.fd).st_ino
        return self

    def read(self, name):
        fd = os.open(name, os.O_RDONLY, dir_fd=self.fd)
        with os.fdopen(fd) as stream:
            return stream.read()

    def __exit__(self, *_):
        os.close(self.fd)


def host_cpu():
    fields = list(map(int, (PROC / "stat").read_text().splitlines()[0].split()[1:9]))
    return sum(fields) - sum(fields[3:5]), sum(fields)


def host_memory():
    fields = dict((line.split(":", 1)[0], int(line.split()[1]) * 1024)
                  for line in (PROC / "meminfo").read_text().splitlines()
                  if ":" in line)
    ram = (fields["MemTotal"] - fields["MemAvailable"], fields["MemTotal"])
    total, free = fields.get("SwapTotal"), fields.get("SwapFree")
    swap = (total - free, total) if total is not None and free is not None and 0 <= free <= total else None
    return ram, swap
