"""Test through the chosen loopback ports or through the live TLS reverse proxy."""
import argparse
import csv
import http.client
import io
import json
import re
import socket
import ssl
import sys
import urllib.parse
import zipfile
from http.cookies import SimpleCookie


class Target:
    def __init__(self, domain, address, tls, ports):
        self.domain, self.address, self.tls, self.ports = domain, address, tls, ports
        self.cookies = SimpleCookie()

    def request(self, path, method="GET", form=None, extra=None, expected=200, cookie=True):
        path_kind = path.split("/")[1].split("?")[0]
        port = 443 if self.tls else self.ports.get(path_kind, self.ports["portal"])
        conn = (http.client.HTTPSConnection(self.domain, port, timeout=30, context=ssl.create_default_context())
                if self.tls else http.client.HTTPConnection(self.domain, port, timeout=30))
        conn._create_connection = lambda addr, *args, **kwargs: socket.create_connection((self.address, addr[1]), *args, **kwargs)
        headers = {"Host": self.domain}
        if cookie and self.cookies:
            headers["Cookie"] = "; ".join(f"{key}={value.value}" for key, value in self.cookies.items())
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers.update(extra or {})
        conn.request(method, path, urllib.parse.urlencode(form) if form is not None else None, headers)
        response = conn.getresponse()
        body = response.read()
        result = response.headers
        if cookie:
            for value in result.get_all("Set-Cookie", []):
                self.cookies.load(value)
        conn.close()
        if response.status != expected:
            raise AssertionError(f"{method} {path}: expected {expected}, got {response.status}")
        if path.startswith(("/report", "/monitor", "/auth")):
            assert "no-store" in result.get("Cache-Control", ""), path
        return body, result


def csrf(html):
    value = re.search(rb'name="csrf" value="([^"]+)"', html)
    assert value
    return value[1].decode()


def run(target, password):
    for path in ("/report", "/report/", "/monitor", "/monitor/",
                 "/monitor/assets/vendor/chart.umd.min.js", "/report/assets/style.css", "/report/assets/report.js"):
        _, headers = target.request(path, expected=303, cookie=False)
        assert headers["Location"].startswith("/?next=")
    for path in ("/auth/api/csrf", "/report/api/preview", "/report/export/csv", "/report/export/xlsx",
                 "/monitor/api/live", "/monitor/api/history?metric=cpu"):
        target.request(path, expected=401, extra={"X-WEBAUTH-USER": "admin", "X-Forwarded-User": "admin"}, cookie=False)
    target.request("/monitor/api/live", expected=401, extra={"Upgrade": "websocket"}, cookie=False)
    target.request("/auth/login", "POST", {"username": "admin", "password": password}, expected=403)
    page, _ = target.request("/?next=/report/")
    assert b'class="account-menu"' not in page
    _, headers = target.request("/auth/login", "POST",
                                {"username": "admin", "password": password, "next": "/report/", "csrf": csrf(page)},
                                expected=303)
    assert headers["Location"] == "/report/"
    session = target.cookies["__Host-adm_session"]
    assert session.value and session["secure"] and session["httponly"]
    assert session["samesite"] == "Lax" and session["path"] == "/" and not session["domain"]
    token = session.value
    for path in ("/", "/report/", "/monitor/"):
        page, _ = target.request(path)
        assert b'class="account-menu"' in page
        assert b'href="/auth/password"' in page and b'action="/auth/logout"' in page
    target.request("/assets/account-menu.js")
    target.request("/report/assets/report.js")
    target.request("/monitor/assets/monitor.js")
    target.request("/monitor/assets/vendor/chart.umd.min.js")
    for grain in ("base", "hour", "day", "week", "month", "year", "total"):
        body, _ = target.request(f"/report/api/preview?grain={grain}")
        parsed = json.loads(body)
        assert parsed["columns"] and all(len(r) == len(parsed["columns"]) for r in parsed["rows"])
        print("report", grain, "rows", len(parsed["rows"]))
    for dataset in ("gpu", "devices", "login", "health"):
        body, _ = target.request(f"/report/api/preview?scope={dataset}")
        parsed = json.loads(body)
        assert parsed["columns"] and all(len(r) == len(parsed["columns"]) for r in parsed["rows"])
        print("report", dataset, "rows", len(parsed["rows"]))
    live, _ = target.request("/monitor/api/live")
    state = json.loads(live)
    assert not state["stale"] and state["writer"]["db"] == "ok"
    print("live snapshot providers", ", ".join(sorted(state["providers"])))
    history, _ = target.request("/monitor/api/history?metric=cpu&hours=1")
    assert json.loads(history)["points"]
    csv_bytes, h = target.request("/report/export/csv")
    assert h.get_content_type() == "text/csv"
    decoded = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    assert len(decoded) > 8
    xlsx, h = target.request("/report/export/xlsx")
    assert h.get_content_type().endswith("spreadsheetml.sheet")
    with zipfile.ZipFile(io.BytesIO(xlsx)) as z:
        assert z.testzip() is None and "xl/worksheets/sheet1.xml" in z.namelist()
    target.request("/auth/logout", "POST", {}, expected=403)
    body, _ = target.request("/auth/api/csrf")
    target.request("/auth/logout", "POST", json.loads(body), expected=303)
    for path in ("/auth/api/csrf", "/monitor/api/live", "/report/api/preview"):
        target.request(path, cookie=False, extra={"Cookie": f"__Host-adm_session={token}"}, expected=401)
    print("authentication, no-store, CSRF, single sign-on, logout, and CSV/XLSX checks passed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("domain")
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--address", default="127.0.0.1")
    parser.add_argument("--web", type=int, default=14883)
    parser.add_argument("--portal", type=int)
    parser.add_argument("--report", type=int)
    parser.add_argument("--monitor", type=int)
    parser.add_argument("--password-from-stdin", action="store_true")
    args = parser.parse_args()
    ports = {"portal": args.portal or args.web, "report": args.report or args.web, "monitor": args.monitor or args.web}
    run(Target(args.domain, args.address, args.tls, ports),
        sys.stdin.readline().rstrip("\n") if args.password_from_stdin else "admin")


if __name__ == "__main__":
    main()
