"""Connect using the role-specific password file. All persisted timestamps are UTC epoch µs."""

import os, re
from pathlib import Path

import pymysql


def connect(role, *, autocommit=False, node=None):
    explicit = os.environ.get("ADM_SECRET_FILE")
    secret = (
        Path(explicit)
        if explicit
        else Path(os.environ.get("ADM_SECRET_DIR", "/etc/adm-accounting/secrets"))
        / role
    )
    if role == "collector":
        node = os.environ.get("ADM_NODE_ID")
    elif role in ("report", "monitor") and node is None:
        from flask import g, has_request_context

        if has_request_context():
            node = g.get("node")
    if node is not None and not re.fullmatch("[a-z][a-z0-9]{0,15}", node):
        raise ValueError("无效的计算节点")
    username = f"adm_{role}" + (f"_{node}" if node else "")
    return pymysql.connect(
        host=os.environ.get("ADM_DB_HOST", "127.0.0.1"),
        port=int(
            os.environ.get("ADM_DB_PORT", "14336" if role == "collector" else "3306")
        ),
        user=username,
        password=secret.read_text().strip(),
        database="accounting",
        init_command="SET time_zone = '+00:00'",
        charset="utf8mb4",
        autocommit=autocommit,
        connect_timeout=3,
        read_timeout={"report": 130, "monitor": 20}.get(role, 6),
        write_timeout=6,
    )
