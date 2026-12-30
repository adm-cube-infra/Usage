"""Scope Usage facts by immutable node UUID, independently of display names and addresses."""

import json
import re
from pathlib import Path

from bootstrap_db import migrate, mysql
from instance_guard import canonical, require_site

FACTS = (
    "identity", "identity_name", "gpu_device", "gpu_capability", "login_session",
    "collection_config", "applied_batch", "metric", "provider_health", "zero_coverage",
)
NODE = "SUBSTRING_INDEX(SUBSTRING_INDEX(USER(),'@',1),'_',-1)"
UUID_TYPE = "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin"
ALIAS = "VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin"


def columns(table):
    return {line.split("\t")[0]: line.split("\t")
            for line in mysql("SHOW COLUMNS FROM accounting." + table).splitlines()}


def checked_mapping(mapping):
    if not isinstance(mapping, dict) or not all(re.fullmatch("[a-z][a-z0-9]{0,15}", n) for n in mapping):
        raise ValueError("invalid adoption inventory")
    if len(set(map(canonical, mapping.values()))) != len(mapping):
        raise ValueError("duplicate node UUID")
    rows = mysql("SELECT node_id FROM accounting.cluster_node").splitlines()
    if set(rows) != set(mapping):
        raise ValueError("unverified node mapping; leave history offline until all aliases are verified")
    return mapping


def stamp_table(raw, fact):
    cols = columns(raw)
    if "node_id" not in cols:
        mysql(f"ALTER TABLE accounting.{raw} ADD node_id {ALIAS} NOT NULL DEFAULT '' FIRST")
    if "node_uuid" not in cols:
        mysql(f"ALTER TABLE accounting.{raw} ADD node_uuid {UUID_TYPE} NULL AFTER node_id")
    cols = columns(raw)
    keys = [n for n, c in cols.items() if c[3] == "PRI" and n not in ("node_id", "node_uuid")]
    if cols["node_uuid"][2] == "YES":
        mysql(f"""USE accounting;
        UPDATE {raw} t JOIN cluster_node n ON n.node_id=t.node_id
            SET t.node_uuid=n.instance_uuid WHERE t.node_uuid IS NULL;
        ALTER TABLE {raw} DROP PRIMARY KEY,
            MODIFY node_uuid {UUID_TYPE} NOT NULL DEFAULT '',
            ADD PRIMARY KEY(node_uuid,{','.join(keys)}),
            ADD FOREIGN KEY(node_id,node_uuid) REFERENCES cluster_node(node_id,instance_uuid);
        """)
    if fact:
        # Trigger sets both columns from the authenticated MySQL username. Reject stale clients
        # before the first write, including existing sessions after ACCOUNT LOCK.
        fields = ",".join(f"`{n}`" for n in cols if n not in ("node_id", "node_uuid"))
        name = raw.removeprefix("node_")
        mysql(f"""USE accounting;
        CREATE OR REPLACE ALGORITHM=MERGE SQL SECURITY DEFINER VIEW {name} AS
          SELECT {fields} FROM {raw}
          WHERE node_uuid=(SELECT instance_uuid FROM cluster_node WHERE node_id={NODE})
          WITH CASCADED CHECK OPTION;
        DROP TRIGGER IF EXISTS bind_{name};
        DELIMITER //
        CREATE TRIGGER bind_{name} BEFORE INSERT ON {raw} FOR EACH ROW
        BEGIN
          IF SUBSTRING_INDEX(USER(),'@',1) <> 'root' THEN
            SET NEW.node_id={NODE};
            SET NEW.node_uuid=COALESCE(@cube_node_uuid,'');
            IF NOT EXISTS (SELECT 1 FROM cluster_node WHERE node_id=NEW.node_id
                         AND instance_uuid=NEW.node_uuid AND enabled AND NOT retired FOR SHARE) THEN
              SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Node UUID unavailable';
            END IF;
          END IF;
        END//
        DELIMITER ;
        """)
    else:
        mysql(f"""USE accounting;
        CREATE TRIGGER IF NOT EXISTS bind_{raw} BEFORE INSERT ON {raw} FOR EACH ROW
        SET NEW.node_uuid=(SELECT instance_uuid FROM cluster_node WHERE node_id=NEW.node_id AND NOT retired);
        """)


