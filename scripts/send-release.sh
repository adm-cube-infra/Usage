#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
server=${1:?SSH server}
mode=${2:-all}
[[ $mode == data || $mode == web || $mode == all ]]
[[ $server == server1.internal.example.org || $server == server2.internal.example.org ]]
files=(adm_accounting db deploy scripts tests compose.yaml Dockerfile requirements-collector.txt requirements-web.txt requirements-constraints.txt .dockerignore)
bundle=$(mktemp /tmp/adm-accounting.XXXXXXXX)
wheel_stage=$(mktemp -d /tmp/adm-wheels.XXXXXXXX)
trap 'rm -f "$bundle"; rm -rf "$wheel_stage"' EXIT
tar --exclude=__pycache__ --exclude='*.pyc' --sort=name --mtime='UTC 2026-12-13' -cf "$bundle" "${files[@]}"
if [[ -n ${ADM_WHEELHOUSE:-} ]]; then
    (cd "$ADM_WHEELHOUSE" && sha256sum -c - < "$OLDPWD/deploy/wheels.sha256") >/dev/null
    mkdir -p "$wheel_stage/deploy/wheels"
    cp -- "$ADM_WHEELHOUSE"/*.whl "$wheel_stage/deploy/wheels/"
    tar --sort=name --mtime='UTC 2026-12-13' -rf "$bundle" -C "$wheel_stage" deploy/wheels
fi
digest=$(sha256sum "$bundle" | cut -c1-16)
printf 'Release %s to %s\n' "$digest" "$server"
ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8 \
    -i ./id_ed25519 "root@$server" \
    "set -e; umask 022; target=/opt/adm-accounting/releases/$digest; install -d -m 0755 \$target; tar -xf - -C \$target; exec \$target/scripts/install.sh $mode" < "$bundle"
