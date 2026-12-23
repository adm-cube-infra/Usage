"""Sanitized capability evidence from the production snapshot for our two test PIDs."""
import json
import re
import sys
import time
from pathlib import Path

wanted = set(map(int, sys.argv[2:]))
vendor = sys.argv[1]
sample_times = set()
for _ in range(8):
    try:
        data = json.loads(Path("/var/lib/adm-accounting/live/snapshot.json").read_text())["live"][vendor]
        if data["at_us"] not in sample_times:
            sample_times.add(data["at_us"])
            for device in data["devices"]:
                selected = [p for p in device["processes"] if p["pid"] in wanted]
                if selected:
                    print(json.dumps({"at_us": data["at_us"], "gpu_index": device["index"],
                        "busy_pct": device["busy"], "capability": device["quality"],
                        "processes": [{k: p[k] for k in ("pid", "sm", "vram", "sample_us")}
                                      for p in selected]}), flush=True)
    except (OSError, KeyError):
        pass
    time.sleep(0.45)

for pid in wanted:
    keys = set()
    for fd in Path(f"/proc/{pid}/fdinfo").glob("*"):
        try:
            link = fd.parent.parent / "fd" / fd.name
            if re.search(r"/dev/(?:nvidia|mxcd|dri/)", str(link.resolve())):
                keys.update(line.split(":", 1)[0] for line in fd.read_text().splitlines())
        except OSError:
            pass
    print("PID", pid, "GPU fdinfo keys", ", ".join(sorted(keys)) or "none")
