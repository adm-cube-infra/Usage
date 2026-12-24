"""Generate Usage registration, live mounts and legacy import inventory from IAM."""

import json
import subprocess
import re
import sys
from pathlib import Path

from instance_guard import canonical, require_site
from bootstrap_db import mysql


def inventory(apps):
    nodes = {}
    indexes = set()
    instances = set()
    aliases = set()
    for a in apps:
        if "usageGid" not in a:
            continue
        key = a["id"]
        uid = canonical(a["instance"])
        if key in aliases or uid in instances:
            raise ValueError("duplicate node alias or UUID")
        aliases.add(key)
        instances.add(uid)
        if a.get("retired") or a.get("toolkit_paused"):
            continue
        label = a.get("usageLabel", a["title"])
        if (
            not re.fullmatch("[a-z][a-z0-9]{0,15}", key)
            or key == "m"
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
        nodes[key] = dict(label=label, index=idx, instance=uid)
    return nodes


def load():
    return inventory(json.loads(Path("applications.json").read_text()))


def legacy(nodes):
    return {k: v["index"] for k, v in nodes.items() if v["index"] is not None}


def stream_home(node):
    """Legacy hosts use usage1 etc., Toolkit installs a per-instance user."""
    marker = Path(".toolkit-instance")
    if not marker.exists():
        return None
    uid = canonical(marker.read_text().strip())
    if not re.fullmatch("c[1-9][0-9]{0,2}", node):
        raise ValueError("invalid stream node")
    return Path("/home") / ("cu" + uid.replace("-", "")[:16] + node)


def render(nodes):
    content = Path("compose.cube.yaml").read_text().rstrip() + "\n"
    for key in nodes:
        live = stream_home(key) or Path("..") / key
        content += f"      - {live}/live:/run/adm-live/{key}:ro\n"
    out = Path("compose.override.yaml")
    tmp = out.with_suffix(".new")
    tmp.write_text(content)
    tmp.replace(out)


def seed(nodes, only=None):
    require_site(mysql)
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
    if not nodes:
        return
    seen = mysql("SELECT node_id,instance_uuid,retired FROM accounting.cluster_node").splitlines()
    for line in seen:
        alias, uid, retired = line.split("\t")
        for name, row in nodes.items():
            if (name == alias or row["instance"] == uid) and (name != alias or uid != row["instance"] or int(retired)):
                raise ValueError("node id or UUID conflicts with a previous registration")
    values = ",".join(
        f"('{k}','{v['instance']}',CONVERT(0x{v['label'].encode().hex()} USING utf8mb4),{int(only is None)})"
        for k, v in nodes.items()
    )
    mysql(
        "INSERT INTO accounting.cluster_node(node_id,instance_uuid,label,enabled) VALUES "
        + values
        + " ON DUPLICATE KEY UPDATE enabled=enabled"
    )
    for key, path in paths.items():
        provision(key, path, nodes[key]['instance'])


def sync(nodes):
    """Reconcile an explicit Toolkit selection without deleting historical facts."""
    from cluster_schema import assert_binding
    from instance_guard import expected_site
    if canonical(Path(".toolkit-instance").read_text().strip()) != expected_site()[0]:
        raise ValueError("wrong Usage deployment")
    seed(nodes)
    rows = json.loads(Path("applications.json").read_text())
    for row in rows:
        alias = row["id"]
        if row.get("retired") or not any(row.get(k) for k in ("toolkit_paused", "toolkit_resume", "toolkit_detached")):
            continue
        assert_binding(alias, row["instance"])
        if row.get("toolkit_paused") or row.get("toolkit_detached"):
            mysql(f"UPDATE accounting.cluster_node SET enabled=0 WHERE node_id='{alias}';"
                  f"ALTER USER 'adm_collector_{alias}'@'%' ACCOUNT LOCK")
            for pid in mysql(f"SELECT ID FROM information_schema.processlist WHERE user='adm_collector_{alias}'").splitlines():
                mysql(f"KILL CONNECTION {int(pid)}")
        elif not (stream_home(alias) / ".ssh/authorized_keys.detached").exists():
            mysql(f"ALTER USER 'adm_collector_{alias}'@'%' ACCOUNT UNLOCK;"
                  f"UPDATE accounting.cluster_node SET enabled=1 WHERE node_id='{alias}'")
        row.pop("toolkit_resume", None)
    path = Path("applications.json")
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(rows))
    tmp.replace(path)


