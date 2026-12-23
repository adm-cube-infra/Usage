#!/bin/bash
# Run after the direct loopback application acceptance has passed.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
test "$(id -u)" = 0
exec 9>/run/lock/adm-accounting-nginx.lock
flock -n 9
case "$(hostnamectl --static)" in
    ADM-Server-1) domain=dash1.internal.example.org; node=1 ;;
    ADM-Server-2) domain=dash2.internal.example.org; node=2 ;;
    *) exit 2 ;;
esac
set -a
. /etc/adm-accounting/compose.env
set +a
cert=/etc/ssl/managed/internal.example.org/current/fullchain.pem
key=/etc/ssl/managed/internal.example.org/current/privkey.pem
site=/etc/nginx/sites-enabled/$domain.conf
proxy=/etc/adm-accounting/nginx-proxy.inc
backup=/var/lib/adm-accounting/backups/nginx-$(date -u +%Y%m%dT%H%M%S)-$$
install -d -m 0700 "$backup"
openssl x509 -in "$cert" -noout -checkhost "$domain" -checkend 86400
test "$(openssl x509 -in "$cert" -pubkey -noout | sha256sum)" = "$(openssl pkey -in "$key" -pubout | sha256sum)"
nginx -t
nginx -T 2>&1 | awk '/^# configuration file |^[[:space:]]*(listen|server_name|include.*sites-)/' > "$backup/nginx-layout.before"
ip -4 -o addr show | awk '{print $4}' | cut -d/ -f1 > "$backup/ipv4-local"
getent ahostsv4 "$domain" | awk '$2=="STREAM" {print $1}' > "$backup/ipv4-dns"
comm -12 <(sort -u "$backup/ipv4-local") <(sort -u "$backup/ipv4-dns") | grep .
if [[ ! -e $site ]] && rg -q "^[[:space:]]*server_name[[:space:]]+$domain([[:space:]]|;)" "$backup/nginx-layout.before"; then
    echo "Duplicate server_name for $domain" >&2
    exit 1
fi

web_url="http://127.0.0.1:${ADM_WEB_PORT:-14883}"
curl -fsS --max-time 8 -H "Host: $domain" "$web_url/" -o /dev/null
for path in /report/api/preview /monitor/api/live; do
    test "$(curl -sS --max-time 8 -H "Host: $domain" -o /dev/null -w '%{http_code}' "$web_url$path")" = 401
done

was_active=$(systemctl is-active nginx || true)
was_enabled=$(systemctl is-enabled nginx || true)
printf 'active=%s\nenabled=%s\n' "$was_active" "$was_enabled" > "$backup/nginx-state.before"
if [[ $node == 1 ]]; then
    for host in overleaf.internal.example.org overleaf-et.example.org overleaf-zt.example.org; do
        printf '%s ' "$host"
        curl -sS --resolve "$host:443:127.0.0.1" --max-time 12 -o /dev/null -w '%{http_code}\n' "https://$host/"
    done > "$backup/other-sites.before"
fi
for path in "$site" "$proxy" /usr/local/sbin/sync-certs /usr/local/sbin/update-nginx; do
    if test -e "$path"; then cp -a -- "$path" "$backup/"; fi
done

restore() {
    local status=$?
    if (( status == 0 )); then return; fi
    trap - EXIT
    echo "Nginx verification failed. Restoring project configuration from $backup." >&2
    while IFS= read -r path; do
        name=${path##*/}
        if [[ -e $backup/$name ]]; then
            cp -a -- "$backup/$name" "$path"
        elif [[ -e $path ]]; then
            mv -- "$path" "$backup/$name.failed"
        fi
    done < "$backup/mutated"
    if [[ $was_active == active ]]; then
        nginx -t && systemctl reload nginx
    elif systemctl is-active nginx >/dev/null; then
        nginx -t && systemctl reload nginx
    fi
    exit "$status"
}
printf '%s\n' "$site" "$proxy" > "$backup/mutated"
trap restore EXIT
install -m 0644 deploy/nginx/proxy.inc "$proxy"
sed "s/:14883;/:${ADM_WEB_PORT:-14883};/" "deploy/nginx/$domain.conf" > "$backup/site.new"
install -m 0644 "$backup/site.new" "$site"
nginx -t
if [[ $was_active == active ]]; then
    systemctl reload nginx
else
    systemctl start nginx
fi

healthy=0
for _ in {1..20}; do
    if curl -fsS --resolve "$domain:443:127.0.0.1" --max-time 5 -o /dev/null "https://$domain/" 2>"$backup/tls-readiness.err"; then
        healthy=1
        break
    fi
    sleep 0.25
done
if [[ $healthy != 1 ]]; then
    cat "$backup/tls-readiness.err" >&2
    exit 1
fi
test "$(curl -sS --resolve "$domain:80:127.0.0.1" --max-time 10 -o /dev/null -w '%{http_code}|%{redirect_url}' "http://$domain/report/")" = "308|https://$domain/report/"
if [[ $node == 1 ]]; then
    for host in overleaf.internal.example.org overleaf-et.example.org overleaf-zt.example.org; do
        printf '%s ' "$host"
        curl -sS --resolve "$host:443:127.0.0.1" --max-time 12 -o /dev/null -w '%{http_code}\n' "https://$host/"
    done > "$backup/other-sites.after"
    cmp "$backup/other-sites.before" "$backup/other-sites.after"
fi

hook=/usr/local/sbin/update-nginx
if [[ $node == 2 && ! -e $hook ]]; then
    printf '%s\n' "$hook" >> "$backup/mutated"
    install -m 0700 deploy/nginx/update-nginx-server2 "$hook"
fi
python3 - "$node" "$domain" "$hook" "$backup" <<'PY'
from pathlib import Path
import os
import re
import shutil
import subprocess
import sys

node, domain, hook, output = sys.argv[1:]
if node == "1":
    path = Path(hook)
    array = "NGINX_TARGETS"
    item = f"    '127.0.0.1:443|{domain}|internal.example.org'\n"
else:
    path = Path("/usr/local/sbin/sync-certs")
    array = "UPDATE_SCRIPTS"
    item = f'    "{hook}"\n'
old = path.read_text()
start = re.search(rf"(?m)^{array}=\(\n", old)
if not start:
    raise SystemExit(f"{array} array missing")
end = re.search(r"(?m)^\)[ \t]*$", old[start.end():])
if not end:
    raise SystemExit(f"{array} closing line missing")
end = start.end() + end.start()
if item.strip() not in {line.strip() for line in old[start.end():end].splitlines()}:
    checked = Path(output) / "hook.new"
    checked.write_text(old[:end] + item + old[end:])
    subprocess.run(["bash", "-n", checked], check=True)
    temporary = path.with_name(path.name + ".adm-next")
    shutil.copy2(path, temporary)
    temporary.write_bytes(checked.read_bytes())
    if path.read_text() != old:
        raise SystemExit(f"{path} changed during installation")
    os.replace(temporary, path)
    with (Path(output) / "mutated").open("a") as log:
        print(path, file=log)
PY
"$hook"
if [[ $node == 2 ]]; then systemctl enable nginx; fi
trap - EXIT
printf 'Enabled %s · snapshots %s\n' "$domain" "$backup"
