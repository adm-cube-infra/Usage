"""Run only against the dedicated, unpublished cluster database on M."""

from pathlib import Path
from datetime import datetime, timezone
from uuid import UUID
import json, os, subprocess, sys, re
from bootstrap_db import mysql
from cluster_schema import FACTS, assert_binding
from instance_guard import require_site
from topology import load, legacy

os.umask(0o077)
root = Path("../unified")
if (
    (root / "published").exists()
    or (root / "writing").exists()
    or Path.cwd() != Path("/root/lab/cluster")
    or sys.argv[1:] not in (["stage"], ["final"])
):
    sys.exit("Refusing to replace a published or unknown target")
nodes = load()
require_site(mysql)
for key, row in nodes.items():
    assert_binding(key, row["instance"])
sources = legacy(nodes)
if not sources or 1 not in sources.values() or set(sources) != set(nodes):
    sys.exit(
        "Legacy replacement requires a complete legacy source inventory. Add new nodes separately."
    )
phase = sys.argv[1]
if phase == "final":
    for node, n in sources.items():
        assert (
            subprocess.check_output(
                ["docker", "inspect", "-f", "{{.State.Running}}", f"usage{n}-web-1"],
                text=True,
            ).strip()
            == "false"
        )
        assert (
            mysql(
                f"SELECT COUNT(*) FROM information_schema.processlist WHERE user='adm_collector_{node}'"
            ).strip()
            == "0"
        )
backup = root / "backup" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
backup.mkdir(mode=0o700)
print(backup, flush=True)
mapping = json.loads(Path("mapping.json").read_text())
for node, n in sources.items():
    target = backup / f"{node}.sql"
    with target.open("xb") as f:
        subprocess.run(
            [
                "docker",
                "exec",
                f"usage{n}-db-1",
                "sh",
                "-c",
                "export MYSQL_PWD=$(cat /run/secrets/root);exec mysqldump -uroot --single-transaction --hex-blob --no-tablespaces --set-gtid-purged=OFF accounting",
            ],
            stdout=f,
            check=True,
        )
    db = f"import_{node}"
    mysql(
        f"CREATE DATABASE IF NOT EXISTS {db} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;USE {db};\n"
        + target.read_text()
    )
    # A local account never silently acquires access to the other node.
    assert mysql(
        f"SELECT name FROM {db}.portal_account WHERE issuer IS NULL ORDER BY name"
    ).splitlines() == ["admin", "legacy-a"]
    assert (
        mysql(
            f"SELECT count(*) FROM {db}.portal_account WHERE issuer IS NOT NULL AND (issuer<>'https://192.0.2.229/application/o/usage{n}/' OR subject IS NULL OR name<>concat('oidc:',subject) OR role<>'user')"
        ).strip()
        == "0"
    )
    assert (
        mysql(
            f"SELECT count(*) FROM {db}.portal_account WHERE name='legacy-a' AND enabled"
        ).strip()
        == "0"
    )
    assert not mysql(
        f"SELECT account FROM {db}.portal_grant WHERE account NOT LIKE 'oidc:%'"
    )
    print(db, target.stat().st_size, flush=True)

sql = ["USE accounting;START TRANSACTION;"]
for table in [
    "portal_session",
    "login_throttle",
    "portal_account",
    "portal_grant",
    "identity_owner",
    *["node_" + x for x in FACTS],
]:
    sql.append(f"DELETE FROM {table};")
