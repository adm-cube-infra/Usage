"""Read-only GPU providers. Native calls run outside the accounting process."""
import multiprocessing
import os
import subprocess
from pathlib import Path

from .core import Flag, Metric, SECOND
from .host import process, wall_us

UNAVAILABLE = (1 << 64) - 1
SM_MAX_AGE_US = 3 * SECOND


def number(value, maximum=UNAVAILABLE - 1):
    return value if isinstance(value, int) and 0 <= value <= maximum else None


def without_reserved_vram(total, used, reserved):
    if total is None or used is None or reserved is None or reserved >= total:
        return None
    return {"used": max(0, used - reserved), "capacity": total - reserved, "reserved": reserved}


class Nvidia:
    def __init__(self):
        import pynvml
        self.nv = pynvml
        self.nv.nvmlInit()
        self.driver = self.nv.nvmlSystemGetDriverVersion()
        self.started_us = wall_us()
        self.process_samples = {}
        self.process_activity = {}

    def close(self):
        self.nv.nvmlShutdown()

    def query(self, fn, *args):
        try:
            return fn(*args), 0
        except self.nv.NVMLError as e:
            return None, int(e.value)

    def utilization(self, device_id, handle):
        nv = self.nv
        now = wall_us()
        if now < self.started_us:
            self.started_us = now
            self.process_samples.clear()
            self.process_activity.clear()
        # A device-wide watermark can hide a sample that arrived late for a different PID.
        since = max(0, now - SM_MAX_AGE_US)
        samples, rc = self.query(nv.nvmlDeviceGetProcessUtilization, handle, since)
        if rc and rc != nv.NVML_ERROR_NOT_FOUND:
            unsupported = (nv.NVML_ERROR_NOT_SUPPORTED, nv.NVML_ERROR_FUNCTION_NOT_FOUND)
            status = "unsupported" if rc in unsupported else f"nvml_error_{rc}"
            return {}, set(), set(), status
        now = wall_us()
        previous = self.process_samples.get(device_id, {})
        recent = {pid: sample for pid, sample in previous.items() if 0 <= now - sample[1] <= SM_MAX_AGE_US}
        activity = {pid: stamp for pid, stamp in self.process_activity.get(device_id, {}).items()
                    if 0 <= now - stamp <= SM_MAX_AGE_US}
        fresh = set()
        active = set()
        for item in samples or ():
            stamp = item.timeStamp
            if not 0 <= now - stamp <= SM_MAX_AGE_US:
                continue
            if stamp > activity.get(item.pid, 0):
                activity[item.pid] = stamp
                active.add(item.pid)
            sm = number(item.smUtil, 100)
            if sm is not None and stamp > recent.get(item.pid, (None, 0))[1]:
                recent[item.pid] = (sm, stamp)
                if stamp > self.started_us:
                    fresh.add(item.pid)
        self.process_samples[device_id] = recent
        self.process_activity[device_id] = activity
        return recent, fresh, active, "supported" if active or fresh else "no_new_sample"

    def effective_memory(self, handle):
        nv = self.nv
        version = getattr(nv, "nvmlMemory_v2", None)
        if version is None:
            return None
        memory, _ = self.query(nv.nvmlDeviceGetMemoryInfo, handle, version)
        if memory is None or not 0 <= memory.free <= memory.total < UNAVAILABLE:
            return None
        # The v2 used field on some drivers already excludes reserved bytes.
        return without_reserved_vram(memory.total, memory.total - memory.free, number(memory.reserved))

    def sample(self):
        nv = self.nv
        devices = []
        for index in range(nv.nvmlDeviceGetCount()):
            handle, handle_rc = self.query(nv.nvmlDeviceGetHandleByIndex, index)
            if handle_rc:
                continue
            uuid, uuid_rc = self.query(nv.nvmlDeviceGetUUID, handle)
            if uuid_rc:
                continue
            model, _ = self.query(nv.nvmlDeviceGetName, handle)
            pci, _ = self.query(nv.nvmlDeviceGetPciInfo, handle)
            memory, mem_rc = self.query(nv.nvmlDeviceGetMemoryInfo, handle)
            utilization, util_rc = self.query(nv.nvmlDeviceGetUtilizationRates, handle)
            mig, _ = self.query(nv.nvmlDeviceGetMigMode, handle)
            active_mig = bool(mig and mig[0])
            rows = {}
            process_status = []
            for getter in (nv.nvmlDeviceGetComputeRunningProcesses, nv.nvmlDeviceGetGraphicsRunningProcesses):
                procs, rc = self.query(getter, handle)
                process_status.append(rc)
                for item in procs or ():
                    mem = number(item.usedGpuMemory)
                    if item.pid in rows:
                        old = rows[item.pid]["vram"]
                        # Compute and graphics report context memory for the same host PID.
                        rows[item.pid]["vram"] = max((v for v in (old, mem) if v is not None), default=None)
                        if old is not None and mem is not None and old != mem:
                            rows[item.pid]["vram"] = None
                    else:
                        rows[item.pid] = {"pid": item.pid, "vram": mem}
            recent, fresh, active, sm = self.utilization(uuid, handle)
            for pid, row in rows.items():
                value, sampled = recent.get(pid, (None, None))
                row["sm"] = value if pid in fresh else None
                row["recent_sm"] = value
                row["invalid_sm"] = pid in active and pid not in fresh
                row["sample_us"] = sampled
            # A utilization sample from a PID that already exited cannot establish exclusive ownership.
            transient = bool(active - rows.keys())
            memory_complete = not any(process_status) and not active_mig
            device = {
                "id": "nvidia:" + uuid, "vendor": "NVIDIA", "model": model or "NVIDIA",
                "pci": pci.busId if pci else "", "index": index, "driver": self.driver,
                "capacity": memory.total if memory else None, "vram": memory.used if memory else None,
                "busy": number(utilization.gpu, 100) if utilization else None,
                "complete": memory_complete and not transient, "memory_complete": memory_complete,
                "quality": {"process": process_status, "utilization": util_rc, "memory": mem_rc,
                            "process_utilization": sm, "partitioned": active_mig,
                            "interface": "NVML"},
                "processes": list(rows.values()),
            }
            effective = self.effective_memory(handle)
            if effective is not None:
                device["effective_vram"] = effective
            devices.append(device)
        if not devices:
            raise RuntimeError("NVML returned no usable devices")
        return devices


