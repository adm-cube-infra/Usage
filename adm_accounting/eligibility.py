"""Select accounts from the local Compute generation; never query IAM on a sample."""
import hashlib
import json
import logging
import os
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
    files = {fields[0]: int(fields[2]) for fields in
             (line.split(":") for line in PASSWD.read_text().splitlines())
             if len(fields) == 7 and fields[2].isdigit()
             and Path(fields[6]).name not in {"false", "nologin", "sync"}}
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
            if uid in busy or files.get(entry.pw_name) == uid or entry.pw_name in permitted}
