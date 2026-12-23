#!/bin/bash
set -euo pipefail
umask 077
source_dir=${1:?installed release path}
scratch=${2:?new absolute directory}
[[ $scratch == /* && ! -e $scratch && -r $source_dir/compose.yaml ]]
cd "$source_dir"
mkdir "$scratch"
export COMPOSE_PROJECT_NAME=adm-integration-$(date +%s)
export ADM_ETC=$scratch/etc ADM_STATE=$scratch/state ADM_DB_DATA=$scratch/mysql
export ADM_DB_PORT=24336 ADM_HOST=adm-test.invalid ADM_SERVER=Isolated
export ADM_WEB_PORT=24880
export ADM_RELEASE=${source_dir##*/}
export ADM_DB_IMAGE=mysql:9.7@sha256:b0007ee20ed1ad58819dda860ec0c5959bb649f2bcfaf5f772ba568a7b950afb
install -d -m 0700 "$ADM_ETC/secrets" "$ADM_STATE" "$ADM_DB_DATA"
install -d -o root -g 10001 -m 0750 "$ADM_STATE/live"
for role in root collector portal report monitor csrf; do
    openssl rand -hex 32 > "$ADM_ETC/secrets/$role"
    if [[ $role =~ ^(portal|report|monitor|csrf)$ ]]; then
        chown 0:10001 "$ADM_ETC/secrets/$role"
        chmod 0440 "$ADM_ETC/secrets/$role"
    fi
done
collector=
cleanup() {
    if [[ -n $collector ]]; then kill -TERM "$collector" 2>/dev/null || true; wait "$collector" || true; fi
    docker compose down >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker compose up -d --wait --wait-timeout 120 db
python3 scripts/bootstrap_db.py
docker compose build web
docker compose run --rm -T --no-deps web python -m adm_accounting.manage init </dev/null
docker compose up -d --no-deps --wait --wait-timeout 60 web

export ADM_COLLECTOR_CONFIG=$scratch/collector.toml
cat > "$ADM_COLLECTOR_CONFIG" <<'TOML'
interval = 0.25
bucket_seconds = 5
include = [0]
spool_mib = 16
[providers.login]
enabled = false
[providers.nvidia]
enabled = false
[providers.metax]
enabled = false
TOML
export ADM_SECRET_FILE=$ADM_ETC/secrets/collector
.venv/bin/python -m adm_accounting.collector >"$scratch/collector.log" 2>&1 &
collector=$!
sleep 6
.venv/bin/python - <<'PY'
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from adm_accounting.core import GIB, SECOND, Metric
from adm_accounting.database import connect

zone = ZoneInfo("Asia/Shanghai")
day = datetime.now(zone).date() - timedelta(days=1)
first = int(datetime.combine(day, time.min, zone).timestamp()) * SECOND
step = 5 * SECOND
identity = "1a" * 16
with connect("collector") as db, db.cursor() as cur:
    cur.execute("INSERT INTO identity VALUES (%s,%s,%s,%s,%s,%s)",
                (identity, 45001, "isolated-export", first, first + 12_000 * step, "active"))
    cur.executemany("""INSERT INTO metric
        (bucket_us,span_us,identity_id,metric_type,part,integral,valid_us,low_value,high_value,observations,flags)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,0)""",
        [(first + offset * step, step, identity, int(Metric.RAM), bytes(16), GIB * step, step, GIB, GIB)
         for offset in range(12_000)])
    db.commit()
PY
python3 tests/https_acceptance.py "$ADM_HOST" --web "$ADM_WEB_PORT"
python3 tests/isolated_acceptance.py
.venv/bin/python - <<'PY'
import json
import os
import sqlite3
import time
from pathlib import Path
from adm_accounting.database import connect
from adm_accounting.store import apply

state = Path(os.environ["ADM_STATE"])
for _ in range(45):
    data = json.loads((state / "live/snapshot.json").read_text())
    if data["writer"]["db"] == "ok" and data["spool"]["pending"] == 0:
        break
    time.sleep(1)
else:
    raise SystemExit("isolated outbox did not recover")
assert "MySQL writer unavailable" in (state.parent / "collector.log").read_text()
with connect("collector") as db, db.cursor() as cur:
    cur.execute("SELECT id,created_us FROM applied_batch ORDER BY created_us LIMIT 1")
    key, created = cur.fetchone()
    cur.execute("SELECT COUNT(*) FROM metric")
    (before,) = cur.fetchone()
    # Deliberately use an existing committed outbox identifier. Its body must never be applied again.
    apply(db, key, created, {"facts": [["duplicate would fail if applied"]]})
    cur.execute("SELECT COUNT(*) FROM metric WHERE part=%s", (key,))
    print("Replay ignored, preexisting part fact count:", cur.fetchone()[0])
    cur.execute("SELECT COUNT(*) FROM metric")
    (after,) = cur.fetchone()
    assert before > 0 and after >= before
    print("Interrupted database queue drained; history rows", before, "through", after)
PY