class Metax:
    def __init__(self, helper):
        self.proc = subprocess.Popen([helper], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, encoding="utf-8", errors="replace")

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=0.5)

    def sample(self):
        self.proc.stdin.write("sample\n")
        self.proc.stdin.flush()
        devices = {}
        driver = ""
        for _ in range(17000):
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MXSML helper exited")
            data = line.rstrip("\n").split("\t")
            if data[0] == ".":
                if not devices:
                    raise RuntimeError("MXSML returned no usable devices")
                return list(devices.values())
            if data[0] == "V":
                if int(data[1]):
                    raise RuntimeError(f"MXSML enumeration status {int(data[1])}")
                driver = data[2]
            elif data[0] == "D":
                _, i, uuid, model, pci, capacity, used, busy, ps, ms, bs, *optional = data
                if not uuid and not pci:
                    continue
                total, memory = number(int(capacity)), number(int(used))
                reserved = number(int(optional[0])) if optional else None
                device = {
                    "id": "metax:" + (uuid or f"{pci}:{model.replace(' ', '_')}"),
                    "vendor": "MetaX", "model": model or "MetaX", "pci": pci, "driver": driver,
                    "index": int(i), "capacity": total, "vram": memory,
                    "busy": number(int(busy), 100), "complete": int(ps) == 0, "processes": [],
                    "quality": {"process": int(ps), "memory": int(ms), "utilization": int(bs),
                                "interface": "MXSML_Xcore", "process_utilization": "unsupported"},
                }
                effective = without_reserved_vram(total, memory, reserved)
                if effective is not None:
                    device["effective_vram"] = effective
                devices[i] = device
            elif data[0] == "P" and data[1] in devices:
                _, i, pid, memory = data
                devices[i]["processes"].append({"pid": int(pid), "vram": number(int(memory)),
                                               "sm": None, "sample_us": None})
        raise RuntimeError("MXSML response exceeded limit")