def native_schema():
    # Separate from metric views so older collectors keep their six-column contract.
    mysql(f"""USE accounting;
    CREATE TABLE IF NOT EXISTS node_native_identity (
        node_id {ALIAS} NOT NULL DEFAULT '', node_uuid {UUID_TYPE} NOT NULL DEFAULT '',
        identity_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        uid INT UNSIGNED NOT NULL, name VARCHAR(128) NOT NULL,
        first_us BIGINT UNSIGNED NOT NULL, subject {UUID_TYPE} NOT NULL,
        PRIMARY KEY(node_uuid,identity_id), KEY native_owner(subject,node_uuid),
        FOREIGN KEY(node_uuid,identity_id) REFERENCES node_identity(node_uuid,id)
    ) ENGINE=InnoDB;""")
    stamp_table("node_native_identity", True)
    mysql("GRANT SELECT ON accounting.node_native_identity TO 'adm_portal'@'%'")
    for row in mysql("SELECT User FROM mysql.user WHERE Host='%'").splitlines():
        if re.fullmatch(r"adm_collector_[a-z][a-z0-9]{0,15}", row):
            mysql(f"GRANT INSERT ON accounting.native_identity TO '{row}'@'%'")


def schema(mapping=None):
    if mapping is not None:
        checked_mapping(mapping)
    require_site(mysql, adopt=mapping is not None)
    if mapping is not None:
        # Legacy adoption verifies the site before it can apply pending migrations.
        migrate()
    mysql(f"""USE accounting;
    CREATE TABLE IF NOT EXISTS cluster_node (
        node_id {ALIAS} PRIMARY KEY, instance_uuid {UUID_TYPE} NOT NULL UNIQUE,
        label VARCHAR(80) NOT NULL, enabled BOOLEAN NOT NULL DEFAULT FALSE,
        generation BIGINT UNSIGNED NOT NULL DEFAULT 0, retired BOOLEAN NOT NULL DEFAULT FALSE,
        UNIQUE KEY node_binding(node_id,instance_uuid)
    );
    CREATE TABLE IF NOT EXISTS identity_owner (
        node_id {ALIAS} NOT NULL,
        identity_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        subject CHAR(36) NOT NULL, PRIMARY KEY(node_id,identity_id)
    );""")
    cols = columns("cluster_node")
    if "instance_uuid" not in cols or cols["instance_uuid"][2] == "YES":
        if mapping is None:
            raise ValueError("use --adopt with an independently verified node mapping")
        if "instance_uuid" not in cols:
            mysql(f"ALTER TABLE accounting.cluster_node ADD instance_uuid {UUID_TYPE} NULL, ADD retired BOOLEAN NOT NULL DEFAULT FALSE")
        for node, uid in mapping.items():
            mysql(f"UPDATE accounting.cluster_node SET instance_uuid='{uid}' WHERE node_id='{node}' AND instance_uuid IS NULL")
        mysql(f"""ALTER TABLE accounting.cluster_node MODIFY instance_uuid {UUID_TYPE} NOT NULL,
              ADD UNIQUE KEY(instance_uuid), ADD UNIQUE KEY node_binding(node_id,instance_uuid);""")
    if mapping is not None:
        for node, uid in mapping.items():
            assert_binding(node, uid)
    if "cube_session" not in columns("portal_session"):
        mysql("ALTER TABLE accounting.portal_session ADD COLUMN cube_session CHAR(36) NULL")
    mysql("""USE accounting;
    DELIMITER //
    CREATE TRIGGER IF NOT EXISTS immutable_node BEFORE UPDATE ON cluster_node FOR EACH ROW
    BEGIN
      IF NEW.node_id<>OLD.node_id OR NEW.instance_uuid<>OLD.instance_uuid
         OR (OLD.retired AND NOT NEW.retired) OR (NEW.retired AND NEW.enabled) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Immutable node identity';
      END IF;
    END//
    DELIMITER ;
    """)
    for table in FACTS:
        raw = "node_" + table
        if not mysql(f"SHOW TABLES FROM accounting LIKE '{raw}'"):
            mysql(f"RENAME TABLE accounting.{table} TO accounting.{raw}")
        stamp_table(raw, True)
    native_schema()
    for raw in ("identity_owner", "portal_grant"):
        stamp_table(raw, False)
    mysql(f"""USE accounting;
    CREATE OR REPLACE SQL SECURITY DEFINER VIEW writer_identity AS
      SELECT instance_uuid AS node_uuid FROM cluster_node WHERE node_id={NODE} AND enabled AND NOT retired;
    GRANT SELECT, INSERT, UPDATE ON accounting.cluster_node TO 'adm_portal'@'%';
    GRANT SELECT,INSERT,DELETE ON accounting.identity_owner TO 'adm_portal'@'%';
    GRANT SELECT ON accounting.node_identity TO 'adm_portal'@'%';
    GRANT SELECT ON accounting.cluster_node TO 'adm_report'@'%';""")
    for row in mysql("SELECT User FROM mysql.user WHERE Host='%'").splitlines():
        if re.fullmatch(r"adm_(report|monitor|collector)_[a-z][a-z0-9]{0,15}", row):
            priv = "SELECT,INSERT" if row.startswith("adm_collector_") else "SELECT"
            mysql(f"GRANT {priv} ON accounting.zero_coverage TO '{row}'@'%'")
        if re.fullmatch(r"adm_(portal|report|monitor)(_[a-z][a-z0-9]{0,15})?", row):
            mysql(f"GRANT SELECT ON accounting.cube_instance TO '{row}'@'%'")
        elif re.fullmatch(r"adm_collector_[a-z][a-z0-9]{0,15}", row):
            mysql(f"GRANT SELECT ON accounting.writer_identity TO '{row}'@'%'")


