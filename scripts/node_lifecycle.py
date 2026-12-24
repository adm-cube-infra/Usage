"""Reconcile one IAM node on this Usage host. Invoked by the restricted site agent."""
import fcntl
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tempfile

from bootstrap_db import mysql
from instance_guard import canonical, expected_site, require_site
from topology import retire, render, inventory, stream_home


HOMES = Path("/home")


def replace(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
        os.fchmod(output.fileno(), mode)
    Path(output.name).replace(path)


def forwarding(home, key_file, ip, alternate=None):
    """Validate the specific restricted account before disabling it."""
    stream = home / ".ssh/authorized_keys"
    parked = stream.with_name("authorized_keys.detached")
    if stream.exists() or parked.exists():
        if (home.resolve() != home or stream.parent.resolve() != stream.parent
                or stream.is_symlink() or parked.is_symlink()
                or stream.exists() and parked.exists()
                or pwd.getpwnam(home.name).pw_dir != str(home)):
            raise ValueError("unexpected Usage forwarding identity")
        key = " ".join(key_file.read_text().split()[:2])
        line = (stream if stream.exists() else parked).read_text().strip()
        if (not re.fullmatch("ssh-ed25519 [A-Za-z0-9+/]{68}", key)
                or not any(line.startswith(f'from="{addr}",restrict,port-forwarding,')
                           for addr in (ip, alternate) if addr)
                or not line.endswith(" " + key) or "\n" in line):
            raise ValueError("unexpected Usage forwarding key")
    return stream, parked


WRITER = {"writer-probe", "writer-address", "writer-set", "writer-revert", "writer-finish"}


def valid_ip(ip):
    if not isinstance(ip, str) or str(IPv4Address(ip)) != ip:
        raise ValueError("invalid node address")
    return ip


def writer(action, node, uid, site, params, key, manifest, rows, record):
    old = valid_ip(params["host"])
    new = valid_ip(params.get("new", old))
    if record["host"] not in (old, new) or (old != new and action not in ("writer-address", "writer-probe")):
        raise ValueError("Usage source address mismatch")
    home = stream_home(node) or HOMES / ("usage" + node[1:])
    public = key / "stream.pub"
    secret = key / "secrets/collector"
    auth = home / ".ssh/authorized_keys"
    journal = secret.parent / "writer-change.json"
    files = [auth, public, secret]
    if (any(p.resolve() != p or not p.is_file() for p in [manifest, *files])
            or journal.is_symlink() or auth.with_name("authorized_keys.detached").exists()
            or pwd.getpwnam(home.name).pw_dir != str(home)):
        raise ValueError("invalid Usage writer files")
    current = [p.read_text() for p in files]
    if action in ("writer-revert", "writer-finish", "writer-set"):
        tx = params["tx"]
        if not re.fullmatch("[0-9a-f]{32}", tx):
            raise ValueError("invalid writer transaction")
        if journal.exists():
            state = json.loads(journal.read_text())
            if (state["identity"] != [tx, node, uid, site, old] or any(
                    value not in (a, b) for value, a, b in zip(
                        current, state["before"], state["after"], strict=True))):
                raise ValueError("writer transaction conflict")
            if action == "writer-finish":
                if current != state["after"]:
                    raise ValueError("unfinished writer switch")
                journal.unlink()
                return True
            if action != "writer-revert":
                raise ValueError("resolve existing writer transaction first")
            # A lost reply or a partial switch must restore the exact old files.
            apply_keys(node, files, state["before"])
            journal.unlink()
            return True
        if action != "writer-set":
            return True  # Already rolled back or finalized.
    elif journal.exists():
        raise ValueError("writer change in progress")

    forwarding(home, public, old, new)
    if not re.fullmatch("[0-9a-f]{64}", current[2].strip()):
        raise ValueError("invalid current collector credential")
    if action == "writer-address":
        line = current[0].replace(f'from="{old}",', f'from="{new}",', 1)
        record["host"] = new
        if line != current[0]:
            replace(auth, line.encode(), auth.stat().st_mode & 0o777)
        try:
            replace(manifest, json.dumps(rows).encode(), manifest.stat().st_mode & 0o777)
        except BaseException:
            if line != current[0]:
                replace(auth, current[0].encode(), auth.stat().st_mode & 0o777)
            raise
    if action == "writer-set":
        stream, password = params["stream"], params["collector"]
        if (not re.fullmatch("ssh-ed25519 [A-Za-z0-9+/]{68}", stream)
                or not re.fullmatch("[0-9a-f]{64}", password)):
            raise ValueError("invalid replacement credentials")
        prefix = current[0].rsplit(" ssh-ed25519 ", 1)[0]
        after = [prefix + " " + stream + "\n", stream + "\n", password]
        state = dict(identity=[tx, node, uid, site, old], before=current, after=after)
        replace(journal, json.dumps(state).encode(), 0o600)
        apply_keys(node, files, after)
    return True


def apply_keys(node, files, values):
    password = values[2].strip()
    if not re.fullmatch("[0-9a-f]{64}", password):
        raise ValueError("invalid collector credential")
    mysql(f"ALTER USER 'adm_collector_{node}'@'%' IDENTIFIED BY '{password}'")
    for index, (path, value) in enumerate(zip(files, values, strict=True)):
        replace(path, value.encode(), 0o600 if index == 2 else path.stat().st_mode & 0o777)


def reconcile(action, node, uid, site, params=None):
    if action not in WRITER | {"detach", "restore", "retire"} or not re.fullmatch("c[1-9][0-9]{0,2}", node):
        raise ValueError("invalid node lifecycle request")
    canonical(uid)
    if canonical(site) != expected_site()[0]:
        raise ValueError("wrong Usage installation")
    require_site(mysql)
    key = Path.cwd().parent / node
    manifest = Path.cwd() / "applications.json"
    rows = json.loads(manifest.read_text()) if manifest.exists() else []
    matched = [row for row in rows if row["id"] == node and "usageGid" in row]
    bound = mysql(f"SELECT instance_uuid FROM accounting.cluster_node WHERE node_id='{node}'").strip()
    if not matched:
        if bound or (key / "secrets/collector").exists():
            raise ValueError("missing Usage node mapping")
        if action in WRITER:
            if action != "writer-probe":
                raise ValueError("unregistered Usage writer")
            return False
        return
    record, = matched
    if (record.get("instance") != uid or bound and bound != uid
            or record.get("retired") and action != "retire"):
        raise ValueError("mismatching Usage node UUID")
    if action in WRITER:
        if bound != uid or mysql(f"SELECT instance_uuid FROM accounting.cluster_node "
                f"WHERE node_id='{node}' AND NOT retired").strip() != uid:
            raise ValueError("missing or retired Usage writer")
        return writer(action, node, uid, site, params, key, manifest, rows, record)
    home = stream_home(node) or HOMES / ("usage" + node[1:])
    stream, parked = forwarding(home, key / "stream.pub", record["host"])
    if action == "restore":
        if parked.exists():
            if bound != uid:
                raise ValueError("missing collector")
            mysql(f"ALTER USER 'adm_collector_{node}'@'%' ACCOUNT UNLOCK")
            mysql(f"UPDATE accounting.cluster_node SET enabled=1 WHERE node_id='{node}' "
                  f"AND instance_uuid='{uid}' AND NOT retired")
            parked.replace(stream)
        return
    if stream.exists():
        stream.replace(parked)
    if parked.exists() and subprocess.run(
        ["loginctl", "show-user", home.name], capture_output=True
    ).returncode == 0:
        subprocess.run(["loginctl", "terminate-user", home.name], check=True, timeout=15)
    if action == "detach":
        mysql(f"ALTER USER IF EXISTS 'adm_collector_{node}'@'%' ACCOUNT LOCK")
        mysql(f"UPDATE accounting.cluster_node SET enabled=0 WHERE node_id='{node}' "
              f"AND instance_uuid='{uid}' AND NOT retired")
        return
    retire(node, uid)
    if not bound:
        mysql(f"ALTER USER IF EXISTS 'adm_collector_{node}'@'%' ACCOUNT LOCK")
    record["retired"] = True
    active = inventory(rows)
    replace(manifest, json.dumps(rows).encode(), manifest.stat().st_mode & 0o777)
    render(active)
    subprocess.run(["docker", "compose", "up", "-d", "--no-deps", "--no-build", "--wait", "web"],
                   timeout=100, check=True)
    parked.unlink(missing_ok=True)
    (key / "secrets/collector").unlink(missing_ok=True)


if __name__ == "__main__":
    os.umask(0o077)
    with Path(".node-lifecycle.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if sys.argv[1] in WRITER:
            print(json.dumps(reconcile(*sys.argv[1:], params=json.load(sys.stdin))))
        else:
            reconcile(*sys.argv[1:])
