#!/bin/bash
# Read-only inventory. Filter process and configuration outputs to omit credentials.
set -u
export LC_ALL=C
section() { printf '\n[%s]\n' "$*"; }
section host
hostnamectl --static
. /etc/os-release
printf '%s\n' "$PRETTY_NAME"
uname -r
systemctl --version | head -1
lscpu | awk '/^CPU\(s\):|^Model name:|^Socket\(s\):/'
free -h
uptime
df -h / /var/lib/docker /Data /Data1 /Data2 2>/dev/null
lsblk -o NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT
section cgroups-and-sessions
stat -f -c '%T' /sys/fs/cgroup
cat /sys/fs/cgroup/cgroup.controllers
awk '/^UID_(MIN|MAX)/' /etc/login.defs
printf 'local regular user count: '
awk -F: '$3>=1000 && $3<60000 {n++} END {print n+0}' /etc/passwd
find /sys/fs/cgroup/user.slice -maxdepth 1 -name 'user-*.slice' | wc -l
loginctl list-sessions --no-legend --no-pager | awk '{print $6,$7,$8}' | sort | uniq -c
test ! -r /etc/pam.d/sshd || awk '/pam_(systemd|wtmpdb|lastlog)/ {print}' /etc/pam.d/sshd /etc/pam.d/common-session
ls -l /var/lib/wtmpdb/wtmp.db /var/log/wtmp /var/log/wtmp.db 2>/dev/null
command -v wtmpdb last busctl python3 rsync
python3 --version
python3 -m venv --help >/dev/null && dpkg -l python3-venv 2>/dev/null | tail -1
section docker-and-services
docker version --format '{{.Server.Version}}'
docker compose version
docker info --format 'driver={{.Driver}} root={{.DockerRootDir}} cgroup={{.CgroupVersion}} runtimes={{range $name, $_ := .Runtimes}}{{$name}}{{" "}}{{end}}'
docker ps --format '{{.Names}} {{.Image}}'
docker image ls --format '{{.Repository}}:{{.Tag}}' | sort | head -35
ps -C dockerd -o uid= | sort | uniq -c
ss -ltnH | awk '{print $4}' | sort -u
systemctl list-units --type=service --state=running --no-legend | awk '{print $1}' | sed -E 's/user@[0-9]+/user@UID/g' | sort -u
section nginx-and-tls
nginx -v
nginx -T 2>&1 | awk '/^# configuration file|^[[:space:]]*(listen|server_name|include.*sites-|ssl_certificate[[:space:]])/ {print}'
ls -l /etc/nginx/sites-enabled
for d in dash1 dash2; do getent ahosts "$d.internal.example.org" | awk '$2=="STREAM" {print $1,$3}'; done
cert=/etc/ssl/managed/internal.example.org/current/fullchain.pem
key=/etc/ssl/managed/internal.example.org/current/privkey.pem
openssl x509 -in "$cert" -noout -dates -issuer -ext subjectAltName
test "$(openssl x509 -in "$cert" -pubkey -noout | sha256sum)" = "$(openssl pkey -in "$key" -pubout | sha256sum)" && echo 'certificate public key matches'
systemctl list-timers --all --no-legend | awk '/cert|tls/ {print $(NF-1),$NF}'
rg -l 'reload nginx|nginx -s reload' /etc/systemd/system /usr/local/sbin /etc/letsencrypt/renewal-hooks 2>/dev/null | head -15
section gpu
lspci -nn | awk '/NVIDIA|MetaX|VGA compatible controller|3D controller/'
ldconfig -p | awk '/nvidia-ml|mxsml|mcruntime|maca/'
dpkg-query -W -f='${Package} ${Version}\n' | awk '/^(nvidia|metax|maca|mxsml|mx-smi|getent)/ {print}'
if command -v nvidia-smi >/dev/null; then
  timeout 10 nvidia-smi --query-gpu=index,name,driver_version,pci.bus_id,utilization.gpu,memory.used,memory.total,mig.mode.current --format=csv
  timeout 10 nvidia-smi --query-compute-apps=pid,used_memory --format=csv | awk -F', ' 'NR==1{print "compute processes by reported VRAM"} NR>1{print $2}' | sort | uniq -c
  timeout 10 nvidia-smi pmon -s um -c 3 | awk '/^#/ {print;next} {print $1,($2=="-"?"idle":"pid"),$4,$5,$8}'
fi
if command -v mx-smi >/dev/null; then
  bin=$(command -v mx-smi)
  readlink -f "$bin"
  dpkg -S "$bin" 2>/dev/null
  for arg in --version --help --show-process --show-all-process --show-usage --json; do
    printf '\n%s\n' "$arg"
    timeout 8 "$bin" "$arg" 2>&1 | sed -E '/[Pp]rocess|[Pp][Ii][Dd]|[Mm]emory|[Uu]sage|[Uu]til|[Dd]river|[Rr]untime|[Vv]ersion|[Ee]rror|^ *\|/!d' | head -85 | sed -E 's@(/(home|root|Data[0-9]*)/)[^ |"]+@\1REDACTED@g'
    printf 'exit=%s\n' "${PIPESTATUS[0]}"
  done
  ls -d /opt/maca* /usr/local/maca* 2>/dev/null
  for dir in /opt/maca* /usr/local/maca* /usr/include /usr/src/metax*; do
    test ! -d "$dir" || find "$dir" -maxdepth 4 \( -iname '*mxsml*.h' -o -iname '*mxsml*.so*' \) -print 2>/dev/null | head -20
  done
  lib=$(ldconfig -p | awk '/libmxsml\.so/{print $NF;exit}')
  if test -z "$lib"; then lib=$(ldd "$bin" | awk '/libmxsml\.so/{print $3;exit}'); fi
  if test -r "${lib:-/nonexistent}"; then
    nm -D --defined-only "$lib" | awk '{print $NF}' | rg -i 'process|IpUsage|MemoryUsage|DeviceInfo' | head -100
  fi
  python3 - <<'PY'
from pathlib import Path
from collections import Counter
devices = {p.resolve() for pattern in ('dri/renderD*', 'metax*', 'mxc*') for p in Path('/dev').glob(pattern)}
keys = Counter()
matched = set()
for path in Path('/proc').glob('[0-9]*/fd'):
    try:
        entries = list(path.iterdir())
    except OSError:
        continue
    for entry in entries:
        try:
            if entry.resolve(strict=True) not in devices:
                continue
            matched.add(path.parent.name)
            data = (path.parent / 'fdinfo' / entry.name).read_text()
        except (OSError, RuntimeError):
            continue
        keys.update(line.split(':', 1)[0] for line in data.splitlines())
print('GPU device descriptors', sorted(str(d) for d in devices))
print('PID count with GPU descriptors', len(matched), 'fdinfo keys', dict(keys))
PY
fi
