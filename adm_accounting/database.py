"""Connect using the role-specific password file. All persisted timestamps are UTC epoch µs."""

import os, re
from pathlib import Path

import pymysql

from .instances import check_guard, site_guard, node_uuid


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
    connection = pymysql.connect(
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
    try:
        if role == "collector" and node:
            actual = node_uuid()
            with connection.cursor() as cur:
                cur.execute("SET @cube_node_uuid=%s", (actual,))
                cur.execute("SELECT node_uuid FROM writer_identity")
                if cur.fetchone() != (actual,):
                    raise ValueError("采集凭据与计算节点 UUID 不匹配")
            connection.commit()
        elif os.environ.get("CUBE_ISSUER") or os.environ.get("CUBE_INSTANCE_UUID"):
            key = (Path(os.getenv("ADM_SECRET_DIR", "/run/adm")) / "instance-key").read_text().strip()
            expected = site_guard(os.getenv("CUBE_INSTANCE_UUID"), key)
            with connection.cursor() as cur:
                cur.execute("SELECT instance_uuid,proof FROM cube_instance WHERE id=1")
                check_guard(cur.fetchone(), expected)
            connection.commit()
        return connection
    except Exception:
        connection.close()
        raise
