"""Connect using the role-specific password file. All persisted timestamps are UTC epoch µs."""
import os
from pathlib import Path

import pymysql


def connect(role, *, autocommit=False):
    explicit = os.environ.get("ADM_SECRET_FILE")
    secret = Path(explicit) if explicit else Path(os.environ.get("ADM_SECRET_DIR", "/etc/adm-accounting/secrets")) / role
    return pymysql.connect(
        host=os.environ.get("ADM_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("ADM_DB_PORT", "14336" if role == "collector" else "3306")),
        user=f"adm_{role}",
        password=secret.read_text().strip(),
        database="accounting",
        init_command="SET time_zone = '+00:00'",
        charset="utf8mb4",
        autocommit=autocommit,
        connect_timeout=3,
        read_timeout={"report": 130, "monitor": 20}.get(role, 6),
        write_timeout=6,
    )