def worker(channel, vendor, helper):
    provider = None
    try:
        while channel.recv():
            try:
                if provider is None:
                    provider = Nvidia() if vendor == "nvidia" else Metax(helper)
                channel.send((True, provider.sample()))
            except Exception as exc:
                channel.send((False, f"{type(exc).__name__}: {exc}"[:180]))
                return
    except (BrokenPipeError, EOFError):
        pass
    finally:
        if provider is not None:
            try:
                provider.close()
            except Exception:
                pass
        channel.close()


class GpuProcess:
    def __init__(self, vendor, timeout, helper):
        self.vendor = vendor
        self.timeout = timeout
        self.helper = helper
        self.child = None
        self.channel = None

    def sample(self):
        if self.child is None or not self.child.is_alive():
            self.close()
            ctx = multiprocessing.get_context("spawn")
            parent, child = ctx.Pipe()
            self.child = ctx.Process(target=worker, args=(child, self.vendor, self.helper), daemon=True)
            self.child.start()
            child.close()
            self.channel = parent
        if self.channel is None:
            raise TimeoutError("previous GPU worker has not exited")
        self.channel.send(True)
        if not self.channel.poll(self.timeout):
            self.close()
            raise TimeoutError("GPU provider timed out")
        try:
            ok, result = self.channel.recv()
        except EOFError:
            self.close()
            raise RuntimeError("GPU worker exited") from None
        if not ok:
            self.close()
            raise RuntimeError(result)
        return result

    def close(self):
        if self.channel is not None:
            try:
                self.channel.send(False)
            except (EOFError, OSError):
                pass
            self.channel.close()
            self.channel = None
        if self.child:
            self.child.join(0.15)
            if self.child.is_alive():
                self.child.kill()
                self.child.join(0.15)
            if not self.child.is_alive():
                self.child.close()
                self.child = None


def gpu_metrics(devices, identities):
    """Convert one device observation into fact samples and sanitized live rows."""
    metrics = []
    for dev in devices:
        gpu_id = dev["id"]
        busy = dev["busy"]
        memory = dev["vram"]
        complete = dev["complete"]
        memory_complete = dev.get("memory_complete", complete)
        nvidia = dev["vendor"] == "NVIDIA"
        processes = {}
        groups = {}
        for row in dev["processes"]:
            pid = row["pid"]
            if pid in processes:
                # Different contexts or partitions may overlap. Preserve the PID, with unknown bytes.
                processes[pid]["vram"] = None
                complete = memory_complete = False
                continue
            context = process(pid, row["sample_us"], reject_mps=nvidia)
            if context is None and row["sample_us"] is not None and row["sm"] is None:
                # A cached SM sample can predate a reused PID. Recheck current memory ownership without it.
                row["recent_sm"] = row["sample_us"] = None
                context = process(pid, reject_mps=nvidia)
            row["uid"] = context["uid"] if context else None
            row["identity"] = identities.get(row["uid"])
            row["start"] = context["start"] if context else None
            row["boot"] = context["boot"] if context else None
            if context is None or context["uid"] is None:
                complete = memory_complete = False
            if context is None:
                row["sm"] = row["recent_sm"] = row["sample_us"] = None
            processes[pid] = row
            if row["identity"]:
                groups.setdefault(row["identity"], []).append(row)
        quality = 0 if complete else Flag.UNATTRIBUTED
        def emit(kind, value, user="", flags=0):
            metrics.append((user, gpu_id, kind, value, int(flags), None))

        emit(Metric.GPU_BUSY, busy * 1000 if busy is not None else None, flags=Flag.FAILED if busy is None else 0)
        emit(Metric.VRAM, memory, flags=Flag.FAILED if memory is None else 0)
        emit(Metric.GPU_KNOWN, 1 if complete else None, flags=quality)
        all_tracked_vram = 0
        live_users = []
        for identity, rows in groups.items():
            known_bytes = [row["vram"] for row in rows if row["vram"] is not None]
            known_vram = sum(known_bytes) if known_bytes else None
            all_bytes_known = len(known_bytes) == len(rows)
            vram = known_vram if complete and all_bytes_known else None
            single = rows[0] if complete and len(rows) == 1 else {}
            sm = single.get("sm")
            exclusive = complete and len(rows) == len(processes)
            inferred = busy if sm is None and exclusive else None
            source = dev["quality"]["process_utilization"]
            direct_flags = Flag.UNSUPPORTED if source == "unsupported" else Flag.UNATTRIBUTED
            emit(Metric.GPU_OCCUPIED, 1, identity, Flag.ESTIMATED)
            emit(Metric.GPU_PRESENT_KNOWN, 1 if complete else None, identity, quality)
            emit(Metric.VRAM, vram, identity, quality or (Flag.PARTIAL if vram is None else 0))
            emit(Metric.GPU_SM, sm * 1000 if sm is not None else None, identity, 0 if sm is not None else direct_flags)
            emit(Metric.GPU_INFERRED, inferred * 1000 if inferred is not None else None, identity,
                 Flag.INFERRED if inferred is not None else direct_flags)
            live_users.append({
                "identity": identity, "vram": known_vram,
                "vram_partial": known_vram is not None and not (memory_complete and all_bytes_known),
                "sm": sm, "recent_sm": single.get("recent_sm", sm), "sample_us": single.get("sample_us"),
                "inferred": inferred,
            })
            all_tracked_vram += known_vram or 0
        dev["users"] = live_users
        live_memory = dev["effective_vram"]["used"] if "effective_vram" in dev else memory
        dev["unattributed_vram"] = max(0, live_memory - all_tracked_vram) if live_memory is not None else None
        dev["processes"] = list(processes.values())
        dev["complete"] = complete
        dev["memory_complete"] = memory_complete
    return metrics


