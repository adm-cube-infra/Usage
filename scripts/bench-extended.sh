#!/bin/bash
# Add a sparse second year to the existing isolated benchmark and test annual report SQL.
set -euo pipefail
umask 077
bench=${1:?isolated benchmark directory}
container=$(cat "$bench/container")
[[ $container == adm-bench-* ]]
docker start "$container" >/dev/null
trap 'docker stop "$container" >/dev/null 2>&1 || true' EXIT
ready=0
for _ in {1..90}; do
    if docker exec "$container" mysqladmin ping --protocol=tcp -h 127.0.0.1 --silent >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 2
done
[[ $ready == 1 ]]
db() {
    docker exec -i "$container" sh -c 'export MYSQL_PWD="$(cat /run/secrets/root)"; exec mysql -uroot --batch accounting'
}
for ((day=0; day<365; day+=7)); do
    db <<SQL
INSERT IGNORE INTO metric
SELECT bucket_us+31536000000000,span_us,identity_id,device_id,metric_type,part,integral,valid_us,
       low_value,high_value,observations,flags
FROM metric
WHERE bucket_us>=1767225600000000+($day*86400000000)
  AND bucket_us<1767225600000000+(($day+1)*86400000000)
  AND MOD(bucket_us,3600000000)=0;
SQL
done
ram_metric=$(printf 'SELECT MAX(kind) FROM fixture_metric;\n' | db | tail -n 1)
[[ $ram_metric == 2 || $ram_metric == 12 ]]
time db <<SQL
SELECT /*+ MAX_EXECUTION_TIME(120000) */
DATE_FORMAT(TIMESTAMPADD(SECOND,28800,FROM_UNIXTIME(bucket_us DIV 1000000)),'%Y-01-01 00:00:00') AS k,
CAST(0 AS UNSIGNED) AS w,device_id,identity_id,metric_type,SUM(integral),SUM(valid_us),MIN(low_value),MAX(high_value),BIT_OR(flags)
FROM metric
WHERE bucket_us>=1767196800000000 AND bucket_us<1830268800000000
  AND device_id='' AND identity_id<>'' AND metric_type IN (1,$ram_metric)
GROUP BY k,w,device_id,identity_id,metric_type ORDER BY k,w,device_id,identity_id,metric_type LIMIT 120012;
SQL
