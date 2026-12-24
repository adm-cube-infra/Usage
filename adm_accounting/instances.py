"""Deployment identities. A UUID alone never authorizes reuse of a database."""

import hashlib
import hmac
import os
import re
from pathlib import Path
from uuid import UUID


def canonical(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f-]{36}", value):
        raise ValueError("需要完整的小写实例 UUID")
    parsed = UUID(value)
    if not parsed.int or str(parsed) != value:
        raise ValueError("无效实例 UUID")
    return value


def site_guard(instance, key):
    uid = canonical(instance)
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("缺少实例密钥")
    return uid, hmac.new(bytes.fromhex(key), uid.encode(), hashlib.sha256).hexdigest()


def check_guard(actual, expected):
    if not actual or actual[0] != expected[0] or not hmac.compare_digest(actual[1], expected[1]):
        raise ValueError("台账实例与数据库不匹配，请复核原站点凭据和数据卷")


def node_uuid():
    configured = os.environ.get("ADM_NODE_UUID")
    marker = Path("/etc/cube-node-uuid")
    if marker.exists():
        registered = marker.read_text().strip()
        if configured and configured != registered:
            raise ValueError("节点 UUID 与登记不符")
        configured = registered
    return canonical(configured)
