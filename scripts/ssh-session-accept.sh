#!/bin/bash
# Run from the release workstation, using the already trusted host and private key.
set -euo pipefail
target=${1:?server1.internal.example.org or server2.internal.example.org}
[[ $target == server1.internal.example.org || $target == server2.internal.example.org ]]
ssh=(ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -i ./id_ed25519 "root@$target")
capture=$("${ssh[@]}" -T 'bash -s' <<'REMOTE'
set -euo pipefail
test -n "${XDG_SESSION_ID:-}"
name="adm-session-probe-$$"
if command -v tmux >/dev/null; then
    tmux -L "$name" -f /dev/null new-session -d -s probe 'sleep 18'
    mechanism=tmux
else
    mechanism=nohup
fi
nohup sleep 18 </dev/null >/dev/null 2>&1 &
child=$!
printf '%s %s %s %s\n' "$XDG_SESSION_ID" "$child" "$name" "$mechanism"
loginctl show-session "$XDG_SESSION_ID" -p Service -p State -p Class
REMOTE
)
printf '%s\n' "$capture"
read -r id child name mechanism <<< "$capture"
[[ $id =~ ^[[:alnum:]_]+$ && $child =~ ^[0-9]+$ && $name =~ ^adm-session-probe-[0-9]+$ && $mechanism =~ ^(tmux|nohup)$ ]]
"${ssh[@]}" "test -d /proc/$child; if test '$mechanism' = tmux; then tmux -L '$name' has-session -t probe; fi; result=\$(loginctl show-session '$id' -p State --value 2>/dev/null || true); printf 'After disconnect logind state=%s with background task present\n' \"\${result:-removed}\"; test \"\${result:-removed}\" = removed || test \"\$result\" = closing"
