#!/bin/bash
set -euo pipefail
umask 077
out=${1:?absolute new .sql.gz path}
[[ $out == /*.sql.gz && ! -e $out ]]
temp=$(mktemp "${out}.XXXXXXXX")
trap 'rm -f -- "$temp"' EXIT
/opt/adm-accounting/current/scripts/compose exec -T db sh -c '
    export MYSQL_PWD="$(cat /run/secrets/root)"
    exec mysqldump --protocol=socket -uroot --single-transaction --quick --hex-blob         --no-tablespaces --set-gtid-purged=OFF --databases accounting
' | gzip -2 >"$temp"
gzip -t "$temp"
mv -n -- "$temp" "$out"
sha256sum "$out"
