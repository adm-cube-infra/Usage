"""Exercise password change persisted across reinitialization, plus database fail-closed."""
import os
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import urlencode
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from https_acceptance import Target, csrf

DOMAIN = "adm-test.invalid"
PORTS = {route: int(os.environ.get("ADM_WEB_PORT", "24880")) for route in ("portal", "report", "monitor")}


def compose(*args):
    subprocess.run(["docker", "compose", *args], check=True, stdout=subprocess.DEVNULL)


def login(target, password, status=303):
    page, _ = target.request("/")
    target.request("/auth/login", "POST", {"username": "admin", "password": password,
                                           "csrf": csrf(page), "next": "//external.invalid/"}, expected=status)


def concurrent_export(target, token):
    day = (datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)).isoformat()
    query = urlencode({"start": day, "end": day, "grain": "base", "metric": "ram", "selection_submitted": 1,
                       "user": "1a" * 16})
    observer = Target(DOMAIN, "127.0.0.1", False, PORTS)
    overlap = False
    with ThreadPoolExecutor(max_workers=1) as executor:
        export = executor.submit(target.request, "/report/export/xlsx?" + query)
        while not export.done():
            started = time.monotonic()
            observer.request("/monitor/api/live", cookie=False, extra={"Cookie": f"__Host-adm_session={token}"})
            overlap |= not export.done() and time.monotonic() - started < 1.5
            time.sleep(0.05)
        file, _ = export.result()
    assert overlap, "no live response within the polling interval while the export was active"
    with ZipFile(BytesIO(file)) as archive:
        assert archive.read("xl/worksheets/sheet1.xml").count(b"<row ") >= 12_000
    print("12,000-row XLSX export completed while the live monitor responded within its polling interval", flush=True)


def main():
    target = Target(DOMAIN, "127.0.0.1", False, PORTS)
    login(target, "admin")
    token = target.cookies["__Host-adm_session"].value
    concurrent_export(target, token)
    second = Target(DOMAIN, "127.0.0.1", False, PORTS)
    login(second, "admin")
    secondary = second.cookies["__Host-adm_session"].value
    page, _ = target.request("/auth/password")
    password = secrets.token_urlsafe(32)
    form = {"old": "mistyped", "new": password, "confirm": password, "csrf": csrf(page)}
    target.request("/auth/password", "POST", form, expected=400)
    target.request("/auth/password", "POST", {**form, "old": "admin"}, expected=303)
    for stale in (token, secondary):
        target.request("/report/api/preview", cookie=False, extra={"Cookie": f"__Host-adm_session={stale}"}, expected=401)
    compose("restart", "web")
    compose("up", "-d", "--no-deps", "--wait", "--wait-timeout", "60", "web")
    compose("run", "--rm", "-T", "--no-deps", "web", "python", "-m", "adm_accounting.manage", "init")
    login(target, "admin", 401)
    login(target, password)
    target.request("/report/api/preview")
    print("password mutation, generation revocation, container restart, and idempotent initialization passed", flush=True)

    compose("stop", "db")
    target.request("/report/api/preview", expected=503)
    target.request("/monitor/api/live", expected=503)
    # The separate collector continues appending to its spool during the isolated outage.
    time.sleep(8)
    assert os.path.exists(os.environ["ADM_STATE"] + "/outbox.sqlite")
    print("database-backed authentication failed closed during isolated outage", flush=True)
    compose("up", "-d", "--wait", "--wait-timeout", "90", "db")
    target.request("/report/api/preview")
    print("application recovered with same account and session after DB restart", flush=True)


if __name__ == "__main__":
    main()
