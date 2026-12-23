#!/bin/bash
# Synthetic data in an isolated, resource-limited container.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
base=${1:?new absolute benchmark directory}
days=${2:-365}
[[ $base == /* && ! -e $base && $days =~ ^[0-9]+$ && $days -ge 1 && $days -le 730 ]]
mkdir -m 0700 -- "$base"
mkdir -m 0700 -- "$base/data"
openssl rand -hex 32 > "$base/root"
name=adm-bench-$(date -u +%s)-$$
printf '%s\n' "$name" > "$base/container"
image=mysql:9.7@sha256:b0007ee20ed1ad58819dda860ec0c5959bb649f2bcfaf5f772ba568a7b950afb
docker run --detach --network none --cpus 1.15 --memory 1240m --name "$name" \
    -e MYSQL_ROOT_PASSWORD_FILE=/run/secrets/root -e MYSQL_ROOT_HOST=localhost \
    -v "$base/root:/run/secrets/root:ro" -v "$base/data:/var/lib/mysql" \
    "$image" --default-time-zone=+00:00 --innodb-buffer-pool-size=256M \
    --innodb-redo-log-capacity=268435456 --skip-log-bin
trap 'docker stop "$name" >/dev/null 2>&1 || true' EXIT
ready=0
for _ in {1..90}; do
    if docker exec "$name" mysqladmin ping --protocol=tcp -h 127.0.0.1 --silent >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 2
done
[[ $ready == 1 ]]
db() {
    docker exec -i "$name" sh -c 'export MYSQL_PWD="$(cat /run/secrets/root)"; exec mysql -uroot --batch accounting'
}
docker exec "$name" sh -c 'export MYSQL_PWD="$(cat /run/secrets/root)"; mysql -uroot -e "CREATE DATABASE accounting"'
db < db/migrations/001_core.sql
db <<'SQL'
CREATE TABLE digit (n INT PRIMARY KEY);
INSERT INTO digit VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9);
CREATE TABLE fixture_minute (n INT PRIMARY KEY);
INSERT INTO fixture_minute
SELECT a.n+10*b.n+100*c.n+1000*d.n FROM digit a CROSS JOIN digit b CROSS JOIN digit c CROSS JOIN digit d
WHERE a.n+10*b.n+100*c.n+1000*d.n<1440;
CREATE TABLE fixture_user (id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY);
INSERT INTO fixture_user SELECT LPAD(a.n+10*b.n+1,32,'0') FROM digit a CROSS JOIN digit b WHERE b.n<3;
CREATE TABLE fixture_metric (kind INT PRIMARY KEY);
INSERT INTO fixture_metric VALUES (1),(12);
SQL
printf 'Fixture start UTC %s\n' "$(date -u +%FT%TZ)"
for ((day=0; day<days; day++)); do
    db <<SQL
SET SESSION sql_log_bin=0;
INSERT INTO metric (bucket_us,span_us,identity_id,device_id,metric_type,part,integral,valid_us,low_value,high_value,observations,flags)
SELECT 1767225600000000+(($day*1440)+m.n)*60000000,60000000,u.id,'',k.kind,
       0x01000000000000000000000000000000,
       IF(k.kind=1,3000000,1073741824*60000000),60000000,
       IF(k.kind=1,50000,1073741824),IF(k.kind=1,50000,1073741824),60,1
FROM fixture_minute m CROSS JOIN fixture_user u CROSS JOIN fixture_metric k
ORDER BY m.n,u.id,k.kind;
SQL
    if (( (day + 1) % 30 == 0 || day + 1 == days )); then
        printf 'Days inserted %s of %s at %s\n' "$((day+1))" "$days" "$(date -u +%FT%TZ)"
    fi
done
echo "Exact row count and table statistics"
db <<'SQL'
ANALYZE TABLE metric;
SELECT COUNT(*) FROM metric;
SELECT TABLE_ROWS,DATA_LENGTH,INDEX_LENGTH FROM information_schema.tables
WHERE TABLE_SCHEMA='accounting' AND TABLE_NAME='metric';
SQL
query='SELECT identity_id,metric_type,SUM(integral),SUM(valid_us),MIN(low_value),MAX(high_value),BIT_OR(flags) FROM metric WHERE bucket_us>=1767225600000000 AND bucket_us<1798761600000000 AND device_id="" AND identity_id<>"" AND metric_type IN (1,12) GROUP BY identity_id,metric_type ORDER BY identity_id,metric_type'
echo 'First query after a restart (without dropping host caches)'
docker restart --time 30 "$name" >/dev/null
for _ in {1..90}; do
    if docker exec "$name" mysqladmin ping --protocol=tcp -h 127.0.0.1 --silent >/dev/null 2>&1; then break; fi
    sleep 2
done
time (printf '%s;\n' "$query" | db > "$base/annual.first.tsv")
echo 'Warm query and plan'
time (printf '%s;\n' "$query" | db > "$base/annual.warm.tsv")
cmp "$base/annual.first.tsv" "$base/annual.warm.tsv"
printf 'EXPLAIN ANALYZE %s;\n' "$query" | db | tee "$base/explain.tsv"
du -sh "$base/data"
wc -c "$base/annual.warm.tsv"
docker stats --no-stream --format '{{.MemUsage}} {{.CPUPerc}} {{.BlockIO}}' "$name"