sql.append(
    "UPDATE portal_setting SET registration="
    + " AND ".join(
        f"(SELECT registration FROM import_{k}.portal_setting)" for k in sources
    )
    + ";"
)
checks = []
for node, n in sources.items():
    src = f"import_{node}"
    uid_key = nodes[node]["instance"]
    for table in FACTS:
        if table == "zero_coverage" and not mysql(f"SHOW TABLES FROM {src} LIKE 'zero_coverage'"):
            checks.append(f"SELECT '{node}', '{table}',0,COUNT(*),0 FROM node_zero_coverage WHERE node_id='{node}';")
            continue
        sql.append(
            f"INSERT INTO node_{table} SELECT '{node}','{uid_key}',t.* FROM {src}.{table} t;"
        )
        cols = [
            line.split("\t")[0]
            for line in mysql(f"SHOW COLUMNS FROM {src}.{table}").splitlines()
        ]
        fields = ",".join(f"`{col}`" for col in cols)
        checks.append(f"""SELECT '{node}', '{table}',(SELECT COUNT(*) FROM {src}.{table}),
            (SELECT COUNT(*) FROM accounting.node_{table} WHERE node_id='{node}'),
            (SELECT COUNT(*) FROM (SELECT {fields} FROM {src}.{table} EXCEPT SELECT {fields} FROM accounting.node_{table} WHERE node_id='{node}') diff);""")
    sql.append(f"""INSERT INTO portal_account (name,password_hash,role,generation,enabled,issuer,subject,display_name)
        SELECT IF(issuer IS NULL AND {n}<>1,CONCAT('{node}-',name),name),password_hash,
        IF(issuer IS NULL AND {n}<>1,'user',role),generation,IF(issuer IS NULL AND {n}<>1,0,enabled),
        IF(issuer IS NULL,NULL,'https://192.0.2.229/application/o/usage/'),subject,display_name
        FROM {src}.portal_account AS s ON DUPLICATE KEY UPDATE
        enabled=portal_account.enabled AND s.enabled,generation=GREATEST(portal_account.generation,s.generation);
        INSERT INTO portal_grant(node_id,account,identity_id) SELECT '{node}',account,identity_id FROM {src}.portal_grant;""")
    for row in mysql(
        f"SELECT id,uid,name,first_us,last_us FROM {src}.identity"
    ).splitlines():
        ident, uid, name, first, last = row.split("\t")
        assert re.fullmatch("[0-9a-f]{32}", ident)
        spans = sorted(
            [
                m
                for m in mapping
                if m["node_uuid"] == uid_key
                and m["uid"] == int(uid)
                and m["user"] == name
            ],
            key=lambda x: x["start"],
        )
        if not spans or len({x["cube_id"] for x in spans}) != 1:
            continue
        if any(x["end"] != y["start"] for x, y in zip(spans, spans[1:])):
            continue
        if int(first) < datetime.fromisoformat(spans[0]["start"]).timestamp() * 1e6:
            continue
        if (
            spans[-1]["end"]
            and int(last) >= datetime.fromisoformat(spans[-1]["end"]).timestamp() * 1e6
        ):
            continue
        if not spans[0]["cube_id"]:
            continue
        sql.append(
            f"INSERT INTO identity_owner(node_id,identity_id,subject) VALUES ('{node}','{ident}','{UUID(spans[0]['cube_id'])}');"
        )
sql.append("COMMIT;")
mysql("\n".join(sql))
result = mysql("USE accounting;\n" + "\n".join(checks))
print(result, flush=True)
assert len(result.splitlines()) == len(sources) * len(FACTS)
for row in result.splitlines():
    _, _, old, new, diff = row.split("\t")
    assert old == new and diff == "0"
assert not mysql("""USE accounting;SELECT g.account FROM portal_grant g LEFT JOIN identity_owner o
 ON o.node_id=g.node_id AND o.identity_id=g.identity_id WHERE o.subject IS NULL OR CONCAT('oidc:',o.subject)<>g.account""")
for node, n in sources.items():
    assert not mysql(
        f"SELECT * FROM import_{node}.portal_grant EXCEPT SELECT account,identity_id FROM accounting.portal_grant WHERE node_id='{node}'"
    )
mysql("".join(f"DROP DATABASE import_{k};" for k in sources))
(backup / "verified").write_text(result)
print("verified", phase)
