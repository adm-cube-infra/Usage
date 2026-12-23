"""Shared facts with composite keys. MySQL authenticates the node, never the payload."""

import re
from pathlib import Path
from bootstrap_db import mysql

FACTS = (
    "identity",
    "identity_name",
    "gpu_device",
    "gpu_capability",
    "login_session",
    "collection_config",
    "applied_batch",
    "metric",
    "provider_health",
)
NODE = "SUBSTRING_INDEX(SUBSTRING_INDEX(USER(),'@',1),'_',-1)"


def schema():
    mysql("""USE accounting;
    CREATE TABLE IF NOT EXISTS cluster_node (
        node_id VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
        label VARCHAR(80) NOT NULL, enabled BOOLEAN NOT NULL DEFAULT FALSE,
        generation BIGINT UNSIGNED NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS identity_owner (
        node_id VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        identity_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
        subject CHAR(36) NOT NULL, PRIMARY KEY(node_id,identity_id)
    );""")

    def cols(table):
        return [
            row.split("\t")[0]
            for row in mysql("SHOW COLUMNS FROM accounting." + table).splitlines()
        ]

    if "cube_session" not in cols("portal_session"):
        mysql("ALTER TABLE accounting.portal_session ADD COLUMN cube_session CHAR(36) NULL")
    if "node_id" not in cols("portal_grant"):
        mysql("""USE accounting; ALTER TABLE portal_grant DROP PRIMARY KEY,
          ADD node_id VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL FIRST,
          ADD PRIMARY KEY(account,node_id,identity_id);""")
    for table in FACTS:
        raw = "node_" + table
        if not mysql(f"SHOW TABLES FROM accounting LIKE '{raw}'"):
            mysql(f"RENAME TABLE accounting.{table} TO accounting.{raw}")
        if "node_id" not in cols(raw):
            keys = [
                row.split("\t")[0]
                for row in mysql("SHOW COLUMNS FROM accounting." + raw).splitlines()
                if row.split("\t")[3] == "PRI"
            ]
            mysql(f"""USE accounting;ALTER TABLE {raw} DROP PRIMARY KEY,
            ADD node_id VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' FIRST,
            ADD PRIMARY KEY(node_id,{",".join(keys)});""")
        fields = ",".join(cols(raw)[1:])
        mysql(f"""USE accounting;
        CREATE OR REPLACE ALGORITHM=MERGE SQL SECURITY DEFINER VIEW {table} AS
          SELECT {fields} FROM {raw} WHERE node_id={NODE} WITH CASCADED CHECK OPTION;
        DELIMITER //
        CREATE TRIGGER IF NOT EXISTS bind_{table} BEFORE INSERT ON {raw} FOR EACH ROW
        BEGIN
          IF SUBSTRING_INDEX(USER(),'@',1) <> 'root' THEN
            SET NEW.node_id={NODE};
            IF NOT EXISTS (SELECT 1 FROM cluster_node WHERE node_id=NEW.node_id AND enabled) THEN
              SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Node unavailable';
            END IF;
          END IF;
        END//
        DELIMITER ;
        """)
    mysql("""GRANT SELECT, INSERT, UPDATE ON accounting.cluster_node TO 'adm_portal'@'%';
    GRANT SELECT,INSERT,DELETE ON accounting.identity_owner TO 'adm_portal'@'%';
    GRANT SELECT ON accounting.node_identity TO 'adm_portal'@'%';
    GRANT SELECT ON accounting.cluster_node TO 'adm_report'@'%';""")


def provision(node, secret_file):
    if not re.fullmatch("[a-z][a-z0-9]{0,15}", node):
        raise ValueError("node id")
    if (
        mysql(
            f"SELECT count(*) FROM accounting.cluster_node WHERE node_id='{node}'"
        ).strip()
        != "1"
    ):
        raise ValueError("Register node first")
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
        if role == "report":
            for table in ("portal_grant", "identity_owner"):
                grants.append(f"GRANT SELECT ON accounting.{table} TO {account};")
        mysql("\n".join(grants))


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 3:
        provision(*sys.argv[1:])
    else:
        schema()
