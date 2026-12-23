#!/bin/bash
# Run under the deployment lock held by install.sh or rollback.sh.
set -euo pipefail
umask 077

release=${1:?Web release name}
[[ $release =~ ^[a-zA-Z0-9_.-]+$ ]]
root=/opt/adm-accounting
etc=/etc/adm-accounting
state=/var/lib/adm-accounting
case "$(hostnamectl --static)" in
    ADM-Server-1) domain=dash1.internal.example.org ;;
    ADM-Server-2) domain=dash2.internal.example.org ;;
    *) exit 2 ;;
esac
set -a
. "$etc/compose.env"
set +a
test "$ADM_HOST" = "$domain"
export ADM_ETC=$etc ADM_STATE=$state

compose() {
    local version=$1
    shift
    local directory="$root/releases/$version"
    ADM_RELEASE=$version docker compose --project-directory "$directory" \
        --env-file "$etc/compose.env" -f "$directory/compose.yaml" "$@"
}

layout() {
    local services
    services=$(compose "$1" config --services)
    if grep -qx web <<< "$services"; then
        printf '%s\n' web
    else
        for service in portal report monitor; do grep -qx "$service" <<< "$services" || return 1; done
        printf '%s\n' portal report monitor
    fi
}

service_names=$(layout "$release")
mapfile -t services <<< "$service_names"
previous=
previous_names=
if [[ -r $etc/web-release ]]; then
    previous=$(cat "$etc/web-release")
    [[ $previous =~ ^[a-zA-Z0-9_.-]+$ ]]
    previous_names=$(layout "$previous")
fi

check_http() {
    local url=$1 expected=$2
    shift 2
    test "$(curl -sS --noproxy '*' --max-time 8 -H "Host: $domain" -o /dev/null -w '%{http_code}' "$@" "$url")" = "$expected"
}

site=/etc/nginx/sites-enabled/$domain.conf
work=$(mktemp -d "$etc/.activate-web.XXXXXXXX")
backup=
started=0
switched=0
updated_link=0
restore() {
    local status=$?
    trap - EXIT
    if (( status != 0 )); then
        set +e
        if (( started )) && [[ -n $previous && $previous_names == "$service_names" && $previous != "$release" ]]; then
            compose "$previous" up -d --no-deps --wait --wait-timeout 60 "${services[@]}"
        fi
        if (( switched )); then
            cp -a -- "$backup/$domain.conf" "$work/site.restore"
            mv -fT -- "$work/site.restore" "$site"
            nginx -t && systemctl reload nginx
        fi
        if (( updated_link )); then
            if [[ -n $previous ]]; then
                ln -sfn "$root/releases/$previous" "$root/web-current"
            else
                rm -f -- "$root/web-current"
            fi
        fi
        if (( started )) && [[ -n $previous && $previous_names != "$service_names" ]]; then
            compose "$release" stop "${services[@]}"
        fi
    fi
    rm -rf -- "$work"
    exit "$status"
}
trap restore EXIT

compose "$release" build "${services[0]}"
compose "$release" run --rm -T --no-deps "${services[0]}" python -m adm_accounting.manage init </dev/null
started=1
compose "$release" up -d --no-deps --wait --wait-timeout 60 "${services[@]}"

portal_port=${ADM_PORTAL_PORT:-14880}
report_port=${ADM_REPORT_PORT:-14881}
monitor_port=${ADM_MONITOR_PORT:-14882}
if [[ $service_names == web ]]; then
    portal_port=${ADM_WEB_PORT:-14883}
    report_port=$portal_port
    monitor_port=$portal_port
fi
check_http "http://127.0.0.1:$portal_port/" 200
check_http "http://127.0.0.1:$report_port/report/api/preview" 401
check_http "http://127.0.0.1:$monitor_port/monitor/api/live" 401

if [[ -e $site ]]; then
    site=$(readlink -f -- "$site")
    sed -e 's/:14880;/:@PORTAL@;/' -e 's/:14881;/:@REPORT@;/' \
        -e 's/:14882;/:@MONITOR@;/' -e 's/:14883;/:@PORTAL@;/' \
        -e "s/@PORTAL@/$portal_port/" -e "s/@REPORT@/$report_port/" -e "s/@MONITOR@/$monitor_port/" \
        "$root/releases/$release/deploy/nginx/$domain.conf" > "$work/site"
    if ! cmp -s "$site" "$work/site"; then
        backup="$state/backups/nginx-web-$(date -u +%Y%m%dT%H%M%S)-$$"
        install -d -m 0700 "$backup"
        cp -a -- "$site" "$backup/$domain.conf"
        chmod --reference="$site" "$work/site"
        chown --reference="$site" "$work/site"
        switched=1
        mv -fT -- "$work/site" "$site"
        nginx -t
        systemctl reload nginx
        printf 'Dashboard site backup %s\n' "$backup"
    fi
    https=(--resolve "$domain:443:127.0.0.1")
    check_http "https://$domain/" 200 "${https[@]}"
    check_http "https://$domain/report/api/preview" 401 "${https[@]}"
    check_http "https://$domain/monitor/api/live" 401 "${https[@]}"
fi

printf '%s\n' "$release" > "$work/web-release"
ln -s "$root/releases/$release" "$root/.web-current-$$"
mv -fT -- "$root/.web-current-$$" "$root/web-current"
updated_link=1
mv -fT -- "$work/web-release" "$etc/web-release"
if [[ -n $previous && $previous_names != "$service_names" ]]; then
    printf 'Previous Web topology remains available until post-cutover acceptance is complete (%s).\n' "$previous"
fi
