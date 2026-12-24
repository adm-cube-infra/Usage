"""Guard administrative operations before changing an existing Usage database."""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adm_accounting.instances import canonical, check_guard, site_guard


def expected_site():
    env = Path(".env").read_text()
    def config(key):
        m = re.search(rf"^{key}=['\"]?([^'\"\n]+)['\"]?$", env, re.M)
        if not m or os.getenv(key, m[1]) != m[1]:
            raise ValueError("missing or conflicting setting: " + key)
        return m[1]

    key = Path(config("ADM_ETC")) / "secrets" / "instance-key"
    return site_guard(config("CUBE_INSTANCE_UUID"), key.read_text().strip())


def require_site(mysql, *, adopt=False, initialize=False):
    uid, digest = expected_site()
    tables = set(mysql("SELECT table_name FROM information_schema.tables WHERE table_schema='accounting'").splitlines())
    if "cube_instance" not in tables:
        if not ((adopt and "cluster_node" in tables) or (initialize and not tables)):
            raise ValueError("unregistered Usage database; explicit legacy adoption required")
        mysql(f"""CREATE DATABASE IF NOT EXISTS accounting CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;
        CREATE TABLE accounting.cube_instance (
          id TINYINT PRIMARY KEY CHECK(id=1), instance_uuid CHAR(36) NOT NULL, proof CHAR(64) NOT NULL);
        INSERT INTO accounting.cube_instance VALUES(1,'{uid}','{digest}');""")
    row = mysql("SELECT instance_uuid,proof FROM accounting.cube_instance WHERE id=1").strip().split("\t")
    check_guard(row, (uid, digest))
