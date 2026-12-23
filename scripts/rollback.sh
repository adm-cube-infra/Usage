#!/bin/bash
set -euo pipefail
umask 077
target=${1:?previous release directory name}
mode=${2:-all}
[[ $mode == web || $mode == all ]]
[[ $target =~ ^[a-zA-Z0-9_.-]+$ ]]
root=/opt/adm-accounting
release=$root/releases/$target
script_dir=$(cd "$(dirname "$0")" && pwd -P)
if [[ $mode == all ]]; then test -x "$release/.venv/bin/python"; fi
exec 9>/run/lock/adm-accounting.lock
flock -n 9
previous_web=$(cat /etc/adm-accounting/web-release)
bash "$script_dir/activate-web.sh" "$target"
if [[ $mode == web ]]; then exit 0; fi
running=$(readlink -f "$root/current")
if [[ $running == "$release" ]]; then exit 0; fi
ln -sfn "$release" "$root/.rollback-next"
mv -Tf "$root/.rollback-next" "$root/current"
if ! systemctl restart accounting-collector || ! systemctl is-active accounting-collector; then
    ln -sfn "$running" "$root/.rollback-next"
    mv -Tf "$root/.rollback-next" "$root/current"
    systemctl restart accounting-collector
    bash "$script_dir/activate-web.sh" "$previous_web"
    exit 1
fi
printf '%s\n' "$running" > "$root/previous"
