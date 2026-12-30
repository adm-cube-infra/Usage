"""Render a private, self-contained deployment tree without editing the checkout."""

import argparse
import ipaddress
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

import yaml
from adm_accounting.instances import canonical

ROOT = Path(__file__).resolve().parent


class Strict(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError("duplicate YAML key")
        return result


def read(path):
    return yaml.load(path.read_text(), Loader=Strict)


def check(ok, key):
    if not ok:
        raise ValueError("Invalid setting: " + key)


def shape(cfg, example, key="config"):
    if type(example) is float:
        check(type(cfg) in (int, float), key)
        return
    check(type(cfg) is type(example), key)
    if isinstance(cfg, dict):
        check(cfg.keys() == example.keys(), key + " (missing or unknown fields)")
        for k, v in example.items():
            shape(cfg[k], v, key + "." + k)
    elif isinstance(cfg, str):
        check(not any(ord(x) < 32 for x in cfg), key)
        if key.endswith("_file") and cfg:
            check(Path(cfg).is_absolute(), key)
    elif type(cfg) is int:
        check(1 <= cfg <= 65535, key)


def word(value):
    check(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", value), "identifier")
    return value


def path(value):
    check(
        re.fullmatch(r"(/[a-zA-Z0-9_.-]+)+", value) and ".." not in Path(value).parts,
        "absolute path",
    )
    return value


def domain(value):
    check(
        len(value) <= 235
        and all(
            re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x)
            for x in value.split(".")
        ),
        "hostname",
    )
    return value


def secret(filename):
    if not filename:
        return ""
    value = Path(filename).read_text().rstrip("\r\n")
    check(value and all(c.isprintable() for c in value), "secret file")
    return value


def write(name, text):
    target = OUT / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    target.chmod(0o600)


def edit(name, pairs):
    target = OUT / name
    data = target.read_text()
    for old in pairs:
        check(old in data, "template " + str(name) + " " + old)
    pattern = "|".join(re.escape(x) for x in sorted(pairs, key=len, reverse=True))
    target.write_text(re.sub(pattern, lambda m: str(pairs[m.group()]), data))


def envfile(name, values):
    def quote(v):
        s = str(v)
        check("'" not in s and "\\" not in s and "\n" not in s, "env file value")
        return "'" + s + "'"

    write(name, "".join(k + "=" + quote(v) + "\n" for k, v in values.items()))


def generate(cfg):
    site = cfg["site"]
    # The first render needs an address for local listeners and source ACLs.
    endpoint = site["management_ip"]
    if endpoint == "management" + site["host_suffix"] + "." + site["internal_domain"]:
        import socket
        try:
            ips = {row[4][0] for row in socket.getaddrinfo(domain(endpoint), None, socket.AF_INET)}
        except socket.gaierror as exc:
            raise ValueError("cannot resolve management hostname") from exc
        check(len(ips) == 1, "management hostname must resolve to one IPv4")
        endpoint = ips.pop()
    addr = str(ipaddress.IPv4Address(endpoint))
    suffix = site["host_suffix"]
    check(re.fullmatch("(?:-[a-z0-9-]{1,24})?", suffix), "host_suffix")
    internal = domain(site["internal_domain"])
    external = domain(site["external_domain"])
    check(internal != external, "distinct domains")
    env = dict(
        CUBE_INTERNAL_DOMAIN=internal,
        CUBE_EXTERNAL_DOMAIN=external,
        CUBE_HOST_SUFFIX=suffix,
    )
    names = {
        **{f"dash{i}.internal.example.org": f"dash{i}{suffix}.{internal}" for i in (1, 2)},
        "-test.internal.example.org": suffix + "." + internal,
        "-test.external.example.org": suffix + "." + external,
        "internal.example.org": internal,
        "external.example.org": external,
        "192.0.2.229": addr,
    }
    for item in INPUTS:
        src = ROOT / item
        check(
            not src.is_symlink() and not any(x.is_symlink() for x in src.rglob("*")),
            item,
        )
        if src.is_file():
            shutil.copy2(src, OUT / item)
        else:
            shutil.copytree(
                src,
                OUT / item,
                ignore=shutil.ignore_patterns(
                    "__pycache__",
                    ".DS_Store",
                    ".ruff_cache",
                    ".pytest_cache",
                    "*.pyc",
                    "*.key",
                    "*.pem",
                    ".env*",
                    "secrets",
                    "*.whl",
                    "*.asc",
                    "id_ed25519*",
                    "variables.env",
                ),
            )
    for f in OUT.rglob("*"):
        check(not f.is_symlink(), str(f))
        if f.is_file() and "vendor" not in f.parts:
            text = f.read_text()
            pairs = {k: v for k, v in names.items() if k in text}
            if pairs:
                edit(f, pairs)
    w = cfg["web"]
    db = cfg["database"]
    cube = cfg["cube"]
    collector = cfg["collector"]
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(w["timezone"])
    except ZoneInfoNotFoundError:
        raise ValueError("timezone") from None
    check(re.fullmatch(r"[a-zA-Z0-9._/+:-]+", w["timezone"]), "timezone")
    check(db["port"] != w["port"], "port collision")
    etc = path(w["etc"])
    values = dict(
        COMPOSE_PROJECT_NAME=word(w["project"]),
        ADM_SERVER=w["label"],
        ADM_HOST=domain(w["host"] or "usage" + suffix + "." + internal),
        ADM_TZ=w["timezone"],
        ADM_WEB_PORT=w["port"],
        ADM_ETC=etc,
        ADM_SESSION_HOURS=w["session_hours"],
        ADM_IDLE_MINUTES=w["idle_minutes"],
        ADM_LIVE_STALE_SECONDS=w["live_stale_seconds"],
        ADM_DB_PORT=db["port"],
        ADM_DB_IMAGE=db["image"],
        ADM_DB_DATA=path(db["data"]),
        ADM_RELEASE=word(w["release"]),
    )
    check(re.fullmatch("[a-z0-9][a-z0-9_-]*", w["project"]), "project")
    if cube["enabled"]:
        if cube["instance"]:
            values["CUBE_INSTANCE_UUID"] = canonical(cube["instance"])
        values["COMPOSE_FILE"] = "compose.yaml:compose.cube.yaml"
    envfile(".env", values)
    edit(
        "scripts/install.sh",
        {
            "ADM_WEB_PORT=14883": "ADM_WEB_PORT=" + str(w["port"]),
            "ADM_DB_PORT=14336": "ADM_DB_PORT=" + str(db["port"]),
            "ADM_SESSION_HOURS=12": "ADM_SESSION_HOURS=" + str(w["session_hours"]),
            "ADM_IDLE_MINUTES=30": "ADM_IDLE_MINUTES=" + str(w["idle_minutes"]),
            "ADM_TZ=Asia/Shanghai": "ADM_TZ=" + w["timezone"],
        },
    )
    edit(
        "compose.yaml",
        {
            'ADM_FOOTER_TEXT: ""': "ADM_FOOTER_TEXT: " + yaml.safe_dump(
                cfg["footer_text"].strip().replace("$", "$$"), default_style='"', allow_unicode=True, width=10000
            ).strip(),
            "--max-connections=48": "--max-connections=" + str(db["max_connections"]),
            "--innodb-buffer-pool-size=384M": f"--innodb-buffer-pool-size={db['buffer_pool_mib']}M",
        },
    )
    ca = cube["ca_path"]
    if ca != "../ca.crt":
        path(ca)
    edit(
        "compose.cube.yaml",
        {
            f"CUBE_ISSUER: https://{addr}": f"CUBE_ISSUER: https://id{suffix}.{internal}",
            "CUBE_CLIENT: usage": 'CUBE_CLIENT: "' + word(cube["client"]) + '"',
            "/application/o/usage/": "/application/o/"
            + word(cube["issuer_slug"])
            + "/",
            "../ca.crt": ca,
            "/var/lib/cube-edge/local": path(cube["edge_path"]),
        },
    )
    if cube["enabled"]:
        if cube.get("binding_token_file"):
            key = secret(cube["binding_token_file"])
            check(re.fullmatch("[a-f0-9]{64}", key), "bindings credential")
            write("secrets/iam-bindings", key)
            mount = "      - ${ADM_ETC}/secrets/iam-summary:/run/adm/iam-summary:ro"
            edit("compose.cube.yaml", {mount: mount + "\n" + mount.replace("iam-summary", "iam-bindings")})
        if cube["slo_token_file"]:
            env["CUBE_SLO_TOKEN"] = secret(cube["slo_token_file"])
        namespace = cube["account_namespace"]
        if namespace:
            check(re.fullmatch(r"https://[a-z0-9.-]+/application/o/"+re.escape(cube["issuer_slug"])+"/",namespace),"account namespace")
            env["CUBE_ACCOUNT_NAMESPACE"] = namespace
        env["CUBE_INTERNAL_HOST"] = values["ADM_HOST"]
        env["CUBE_EXTERNAL_HOST"] = domain(w["external_host"] or "usage" + suffix + "." + external)
        check(env["CUBE_INTERNAL_HOST"] != env["CUBE_EXTERNAL_HOST"],"distinct browser entries")
        envfile("variables.env", env)
        for key, out in [
            ("oidc_secret_file", "oidc"),
            ("summary_token_file", "iam-summary"),
        ]:
            if cube[key]:
                write("secrets/" + out, secret(cube[key]))
    for f in (OUT / "deploy/nginx").glob("*.internal.example.org.conf"):
        f.rename(f.with_name(f.name.replace(".internal.example.org", suffix + "." + internal)))
    check(re.fullmatch("[a-z][a-z0-9]{0,15}", collector["node"]), "node")
    envfile(
        "collector.env",
        dict(
            ADM_NODE_ID=collector["node"],
            ADM_NODE_UUID=canonical(collector["node_uuid"]) if collector["node_uuid"] else "",
            ADM_DB_HOST=domain(collector["db_host"]),
            ADM_DB_PORT=collector["local_port"],
        ),
    )
    check(
        collector["nvidia"]["timeout"] <= 30
        and collector["metax"]["timeout"] <= 30
        and collector["cron_seconds"] <= 300
        and collector["login_seconds"] <= 300,
        "collector timeout",
    )
    check(
        0.1 <= collector["interval"] <= 300
        and 0 < collector["interval"] <= collector["bucket_seconds"]
        and 3600 % collector["bucket_seconds"] == 0,
        "sampling interval",
    )
    for key in ["include", "exclude"]:
        check(all(type(v) in (str, int) for v in collector[key]), key)
    lines = [
        k + " = " + json.dumps(collector[k], ensure_ascii=False)
        for k in (
            "interval",
            "bucket_seconds",
            "spool_mib",
            "live_gid",
            "discover_active_uids",
            "include",
            "exclude",
        )
    ]
    for k in ["renames", "uid_epochs"]:
        lines.append("[" + k + "]")
        for row in collector[k]:
            check(
                type(row) == list
                and len(row) == 2
                and all(isinstance(x, str) for x in row),
                k,
            )
            lines.append(json.dumps(row[0]) + " = " + json.dumps(row[1]))
    lines.extend(
        [
            "[providers.cpu]",
            "[providers.ram]",
            "[providers.cron_ram]",
            "interval = " + str(collector["cron_seconds"]),
            "[providers.login]",
            "interval = " + str(collector["login_seconds"]),
        ]
    )
    for gpu in ["nvidia", "metax"]:
        enabled = collector[gpu]["enabled"]
        check(enabled in ("auto", "on", "off"), gpu + ' enabled (auto, "on", "off")')
        lines.append("[providers." + gpu + "]")
        if enabled != "auto":
            lines.append("enabled = " + json.dumps(enabled == "on"))
        lines.append("timeout = " + str(collector[gpu]["timeout"]))
    import tomllib

    data = "\n".join(lines) + "\n"
    tomllib.loads(data)
    write("deploy/collector.toml", data)


INPUTS = [
    "adm_accounting",
    "deploy",
    "db",
    "tests",
    "scripts",
    "compose.yaml",
    "compose.cube.yaml",
    "Dockerfile",
    ".dockerignore",
    "requirements-collector.txt",
    "requirements-web.txt",
    "requirements-constraints.txt",
]


def main():
    global OUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    target = (args.output or ROOT / "build").absolute()
    if any(target.resolve().is_relative_to((ROOT / item).resolve()) for item in INPUTS):
        parser.error("output in source tree")
    if not args.check and (target.exists() or target.is_symlink()):
        parser.error("choose a new output directory")
    try:
        cfg = read(args.config)
        if isinstance(cfg, dict):
            cfg.setdefault("footer_text", "")
        shape(cfg, read(ROOT / "config.example.yaml"))
        with tempfile.TemporaryDirectory(
            dir=None if args.check else target.parent
        ) as tmp:
            OUT = Path(tmp) / "release"
            OUT.mkdir()
            generate(cfg)
            if not args.check:
                OUT.rename(target)
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        yaml.YAMLError,
        RecursionError,
    ) as exc:
        parser.error(
            str(exc)
            if isinstance(exc, (ValueError, OSError))
            else "invalid YAML or configuration"
        )
    print("configuration OK" if args.check else target)


if __name__ == "__main__":
    main()
