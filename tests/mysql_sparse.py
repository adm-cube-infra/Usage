"""Read-only smoke test on the migrated cluster, using a scoped report account."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from adm_accounting.sparse import OBSERVATIONS


def check(cursor):
    cursor.execute("SELECT (SELECT COUNT(*) FROM metric) + COALESCE(SUM(JSON_LENGTH(identity_ids)),0) FROM zero_coverage")
    expected = cursor.fetchone()[0]
    cursor.execute(f"SELECT COUNT(*) FROM {OBSERVATIONS} m")
    if cursor.fetchone()[0] != expected:
        raise RuntimeError("Incorrect report observation count")


if __name__ == "__main__":
    from adm_accounting.database import connect
    with connect("report", node=sys.argv[1]) as db, db.cursor() as cur:
        cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        check(cur)