def assert_binding(node, uid):
    if not re.fullmatch("[a-z][a-z0-9]{0,15}", node):
        raise ValueError("invalid node id")
    if mysql(f"SELECT instance_uuid FROM accounting.cluster_node WHERE node_id='{node}' AND NOT retired").strip() != canonical(uid):
        raise ValueError("unknown, retired or mismatched node UUID")


def provision(node, secret_file, uid):
    assert_binding(node, uid)
    for role in ("collector", "report", "monitor"):
        secret = (
            Path(secret_file if role == "collector" else "../unified/secrets/" + role)
            .read_text()
            .strip()
        )
        if not re.fullmatch("[0-9a-f]{64}", secret):
            raise ValueError("invalid secret")
        account = f"'adm_{role}_{node}'@'%'"
        grants = [f"CREATE USER IF NOT EXISTS {account} IDENTIFIED BY '{secret}';"]
        for table in FACTS:
            if role != "collector" and table == "applied_batch":
                continue
            priv = "SELECT,INSERT,UPDATE" if role == "collector" else "SELECT"
            grants.append(f"GRANT {priv} ON accounting.{table} TO {account};")
        if role == "collector":
            grants.append(f"GRANT INSERT ON accounting.native_identity TO {account};")
        view = "writer_identity" if role == "collector" else "cube_instance"
        grants.append(f"GRANT SELECT ON accounting.{view} TO {account};")
        if role == "report":
            for table in ("portal_grant", "identity_owner"):
                grants.append(f"GRANT SELECT ON accounting.{table} TO {account};")
        mysql("\n".join(grants))



if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--adopt", type=Path, help="explicitly verified old alias-to-UUID mapping JSON")
    args = parser.parse_args()
    schema(json.loads(args.adopt.read_text()) if args.adopt else None)
