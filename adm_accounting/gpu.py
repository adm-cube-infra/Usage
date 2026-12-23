"""Read-only GPU providers. Native calls run outside the accounting process."""
import multiprocessing
import os
import subprocess
from pathlib import Path

from .core import Flag, Metric, SECOND
from .host import process, wall_us

UNAVAILABLE = (1 << 64) - 1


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
        self.cursors = {}

    def close(self):
        self.nv.nvmlShutdown()

    def query(self, fn, *args):
        try:
            return fn(*args), 0
        except self.nv.NVMLError as e:
            return None, int(e.value)

    def utilization(self, device_id, handle):
        nv = self.nv
        since = self.cursors.get(device_id, wall_us() - 2 * SECOND)
        if abs(wall_us() - since) > 30 * SECOND:
            since = wall_us() - 2 * SECOND
        samples, rc = self.query(nv.nvmlDeviceGetProcessUtilization, handle, since)
        if rc == nv.NVML_ERROR_NOT_FOUND:
            return {}, "no_new_sample"
        if rc:
            unsupported = (nv.NVML_ERROR_NOT_SUPPORTED, nv.NVML_ERROR_FUNCTION_NOT_FOUND)
            return {}, "unsupported" if rc in unsupported else f"nvml_error_{rc}"
        latest = {}
        for value in sorted(samples, key=lambda item: item.timeStamp):
            if value.timeStamp > since:
                latest[value.pid] = (number(value.smUtil, 100), value.timeStamp)
        self.cursors[device_id] = max((x[1] for x in latest.values()), default=since)
        return latest, "supported"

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
            utilization_by_pid, sm = self.utilization(uuid, handle)
            now = wall_us()
            for pid, row in rows.items():
                value, sampled = utilization_by_pid.get(pid, (None, None))
                row["sm"] = value if sampled is not None and 0 <= now - sampled <= 3 * SECOND else None
                row["sample_us"] = sampled
            # A utilization sample from a PID that already exited cannot establish exclusive ownership.
            transient = bool(set(utilization_by_pid) - set(rows))
            device = {
                "id": "nvidia:" + uuid, "vendor": "NVIDIA", "model": model or "NVIDIA",
                "pci": pci.busId if pci else "", "index": index, "driver": self.driver,
                "capacity": memory.total if memory else None, "vram": memory.used if memory else None,
                "busy": number(utilization.gpu, 100) if utilization else None,
                "complete": not any(process_status) and not active_mig and not transient,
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
        processes = {}
        groups = {}
        for row in dev["processes"]:
            pid = row["pid"]
            context = process(pid, row["sample_us"], reject_mps=dev["vendor"] == "NVIDIA")
            if pid in processes:
                # Different contexts or partitions may overlap. Preserve the PID, with unknown bytes.
                processes[pid]["vram"] = None
                complete = False
                continue
            row["uid"] = context["uid"] if context else None
            row["identity"] = identities.get(row["uid"])
            row["start"] = context["start"] if context else None
            row["boot"] = context["boot"] if context else None
            if context is None or context["uid"] is None:
                complete = False
            if context is None:
                row["sm"] = None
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
            vram = sum(row["vram"] or 0 for row in rows) if complete and all(
                row["vram"] is not None for row in rows) else None
            sm = rows[0]["sm"] if complete and len(rows) == 1 else None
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
            live_users.append({"identity": identity, "vram": vram, "sm": sm, "inferred": inferred})
            all_tracked_vram += vram or 0
        dev["users"] = live_users
        live_memory = dev["effective_vram"]["used"] if "effective_vram" in dev else memory
        dev["unattributed_vram"] = max(0, live_memory - all_tracked_vram) if live_memory is not None else None
        dev["processes"] = list(processes.values())
        dev["complete"] = complete
    return metrics


def available(vendor, helper):
    if vendor == "nvidia":
        return Path("/dev/nvidiactl").exists()
    return Path(helper).is_file() and os.access(helper, os.X_OK)
