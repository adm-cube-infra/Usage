"""Select accounts from the local Compute generation; never query IAM on a sample."""
import hashlib
import json
import logging
import os
import re
from uuid import UUID
from pathlib import Path

POLICY = Path("/var/lib/cube-replica/active/policy")
PASSWD = Path("/etc/passwd")
NODE = Path("/etc/cube-node")
INSTANCE = Path("/etc/cube-node-uuid")
_warning = False


def _permitted():
    data = json.loads(POLICY.read_bytes())
    bundle = data["bundle"]
    raw = json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode()
    node = NODE.read_text().strip()
    if (not node or bundle["node"] != node
            or not bundle["instance"] or bundle["instance"] != INSTANCE.read_text().strip()
            or bundle["instance"] != os.environ["ADM_NODE_UUID"]
            or hashlib.sha256(raw).hexdigest() != data["proof"]):
        raise ValueError("Compute snapshot does not match this instance")
    group = "cube-ssh-" + node
    # NSS already applied local UID overrides. Match login names, not the directory UID.
    return {name for name, user in bundle["users"].items()
            if user["active"] is True and group in user["groups"]}


def eligible_uids(config, candidates, busy):
    """Keep independent accounts and actual jobs even during policy convergence."""
    global _warning
    if os.getenv("ADM_COMPUTE_POLICY") != "1":
        return set(candidates)
    files = {}
    service_uids = set()
    for line in PASSWD.read_text().splitlines():
        fields = line.split(":")
        if len(fields) != 7 or not fields[2].isdigit():
            continue
        name, _, number, _, comment, home, shell = fields
        uid = int(number)
        if Path(shell).name in {"false", "nologin", "sync"}:
            service_uids.add(uid)
            continue
        # Toolkit stream accounts use a real shell for the restricted SSH command.
        # Never exclude independent people merely by name prefix or high UID.
        if (50000 <= uid <= 59999 and shell == "/bin/sh" and home == "/home/" + name
                and re.fullmatch(r"cu[0-9a-f]{16}c[1-9][0-9]{0,2}", name)):
            try:
                if UUID(comment).hex[:16] == name[2:18]:
                    service_uids.add(uid)
                    continue
            except ValueError:
                pass
        files[name] = uid
    try:
        permitted = _permitted()
        _warning = False
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        if not _warning:
            logging.warning("Compute policy unavailable (%s), tracking local accounts and running jobs only",
                            type(exc).__name__)
            _warning = True
        permitted = set()
    return {uid for uid, entry in candidates.items()
            if uid not in service_uids and (uid in busy or files.get(entry.pw_name) == uid
                                            or entry.pw_name in permitted)}
