"""Render collector-only SSH settings from a trusted Usage host's public key."""
from pathlib import Path
import re
import sys


def render(template, node, upstream, management_pin):
    if not re.fullmatch(r"c[1-9][0-9]{0,2}", node):
        raise ValueError("expected a compute node")
    if upstream == "management":
        pin = management_pin
        independent = ""
    else:
        pin = upstream
        match = re.fullmatch(r"([a-z0-9.-]+) ssh-ed25519 [A-Za-z0-9+/]{68}", pin)
        if not match:
            raise ValueError("expected one verified Usage hostname and Ed25519 host key")
        independent = match[1]
        if len(independent) > 253 or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", independent
        ):
            raise ValueError("expected Usage DNS name")
    endpoint = re.fullmatch(r"(?:\[([a-zA-Z0-9.-]+)\]:(\d+)|([a-zA-Z0-9.-]+)) ssh-ed25519 [^\n]+", pin)
    if not endpoint:
        raise ValueError("invalid SSH host pin")
    host, port = endpoint[1] or endpoint[3], endpoint[2] or "22"
    if not 0 < int(port) <= 65535:
        raise ValueError("invalid SSH port")
    template, count = re.subn(
        r"/usr/bin/ssh -p \d+ ",
        f"/usr/bin/ssh -F /dev/null -o IdentitiesOnly=yes -o GlobalKnownHostsFile=/dev/null -p {port} ",
        template,
    )
    if count != 1 or "-o StrictHostKeyChecking=yes " not in template or "-o UserKnownHostsFile=/etc/adm-accounting/hosts " not in template:
        raise ValueError("expected rendered Compute SSH service template")
    template, count = re.subn(r"CUSER@[a-zA-Z0-9.-]+(?=')", f"usage{node[1:]}@{host}", template)
    if count != 1 or "-L 127.0.0.1:14336:127.0.0.1:14338 " not in template:
        raise ValueError("expected rendered Compute forwarding service with default Usage ports")
    return template, pin, independent


if __name__ == "__main__":
    target = Path(sys.argv[1])
    service, pin, independent = render(
        Path("cube-compute/join/forward.service").read_text(),
        Path("/etc/cube-node").read_text().strip(),
        Path("collector/endpoint").read_text().strip(),
        Path("/etc/cube-push/hosts").read_text().strip(),
    )
    (target / "cube-forward.service").write_text(service)
    (target / "hosts").write_text(pin + "\n")
    if independent:
        (target / "usage-host").write_text(independent + "\n")
