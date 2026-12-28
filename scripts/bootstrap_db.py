"""Apply numbered SQL migrations and reconcile scoped application grants."""

import os
import re
import subprocess
from pathlib import Path


def mysql(sql):
    cmd = [
        "docker",
        "compose",
        "exec",
        "-T",
        "db",
        "sh",
        "-c",
        'export MYSQL_PWD="$(cat /run/secrets/root)"; '
        "exec mysql --protocol=socket -uroot --batch --skip-column-names",
    ]
    return subprocess.run(
        cmd, input=sql, text=True, stdout=subprocess.PIPE, check=True
    ).stdout


def migrate():
    done = set(mysql("SELECT version FROM accounting.schema_migration;").splitlines())
    for path in sorted(Path("db/migrations").glob("[0-9]*.sql")):
        if path.stem in done:
            continue
        if not re.fullmatch(r"[0-9]+_[a-z0-9_]+", path.stem):
            raise ValueError("unexpected migration name")
        mysql(
            f"USE accounting;\n{path.read_text()}\n"
            f"INSERT INTO schema_migration(version) VALUES ('{path.stem}');\n"
        )
        print("applied", path.stem)


def main():
    if "CUBE_INSTANCE_UUID" in os.environ or Path("compose.cube.yaml").exists() and Path(".env").exists() and re.search(
        r"^CUBE_INSTANCE_UUID=", Path(".env").read_text(), re.M
    ):
        from instance_guard import require_site
        require_site(mysql, initialize=True)
    mysql("""
        CREATE DATABASE IF NOT EXISTS accounting CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;
        CREATE TABLE IF NOT EXISTS accounting.schema_migration (
            version VARCHAR(64) PRIMARY KEY,
            applied_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
        ) ENGINE=InnoDB;
    """)
    migrate()

    directory = Path(os.environ.get("ADM_ETC", "/etc/adm-accounting")) / "secrets"
    grants = {
        "portal": {
            "portal_setting": "SELECT, UPDATE",
            "cube_scope": "SELECT, UPDATE",
            "cube_receipt": "SELECT, INSERT",
            "portal_grant": "SELECT, INSERT, DELETE",
            "portal_account": "SELECT, INSERT, UPDATE",
            "portal_session": "SELECT, INSERT, UPDATE, DELETE",
            "login_throttle": "SELECT, INSERT, UPDATE, DELETE",
        },
        "report": {
            "portal_grant": "SELECT",
            **{
                table: "SELECT"
                for table in (
                    "identity",
                    "identity_name",
                    "gpu_device",
                    "gpu_capability",
                    "login_session",
                    "metric",
                    "zero_coverage",
                    "provider_health",
                    "collection_config",
                )
            },
            "portal_account": "SELECT (name, role, generation, enabled, issuer, subject)",
            "portal_session": "SELECT, UPDATE (seen_us)",
        },
        "monitor": {
            **{
                table: "SELECT"
                for table in (
                    "identity",
                    "gpu_device",
                    "gpu_capability",
                    "metric",
                    "zero_coverage",
                    "provider_health",
                )
            },
            "portal_account": "SELECT (name, role, generation, enabled, issuer, subject)",
            "portal_session": "SELECT, UPDATE (seen_us)",
        },
    }
    for role, tables in grants.items():
        secret = (directory / role).read_text().strip()
        if not re.fullmatch(r"[a-f0-9]{64}", secret):
            raise ValueError(f"invalid {role} secret format")
        account = f"'adm_{role}'@'%'"
        mysql(f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY '{secret}';")
        mysql(
            "\n".join(
                f"GRANT {priv} ON accounting.{table} TO {account};"
                for table, priv in tables.items()
            )
        )


if __name__ == "__main__":
    main()