def available(vendor, helper):
    if vendor == "nvidia":
        return Path("/dev/nvidiactl").exists()
    return Path(helper).is_file() and os.access(helper, os.X_OK)

class SmWindows:
    """Summarize five consecutive one-second intervals for stable NVIDIA processes."""

    INTERVALS = 5

    def __init__(self):
        self.reset()

    def reset(self):
        self.start = None
        self.rounds = 0
        self.samples = {}
        self.display = {}

    def observe(self, devices, now):
        current = {}
        single = {}
        for device in devices:
            if (not device["complete"] or device["quality"]["process_utilization"]
                    not in ("supported", "no_new_sample")):
                continue
            owners = {}
            for row in device["processes"]:
                identity = row["identity"]
                if not identity:
                    continue
                key = (device["id"], identity, row["boot"], row["pid"], row["start"])
                owners.setdefault(identity, []).append(key)
                if not row.get("invalid_sm") and row["boot"] and row["start"] is not None:
                    current[key] = row
            for user in device["users"]:
                keys = owners.get(user["identity"], [])
                if len(keys) == 1 and keys[0] in current:
                    single[keys[0]] = user

        if self.start is None:
            self.start = now
            self.samples = {key: [] for key in current}
            self.single = set(single)
        else:
            self.rounds += 1
            self.single.intersection_update(single)
            self.samples = {key: values for key, values in self.samples.items() if key in current}
            for key, values in self.samples.items():
                row = current[key]
                if row["sm"] is not None:
                    values.append((row["sm"], row["sample_us"]))

        result = None
        self.display = {key: value for key, value in self.display.items() if key in current}
        if self.rounds == self.INTERVALS:
            facts = []
            self.display = {}
            if 4.5 * SECOND <= now - self.start <= 5.5 * SECOND:
                for key, values in self.samples.items():
                    # Only complete windows reach this point. Missing engine samples contribute zero.
                    avg = sum(v for v, _ in values) * 1000 // self.INTERVALS
                    idle_count = self.INTERVALS - len(values)
                    self.display[key] = {
                        "value": avg / 1000, "estimated_idle": not values, "end_us": now,
                        "idle_count": idle_count,
                        "sample_us": values[-1][1] if values else None,
                    }
                    if key in self.single:
                        flags = Flag.IDLE_ESTIMATE if idle_count else 0
                        facts.append((key[1], key[0], avg, flags))
            result = self.start, facts
            self.start = now
            self.rounds = 0
            self.samples = {key: [] for key in current}
            self.single = set(single)

        for key, summary in self.display.items():
            current[key]["sm_window"] = summary
            if key in single:
                single[key]["sm_window"] = summary
        return result
