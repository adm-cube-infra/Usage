#!/bin/bash
set -euo pipefail
umask 077

mode=${1:-all}
[[ $mode == data || $mode == all || $mode == web ]] || { echo 'Usage: install.sh data|web|all' >&2; exit 2; }
test "$(id -u)" = 0
release_dir=$(cd "$(dirname "$0")/.." && pwd -P)
cd "$release_dir"
host=$(hostnamectl --static)
case "$host" in
    ADM-Server-1) domain=dash1.internal.example.org; mount=/Data2 ;;
    ADM-Server-2) domain=dash2.internal.example.org; mount=/Data ;;
    *) echo 'Unknown host. Configure the deployment explicitly.' >&2; exit 2 ;;
esac
root=/opt/adm-accounting
etc=/etc/adm-accounting
state=/var/lib/adm-accounting
release=${release_dir##*/}
[[ $release_dir == "$root/releases/$release" && $release =~ ^[a-zA-Z0-9_.-]+$ ]]
exec 9>/run/lock/adm-accounting.lock
flock -w 150 9
mkdir -p "$state" "$etc/secrets" "$root"
install -d -o root -g 10001 -m 0750 "$state/live"
mountpoint -q "$mount"
install -d -m 0700 "$mount/adm-accounting" "$mount/adm-accounting/mysql"

if [[ ! -e $etc/compose.env ]]; then
    cat >"$etc/compose.env" <<CONFIG
ADM_SERVER=$host
ADM_HOST=$domain
ADM_DB_IMAGE=mysql:9.7@sha256:b0007ee20ed1ad58819dda860ec0c5959bb649f2bcfaf5f772ba568a7b950afb
ADM_DB_DATA=$mount/adm-accounting/mysql
ADM_DB_PORT=14336
ADM_WEB_PORT=14883
ADM_TZ=Asia/Shanghai
ADM_SESSION_HOURS=12
ADM_IDLE_MINUTES=30
CONFIG
fi
[[ -e $etc/collector.toml ]] || install -m 0600 deploy/collector.toml "$etc/collector.toml"
set -a
. "$etc/compose.env"
set +a
export ADM_RELEASE=$release ADM_ETC=$etc ADM_STATE=$state
if [[ ! -e $etc/collector.env ]]; then
    printf 'ADM_DB_PORT=%s\nADM_METAX_HELPER=%s/current/build/metax-probe\n' "$ADM_DB_PORT" "$root" > "$etc/collector.env"
fi
for role in root collector portal report monitor csrf; do
    file=$etc/secrets/$role
    if [[ ! -e $file ]]; then
        openssl rand -hex 32 > "$file.tmp"
        if [[ $role =~ ^(portal|report|monitor|csrf)$ ]]; then
            chown 0:10001 "$file.tmp"
            chmod 0440 "$file.tmp"
        fi
        mv "$file.tmp" "$file"
    fi
done
printf '%s\n' "$release" > "$release_dir/RELEASE"
if [[ $mode != web ]]; then
    wheel_args=()
    if compgen -G 'deploy/wheels/*.whl' >/dev/null; then
        python3 deploy/wheelhouse.py verify deploy/wheels
        wheel_args=(--network none -v "$release_dir/deploy/wheels:/wheels:ro" -e PIP_NO_INDEX=1 -e PIP_FIND_LINKS=/wheels)
    fi
    if ! [[ -x .venv/bin/python ]]; then python3 -m venv --without-pip .venv; fi
    if ! .venv/bin/python -c 'import pymysql, pynvml, dbus_next' 2>/dev/null; then
        site=$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
        shopt -s nullglob
        for prior in "$root"/releases/*; do
            [[ $prior != "$release_dir" && -x $prior/.venv/bin/python ]] || continue
            cmp -s requirements-collector.txt "$prior/requirements-collector.txt" || continue
            cmp -s requirements-constraints.txt "$prior/requirements-constraints.txt" || continue
            [[ ${#wheel_args[@]} == 0 ]] || continue
            if "$prior/.venv/bin/python" -c 'import pymysql, pynvml, dbus_next' 2>/dev/null; then
                prior_site=$("$prior/.venv/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
                cp -a "$prior_site/." "$site/"
                break
            fi
        done
        if ! .venv/bin/python -c 'import pymysql, pynvml, dbus_next' 2>/dev/null; then
            docker run --rm --cpus=1 --memory=512m "${wheel_args[@]}" \
                -v "$site:/target" -v "$release_dir/requirements-collector.txt:/requirements:ro" \
                -v "$release_dir/requirements-constraints.txt:/constraints:ro" \
                python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 \
                pip install --disable-pip-version-check --no-cache-dir --target=/target -c /constraints -r /requirements
        fi
    fi
    .venv/bin/python -c 'import pymysql, pynvml, dbus_next'
    if [[ $host == ADM-Server-2 ]]; then
        mkdir -p build
        if ! scripts/build-metax.sh build/metax-probe; then
            echo 'MXSML helper could not be built. Collector deploy paused.' >&2
            exit 1
        fi
        printf 'sample\n' | timeout 8 build/metax-probe | awk -F '\t' '$1=="D" {print "MetaX device", $2, $4, "VRAM bytes", $6, "process rc", $9}'
    fi
    docker compose up -d --wait --wait-timeout 150 db
    python3 scripts/bootstrap_db.py
    .venv/bin/python - <<'PY'
from adm_accounting.database import connect
with connect("collector") as db, db.cursor() as c:
    c.execute("SELECT VERSION(), @@session.time_zone")
    print("Collector database connection:", c.fetchone())
PY
    if [[ -L $root/current ]]; then readlink "$root/current" > "$root/previous"; fi
    ln -sfn "$release_dir" "$root/.current-new"
    mv -Tf "$root/.current-new" "$root/current"
    systemd-analyze verify deploy/systemd/accounting-collector.service
    install -m 0644 deploy/systemd/accounting-collector.service /etc/systemd/system/accounting-collector.service
    systemctl daemon-reload
    systemctl enable accounting-collector.service
    systemctl restart accounting-collector.service
    systemctl is-active accounting-collector.service
fi
if [[ $mode != data ]]; then
    bash scripts/activate-web.sh "$release"
fi