def verify(nodes):
    require_site(mysql)

    from cluster_schema import assert_binding
    for key, node in nodes.items():
        assert_binding(key, node["instance"])
    retired = set(mysql("SELECT node_id FROM accounting.cluster_node WHERE retired").splitlines())
    expected = set(nodes)
    registered = set(
        mysql("SELECT node_id FROM accounting.cluster_node WHERE enabled").splitlines()
    )
    roles = {k: set() for k in ("monitor", "report", "collector")}
    for line in mysql("SELECT User FROM mysql.user WHERE Host='%'").splitlines():
        for role, ids in roles.items():
            prefix = "adm_" + role + "_"
            if line.startswith(prefix):
                alias = line[len(prefix):]
                if alias not in retired:
                    ids.add(alias)
    mounts = set(
        re.findall(
            r"(?:\.\./|/home/cu[0-9a-f]{16})([a-z][a-z0-9]*)/live:/run/adm-live/\1:ro",
            Path("compose.override.yaml").read_text(),
        )
    )
    for what, actual in dict(registered=registered, mounts=mounts, **roles).items():
        if expected != actual:
            raise RuntimeError(f"{what} catalog mismatch {sorted(expected ^ actual)}")
    for key in nodes:
        if not ((stream_home(key) or Path("..") / key) / "live").is_dir():
            raise RuntimeError("missing live path " + key)
    print("Usage inventory verified", *nodes)


def retire(node, uid):
    if not re.fullmatch("[a-z][a-z0-9]{0,15}", node):
        raise ValueError("node id")
    canonical(uid)
    require_site(mysql)
    existing = mysql(f"SELECT instance_uuid FROM accounting.cluster_node WHERE node_id='{node}'").strip()
    if not existing:
        return
    if existing != uid:
        raise ValueError("retire UUID mismatch")
    mysql(f"""UPDATE accounting.cluster_node SET enabled=FALSE, retired=TRUE, generation=generation+1
         WHERE node_id='{node}' AND instance_uuid='{uid}' AND NOT retired;
         ALTER USER IF EXISTS 'adm_collector_{node}'@'%' ACCOUNT LOCK;
         ALTER USER IF EXISTS 'adm_monitor_{node}'@'%' ACCOUNT LOCK;""")
    for role in ("collector", "monitor"):
        for pid in mysql(f"SELECT ID FROM information_schema.processlist WHERE user='adm_{role}_{node}'").splitlines():
            mysql(f"KILL CONNECTION {int(pid)}")


if __name__ == "__main__":
    action = sys.argv[1]
    if action == "retire":
        retire(*sys.argv[2:])
        sys.exit(0)
    nodes = load()
    if action == "render":
        render(nodes)
    elif action == "verify":
        verify(nodes)
    elif action == "sync":
        sync(nodes)
    elif action == "seed":
        if any((Path("../unified") / k).exists() for k in ("published", "writing")):
            sys.exit("initialization forbidden on active cluster")
        seed(nodes)
    elif action == "probe":
        if any((Path("../unified") / k).exists() for k in ("published", "writing")):
            sys.exit("probe forbidden on active cluster")
        probe = Path("scripts/writer_probe.py").read_text()
        payload = {
            k: [(Path("..") / k / "secrets/collector").read_text().strip(), nodes[k]["instance"]] for k in nodes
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
