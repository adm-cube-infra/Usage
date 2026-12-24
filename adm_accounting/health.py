"""Loopback readiness check used by Compose before returning from a release."""
import http.client
import os


def main():
    if os.getenv("CUBE_ISSUER") or os.getenv("CUBE_INSTANCE_UUID"):
        from .database import connect
        with connect("portal", autocommit=True):
            pass
    for path, expected in (("/", 200), ("/report/api/preview", 401), ("/monitor/api/live", 401)):
        connection = http.client.HTTPConnection("127.0.0.1", 8080, timeout=2)
        try:
            connection.request("GET", path, headers={"Host": os.environ["ADM_HOST"]})
            result = connection.getresponse()
            if result.status != expected:
                raise SystemExit(1)
        finally:
            connection.close()


if __name__ == "__main__":
    main()
