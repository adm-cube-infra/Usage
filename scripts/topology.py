"""Generate Usage registration, live mounts and legacy import inventory from IAM."""

import json
import subprocess
import re
import sys
from pathlib import Path


def inventory(apps):
    nodes = {}
    indexes = set()
    for a in apps:
        if "usageGid" not in a:
            continue
        key = a["id"]
        label = a.get("usageLabel", a["title"])
        if (
            not re.fullmatch("[a-z][a-z0-9]{0,15}", key)
            or key == "m"
            or key in nodes
            or "host" not in a
            or not label.strip()
            or len(label) > 80
        ):
            raise ValueError("invalid Usage node")
        idx = a.get("legacyIndex")
        if idx is not None:
            if type(idx) != int or idx in indexes or not 1 <= idx < 1000 or idx == 3:
                raise ValueError("legacy index duplicate or reserved for unified DB")
            indexes.add(idx)
        nodes[key] = dict(label=label, index=idx)
    if not nodes:
        raise ValueError("empty Usage inventory")
    return nodes


def load():
    return inventory(json.loads(Path("applications.json").read_text()))


def legacy(nodes):
    return {k: v["index"] for k, v in nodes.items() if v["index"] is not None}


def render(nodes):
    content = Path("compose.cube.yaml").read_text().rstrip() + "\n"
    for key in nodes:
        content += f"      - ../{key}/live:/run/adm-live/{key}:ro\n"
    out = Path("compose.override.yaml")
    tmp = out.with_suffix(".new")
    tmp.write_text(content)
    tmp.replace(out)


def seed(nodes, only=None):
    from bootstrap_db import mysql
    from cluster_schema import provision

    paths = {k: Path("..") / k / "secrets/collector" for k in nodes}
    tokens = [p.read_text().strip() for p in paths.values()]
    if len(set(tokens)) != len(nodes) or any(
        not re.fullmatch("[a-f0-9]{64}", t) for t in tokens
    ):
        raise ValueError("collector credentials must be distinct and valid")
    if only is not None:
        if only not in nodes or not (Path("..") / only / "live").is_dir():
            raise ValueError("unknown node or missing live directory")
        nodes = {only: nodes[only]}
        paths = {only: paths[only]}
    values = ",".join(
        f"('{k}',CONVERT(0x{v['label'].encode().hex()} USING utf8mb4),{int(only is None)})"
        for k, v in nodes.items()
    )
    mysql(
        "INSERT INTO accounting.cluster_node(node_id,label,enabled) VALUES "
        + values
        + " ON DUPLICATE KEY UPDATE enabled=enabled"
    )
    for key, path in paths.items():
        provision(key, path)


def verify(nodes):
    from bootstrap_db import mysql

    expected = set(nodes)
    registered = set(
        mysql("SELECT node_id FROM accounting.cluster_node WHERE enabled").splitlines()
    )
    roles = {k: set() for k in ("monitor", "report", "collector")}
    for line in mysql("SELECT User FROM mysql.user WHERE Host='%'").splitlines():
        for role, ids in roles.items():
            prefix = "adm_" + role + "_"
            if line.startswith(prefix):
                ids.add(line[len(prefix) :])
    mounts = set(
        re.findall(
            r"\.\./([a-z][a-z0-9]*)/live:/run/adm-live/\1:ro",
            Path("compose.override.yaml").read_text(),
        )
    )
    for what, actual in dict(registered=registered, mounts=mounts, **roles).items():
        if expected != actual:
            raise RuntimeError(f"{what} catalog mismatch {sorted(expected ^ actual)}")
    for key in nodes:
        if not (Path("..") / key / "live").is_dir():
            raise RuntimeError("missing live path " + key)
    print("Usage inventory verified", *nodes)


if __name__ == "__main__":
    nodes = load()
    action = sys.argv[1]
    if action == "render":
        render(nodes)
    elif action == "verify":
        verify(nodes)
    elif action == "seed":
        if any((Path("../unified") / k).exists() for k in ("published", "writing")):
            sys.exit("initialization forbidden on active cluster")
        seed(nodes)
    elif action == "probe":
        if any((Path("../unified") / k).exists() for k in ("published", "writing")):
            sys.exit("probe forbidden on active cluster")
        probe = Path("scripts/writer_probe.py").read_text()
        payload = {
            k: (Path("..") / k / "secrets/collector").read_text().strip() for k in nodes
        }
        subprocess.run(
            [
                "docker",
                "compose",
                "run",
                "-T",
                "--rm",
                "--no-deps",
                "--entrypoint",
                "python",
                "web",
                "-c",
                probe,
            ],
            input=json.dumps(payload) + "\n",
            text=True,
            check=True,
        )
    elif action == "prepare":
        seed(nodes, sys.argv[2])
    elif action == "legacy":
        for k, i in legacy(nodes).items():
            print(k, i)
    elif action == "primary":
        print(next((k for k, i in legacy(nodes).items() if i == 1), ""))
    elif action == "nodes":
        print(*nodes)
    else:
        sys.exit(2)
