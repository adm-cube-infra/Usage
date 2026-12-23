"""Read login1 lifecycle events and corroborate matching terminal records."""
import asyncio
import sqlite3

from dbus_next import BusType, Message, MessageType
from dbus_next.aio import MessageBus

from .core import SECOND

SERVICE = "org.freedesktop.login1"
MANAGER = "/org/freedesktop/login1"
SESSION = SERVICE + ".Session"


class Login:
    def __init__(self):
        self.runner = asyncio.Runner()
        self.bus = None
        self.changed = True
        self.last = {}

    async def call(self, path, interface, member, signature="", body=None):
        response = await self.bus.call(Message(destination=SERVICE, path=path, interface=interface,
                                               member=member, signature=signature, body=body or []))
        if response.message_type == MessageType.ERROR:
            raise RuntimeError(response.error_name)
        return response.body

    def signal(self, message):
        if message.message_type == MessageType.SIGNAL:
            self.changed = True

    async def open(self):
        self.bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        self.bus.add_message_handler(self.signal)
        for rule in (
            "type='signal',sender='org.freedesktop.login1',interface='org.freedesktop.login1.Manager'",
            "type='signal',sender='org.freedesktop.login1',path_namespace='/org/freedesktop/login1/session',interface='org.freedesktop.DBus.Properties'",
        ):
            reply = await self.bus.call(Message(destination="org.freedesktop.DBus",
                                                path="/org/freedesktop/DBus",
                                                interface="org.freedesktop.DBus", member="AddMatch",
                                                signature="s", body=[rule]))
            if reply.message_type == MessageType.ERROR:
                raise RuntimeError(reply.error_name)

    async def properties(self, entry):
        session_id, uid, name, _, path = entry
        try:
            (wrapped,) = await self.call(path, "org.freedesktop.DBus.Properties", "GetAll", "s", [SESSION])
        except RuntimeError as exc:
            if exc.args[0].endswith(("UnknownObject", "NoSuchSession")):
                return None
            raise
        data = {key: item.value for key, item in wrapped.items()}
        if data.get("Class") not in {"user", "user-light", "user-early", "user-early-light"}:
            return None
        service = data.get("Service", "")
        kind = data.get("Type", "")
        if service.startswith("sshd") or service == "ssh":
            kind = "ssh"
        elif kind not in {"tty", "x11", "wayland", "mir"}:
            return None
        elif service in {"su", "su-l", "sudo", "sudo-i", "systemd-user", "gdm-launch-environment"}:
            return None
        return dict(id=session_id, uid=uid, name=name, kind=kind, tty=data.get("TTY", ""),
                    start=data["Timestamp"], closing=data.get("State") == "closing")

    async def collect(self, now, force):
        if self.bus is None:
            await self.open()
        # Drain pending signals before choosing the inexpensive cached path.
        await asyncio.sleep(0.015)
        if self.changed or force:
            self.changed = False
            (entries,) = await self.call(MANAGER, SERVICE + ".Manager", "ListSessions")
            details = await asyncio.gather(*(self.properties(entry) for entry in entries))
            self.last = {row["id"]: row for row in details if row}
        sessions = {key: value.copy() for key, value in self.last.items()}
        add_wtmp_logout(sessions, now)
        return sessions

    def sample(self, now, force):
        try:
            return self.runner.run(asyncio.wait_for(self.collect(now, force), timeout=2))
        except Exception:
            if self.bus:
                self.bus.disconnect()
            self.bus = None
            self.changed = True
            raise

    def close(self):
        if self.bus:
            self.bus.disconnect()
        self.runner.close()


def add_wtmp_logout(sessions, now):
    if not sessions:
        return
    # Correlate only a unique record on username and TTY near the login1 start.
    # Never use "most recent logout for username"; simultaneous logins share a name.
    term_sessions = [row for row in sessions.values() if row["tty"] and row["kind"] in ("ssh", "tty")]
    if not term_sessions:
        return
    try:
        with sqlite3.connect("file:/var/log/wtmp.db?mode=ro", uri=True, timeout=0.05) as db:
            for row in term_sessions:
                if not row["closing"]:
                    continue
                tty = row["tty"].removeprefix("/dev/")
                hits = db.execute("""SELECT Login,Logout FROM wtmp
                    WHERE Type=3 AND User=? AND TTY IN (?,?) AND Login BETWEEN ? AND ?
                    AND (Service IS NULL OR Service IN ('sshd','login')) LIMIT 2""",
                    (row["name"], tty, "/dev/" + tty,
                     row["start"] - 4 * SECOND, row["start"] + 4 * SECOND)).fetchall()
                if len(hits) == 1 and hits[0][1] and hits[0][0] <= hits[0][1] <= now:
                    row["wtmp_end"] = hits[0][1]
    except sqlite3.Error:
        pass
