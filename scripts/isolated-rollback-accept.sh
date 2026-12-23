#!/bin/bash
set -euo pipefail
umask 077
dir=${1:?retained isolated integration test directory}
older=${2:?previous web image tag}
[[ $dir == /Data/adm-accounting/integration-* && $older =~ ^[a-f0-9]+$ ]]
test -s "$dir/etc/secrets/root"
root=/opt/adm-accounting
newer=${3:-$(cat /etc/adm-accounting/web-release)}
[[ $newer =~ ^[a-f0-9]+$ ]]
cd "$root/releases/$newer"
[[ $newer != "$older" ]]
docker image inspect "adm-accounting-web:$older" "adm-accounting-web:$newer" >/dev/null
date_part=${dir##*integration-}
export COMPOSE_PROJECT_NAME=adm-integration-$(date -u -d "${date_part:0:4}-${date_part:4:2}-${date_part:6:2} ${date_part:9:2}:${date_part:11:2}:${date_part:13:2} UTC" +%s)
export ADM_ETC=$dir/etc ADM_STATE=$dir/state ADM_DB_DATA=$dir/mysql
export ADM_DB_PORT=24336 ADM_HOST=adm-test.invalid ADM_SERVER=Isolated
export ADM_PORTAL_PORT=24880 ADM_REPORT_PORT=24881 ADM_MONITOR_PORT=24882 ADM_WEB_PORT=24883
export ADM_RELEASE=$newer
export ADM_DB_IMAGE=mysql:9.7@sha256:b0007ee20ed1ad58819dda860ec0c5959bb649f2bcfaf5f772ba568a7b950afb
docker compose up -d --wait --wait-timeout 90 db
old_dir=$root/releases/$older
old_compose() {
    ADM_RELEASE=$older docker compose --project-directory "$old_dir" -f "$old_dir/compose.yaml" "$@"
}
old_services=$(old_compose config --services)
if grep -qx web <<< "$old_services"; then
    old_web=(web)
else
    old_web=(portal report monitor)
fi
cleanup() {
    old_compose stop "${old_web[@]}" >/dev/null 2>&1 || true
    docker compose stop >/dev/null 2>&1 || true
}
trap cleanup EXIT
db_signature() {
    docker compose exec -T db sh -c '
        export MYSQL_PWD="$(cat /run/secrets/root)"
        exec mysql -uroot --batch --skip-column-names -e "
            SELECT COUNT(*), MIN(bucket_us), MAX(bucket_us) FROM accounting.metric;
            SELECT COUNT(*) FROM accounting.schema_migration;
            SELECT SHA2(CONCAT(password_hash,generation),256) FROM accounting.portal_account;
        "' </dev/null
}
before=$(db_signature)
old_compose up -d --no-deps --wait --wait-timeout 90 "${old_web[@]}"
check() {
    local port=$1 url=$2 expected=$3 result
    for _ in {1..20}; do
        if result=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 -H "Host: $ADM_HOST" "http://127.0.0.1:$port/$url") && [[ $result == "$expected" ]]; then
            return 0
        fi
        sleep 0.4
    done
    return 1
}
if [[ ${old_web[0]} == web ]]; then
    check "$ADM_WEB_PORT" "" 200
    check "$ADM_WEB_PORT" "report/api/preview" 401
    check "$ADM_WEB_PORT" "monitor/api/live" 401
else
    check "$ADM_PORTAL_PORT" "" 200
    check "$ADM_REPORT_PORT" "report/api/preview" 401
    check "$ADM_MONITOR_PORT" "monitor/api/live" 401
fi
test "$(db_signature)" = "$before"
old_compose stop "${old_web[@]}"
docker compose up -d --no-deps --wait --wait-timeout 90 web
docker compose run --rm -T --no-deps web python -m adm_accounting.manage init </dev/null
check "$ADM_WEB_PORT" "report/api/preview" 401
test "$(db_signature)" = "$before"
printf 'Isolated Web rollback %s -> %s -> %s, database facts, migrations and account signature stable.\n' "$newer" "$older" "$newer"
