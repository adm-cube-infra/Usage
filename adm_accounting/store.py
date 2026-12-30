"""Durable bounded outbox. MySQL remains the sole historical database."""
import hashlib
import json
import logging
import sqlite3
import threading
import uuid

from .database import connect
from .instances import canonical
from .host import wall_us

LOG = logging.getLogger(__name__)


def stable_json(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def revision(value):
    return hashlib.sha256(stable_json(value).encode()).hexdigest()[:32]


class SpoolFull(RuntimeError):
    pass


class Spool:
    def __init__(self, path, bytes_max, instance=None):
        self.instance = canonical(instance) if instance is not None else None
        self.path = path
        self.bytes_max = bytes_max
        self.db = self.open()
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS outbox (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, created INTEGER NOT NULL,
                payload BLOB NOT NULL, bytes INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS state (id TEXT PRIMARY KEY, json TEXT NOT NULL);
        """)
        if self.instance:
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO state VALUES('node_uuid',?)", (stable_json(self.instance),))
            if self.read("node_uuid", None) != self.instance:
                self.db.close()
                raise ValueError("采集缓存来自其他节点")
        # Bound the physical database as well as the useful payload. Metadata and SQLite page
        # overhead have a separate bounded margin. WAL checkpointing is automatic.
        self.db.execute(f"PRAGMA max_page_count={bytes_max // 4096 + 16384}")

    def open(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def read(self, item, default):
        row = self.db.execute("SELECT json FROM state WHERE id=?", (item,)).fetchone()
        return json.loads(row[0]) if row else default

    def status(self, db=None):
        db = self.db if db is None else db
        count, used, oldest = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes), 0), MIN(created) FROM outbox").fetchone()
        return {"pending": count, "bytes": used, "oldest_us": oldest, "limit_bytes": self.bytes_max}

    def put(self, payload, state):
        import zlib
        if payload and self.instance:
            payload = dict(payload, node_uuid=self.instance)
        encoded = zlib.compress(stable_json(payload).encode(), 3) if payload else b""
        with self.db:
            if encoded:
                if self.status()["bytes"] + len(encoded) > self.bytes_max:
                    raise SpoolFull("durable outbox reached its byte limit")
                self.db.execute("INSERT INTO outbox(id,created,payload,bytes) VALUES (?,?,?,?)",
                                (uuid.uuid4().hex, wall_us(), encoded, len(encoded)))
            self.db.executemany("""INSERT INTO state VALUES (?,?)
                ON CONFLICT(id) DO UPDATE SET json=excluded.json""",
                [(key, stable_json(value)) for key, value in state.items()])


class Writer(threading.Thread):
    def __init__(self, spool):
        super().__init__(name="mysql-writer", daemon=True)
        self.spool = spool
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.status = {"db": "starting"}

    def run(self):
        import zlib
        local = self.spool.open()
        connection = None
        delay = 1
        last_ping = 0
        while not self.stop.is_set():
            try:
                rows = local.execute(
                    "SELECT seq,id,created,payload FROM outbox ORDER BY seq LIMIT 1").fetchall()
                if not rows:
                    now = wall_us()
                    if now - last_ping >= 5_000_000:
                        if connection is None:
                            connection = connect("collector")
                        connection.ping(reconnect=False)
                        last_ping = now
                        self.status = {"db": "ok", "checked_us": now}
                        delay = 1
                    self.wake.wait(0.5)
                    self.wake.clear()
                    continue
                seq, key, created, compressed = rows[0]
                if connection is None:
                    connection = connect("collector")
                payload = json.loads(zlib.decompress(compressed))
                if payload.get("node_uuid") != self.spool.instance:
                    raise ValueError("缓存批次来自其他节点")
                apply(connection, bytes.fromhex(key), created, payload)
                with local:
                    local.execute("DELETE FROM outbox WHERE seq=?", (seq,))
                self.status = {"db": "ok", "checked_us": wall_us(), "last_commit_us": wall_us()}
                last_ping = wall_us()
                delay = 1
            except Exception as exc:
                if connection:
                    connection.close()
                    connection = None
                if self.status.get("db") != "unavailable":
                    LOG.warning("MySQL writer unavailable (%s)", type(exc).__name__)
                self.status = {"db": "unavailable", "error": type(exc).__name__, "checked_us": wall_us()}
                self.stop.wait(delay)
                delay = min(20, delay * 2)
        if connection:
            connection.close()
        local.close()


def apply(connection, key, created, data):
    try:
        with connection.cursor() as cur:
            if "node_uuid" in data:
                cur.execute("SELECT node_uuid FROM writer_identity")
                if cur.fetchone() != (canonical(data["node_uuid"]),):
                    raise ValueError("采集批次与数据库授权节点不匹配")
            cur.execute("INSERT IGNORE INTO applied_batch(id,created_us) VALUES (%s,%s)", (key, created))
            if cur.rowcount == 0:
                connection.commit()
                return
            if rows := data.get("identities"):
                cur.executemany("""INSERT INTO identity VALUES (%s,%s,%s,%s,%s,%s) AS incoming
                    ON DUPLICATE KEY UPDATE name=IF(incoming.last_us>=identity.last_us,incoming.name,identity.name),
                    state=IF(incoming.last_us>=identity.last_us,incoming.state,identity.state),
                    last_us=GREATEST(identity.last_us,incoming.last_us)""", rows)
            if data.get("node_uuid") and (rows := data.get("native")):
                cur.executemany("INSERT IGNORE INTO native_identity "
                                "(identity_id,uid,name,first_us,subject) VALUES (%s,%s,%s,%s,%s)", rows)
            if rows := data.get("names"):
                cur.executemany("INSERT IGNORE INTO identity_name VALUES (%s,%s,%s)", rows)
            if rows := data.get("devices"):
                cur.executemany("""INSERT INTO gpu_device VALUES (%s,%s,%s,%s,%s,%s,%s) AS incoming
                    ON DUPLICATE KEY UPDATE capacity=COALESCE(incoming.capacity,gpu_device.capacity),
                    last_us=GREATEST(gpu_device.last_us,incoming.last_us)""", rows)
            if rows := data.get("capabilities"):
                cur.executemany("""INSERT INTO gpu_capability VALUES (%s,%s,%s,%s,%s) AS incoming
                    ON DUPLICATE KEY UPDATE last_us=GREATEST(gpu_capability.last_us,incoming.last_us)""", rows)
            if data.get("config"):
                cur.execute("INSERT IGNORE INTO collection_config VALUES (%s,%s,%s)", data["config"])
            if rows := data.get("sessions"):
                cur.executemany("""INSERT INTO login_session VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) AS incoming
                    ON DUPLICATE KEY UPDATE
                    end_us=IF(incoming.changed_us>=login_session.changed_us,incoming.end_us,login_session.end_us),
                    confirmed_us=GREATEST(login_session.confirmed_us,incoming.confirmed_us),
                    source=IF(incoming.changed_us>=login_session.changed_us,incoming.source,login_session.source),
                    quality=IF(incoming.changed_us>=login_session.changed_us,incoming.quality,login_session.quality),
                    changed_us=GREATEST(login_session.changed_us,incoming.changed_us)""", rows)
            if rows := data.get("facts"):
                cur.executemany("""INSERT INTO metric VALUES
                    (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                [(*row[:5], key, *row[5:]) for row in rows])
            if rows := data.get("zero_coverage"):
                cur.executemany("""INSERT INTO zero_coverage VALUES
                    (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                [(*row[:4], key, *row[4:7], stable_json(row[7])) for row in rows])
            if rows := data.get("health"):
                cur.executemany("""INSERT INTO provider_health VALUES
                    (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                                [(*row[:3], key, *row[3:]) for row in rows])
        connection.commit()
    except Exception:
        connection.rollback()
        raise
