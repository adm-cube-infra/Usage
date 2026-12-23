"""Read a dedicated transient cgroup while running three small child processes."""
import os
import subprocess
import sys
import time
from pathlib import Path

from statistics import median

ROOT = Path("/sys/fs/cgroup")


def read_cpu(path):
    fields = dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())
    return int(fields["usage_usec"])


def measure():
    path = ROOT / Path("/proc/self/cgroup").read_text().split("0::", 1)[1].strip().lstrip("/")
    before, parent_before = read_cpu(path), read_cpu(path.parent)
    baseline_ram = int((path / "memory.current").read_text())
    measured = []
    code = """import time
page = bytearray(16 * 1024 * 1024)
for i in range(0, len(page), 4096):
    page[i] = 1
limit = time.process_time() + .115
while time.process_time() < limit:
    pass
time.sleep(.35)
"""
    for _ in range(3):
        proc = subprocess.Popen([sys.executable, "-c", code])
        while proc.poll() is None:
            measured.append(int((path / "memory.current").read_text()))
            time.sleep(.035)
        if proc.returncode:
            raise SystemExit("probe child failed")
    cpu = read_cpu(path) - before
    parent_cpu = read_cpu(path.parent) - parent_before
    maximum = max(measured)
    assert 320_000 <= cpu <= 800_000, cpu
    assert parent_cpu >= cpu - 20_000, (cpu, parent_cpu)
    assert maximum - baseline_ram >= 12 * 1024 * 1024, (maximum, baseline_ram)
    print(f"scope CPU usec {cpu}, parent CPU usec {parent_cpu}, "
          f"memory baseline {baseline_ram}, median {median(measured)}, peak {maximum}")


if __name__ == "__main__":
    measure()
