"""Download or verify one Usage Debian 13 / CPython 3.13 wheelhouse."""
import argparse
import hashlib
from pathlib import Path
import platform
import subprocess
import sys

BASE = Path(__file__).resolve().parent
MACHINES = {"amd64": "x86_64", "arm64": "aarch64"}


def native_arch():
    for arch, machine in MACHINES.items():
        if platform.machine().lower() == machine:
            return arch
    raise ValueError(f"unsupported architecture: {platform.machine()}")


def download(directory, arch):
    directory.mkdir(parents=True, exist_ok=True)
    if any(p.name != ".keep" for p in directory.iterdir()):
        raise ValueError("download requires an empty directory")
    machine = MACHINES[arch]
    cmd = [sys.executable, "-m", "pip", "download", "--disable-pip-version-check",
           "--dest", str(directory.resolve()), "--only-binary=:all:",
           "--python-version", "3.13", "--implementation", "cp", "--abi", "cp313"]
    # Debian 13 glibc accepts the binary tags in the reviewed manifests.
    for tag in ("manylinux_2_34", "manylinux_2_28", "manylinux_2_26",
                "manylinux_2_17", "manylinux2014"):
        cmd.extend(["--platform", f"{tag}_{machine}"])
    cmd.extend(["-c", "requirements-constraints.txt", "-r", "requirements-web.txt",
                "-r", "requirements-collector.txt"])
    subprocess.run(cmd, cwd=BASE.parent, check=True)


def verify(directory, arch):
    manifest = BASE / f"wheels.{arch}.sha256"
    expected = {}
    for line in manifest.read_text().splitlines():
        digest, name = line.split()
        expected[name] = digest
    found = {p.name for p in directory.iterdir() if p.name != ".keep"}
    if not expected or found != expected.keys():
        raise ValueError(f"wrong wheelhouse for {arch}: missing={sorted(expected.keys()-found)}, "
                         f"unexpected={sorted(found-expected.keys())}")
    for name, digest in expected.items():
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"not a regular wheel: {name}")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"SHA256 mismatch: {name}")
    print(f"{arch}: verified {len(found)} wheels")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["download", "verify"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--arch", choices=MACHINES, help="target architecture (default: local)")
    args = parser.parse_args()
    try:
        target = args.arch or native_arch()
        if args.action == "download":
            download(args.directory, target)
        verify(args.directory, target)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
