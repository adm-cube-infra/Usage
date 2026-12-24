"""One-time offline import of an explicitly verified pre-UUID collector state."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import zlib
from .instances import canonical


def adopt(directory, uid):
    canonical(uid)
    source = directory / "outbox.sqlite"
    dest = directory / "instances" / uid / "outbox.sqlite"
    if not source.is_file() or dest.exists():
        raise ValueError("original queue missing or new queue already exists")
    marker = directory / "legacy-queue.uuid"
    try:
        with marker.open("x") as f:
            f.write(uid)
    except FileExistsError:
        if marker.read_text() != uid:
            raise ValueError("legacy queue already assigned to a different node")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        copy = Path(tmp) / "outbox.sqlite"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original, \
                closing(sqlite3.connect(copy)) as db:
            original.backup(db)
            db.execute("PRAGMA journal_mode=DELETE")
            with db:
                db.execute("INSERT INTO state VALUES('node_uuid',?)", (json.dumps(uid),))
                for seq, payload in db.execute("SELECT seq,payload FROM outbox ORDER BY seq"):
                    batch = json.loads(zlib.decompress(payload))
                    if "node_uuid" in batch:
                        raise ValueError("expected an unassigned legacy queue")
                    batch["node_uuid"] = uid
                    data = zlib.compress(json.dumps(batch, separators=(",", ":")).encode(), 3)
                    db.execute("UPDATE outbox SET payload=?,bytes=? WHERE seq=?", (data, len(data), seq))
        os.link(copy, dest)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("node")
    parser.add_argument("uuid")
    args = parser.parse_args()
    if Path("/etc/cube-node").read_text().strip() != args.node or \
       Path("/etc/cube-node-uuid").read_text().strip() != args.uuid:
        parser.error("verify node authentication and UUID before migration")
    adopt(Path(os.environ.get("ADM_STATE", "/var/lib/adm-accounting")), args.uuid)
