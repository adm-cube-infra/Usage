#!/bin/bash
# Restore to a new isolated MySQL container with no network or published ports.
set -euo pipefail
umask 077
backup=${1:?gzip SQL backup}
storage=${2:?absolute directory to create for the recovery rehearsal}
[[ $storage == /* && ! -e $storage && -f $backup ]]
gzip -t "$backup"
mkdir -m 0700 -- "$storage"
install -d -m 0700 "$storage/data"
openssl rand -hex 32 > "$storage/root"
container=adm-restore-$(date -u +%s)-$$
printf '%s\n' "$container" > "$storage/container"
image=mysql:9.7@sha256:b0007ee20ed1ad58819dda860ec0c5959bb649f2bcfaf5f772ba568a7b950afb
docker run --detach --network none --cpus 0.8 --memory 900m --name "$container" \
    -e MYSQL_ROOT_PASSWORD_FILE=/run/secrets/root -e MYSQL_ROOT_HOST=localhost \
    -v "$storage/root:/run/secrets/root:ro" -v "$storage/data:/var/lib/mysql" \
    "$image" --default-time-zone=+00:00 --innodb-buffer-pool-size=128M --skip-log-bin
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
    docker exec -i "$container" sh -c 'export MYSQL_PWD="$(cat /run/secrets/root)"; exec mysql -uroot --batch'
}
gzip -dc "$backup" | db
printf '%s\n' 'SELECT VERSION(); SELECT COUNT(*), MIN(bucket_us), MAX(bucket_us) FROM accounting.metric; SELECT COUNT(*) FROM accounting.login_session; SELECT COUNT(*) FROM accounting.schema_migration;' | db
printf 'Recovery check completed in %s. The rehearsal container will stop.\n' "$storage"
