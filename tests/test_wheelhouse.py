import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import wheelhouse


class WheelhouseTest(unittest.TestCase):
    def test_target_arch(self):
        for machine, expected in [("x86_64", "amd64"), ("aarch64", "arm64")]:
            with patch("platform.machine", return_value=machine):
                self.assertEqual(wheelhouse.native_arch(), expected)
        with patch("platform.machine", return_value="other"):
            with self.assertRaises(ValueError):
                wheelhouse.native_arch()

    def test_manifest_parity(self):
        def read(arch, tag):
            names = set()
            for line in (wheelhouse.BASE / f"wheels.{arch}.sha256").read_text().splitlines():
                digest, name = line.split()
                self.assertRegex(digest, r"^[0-9a-f]{64}$")
                if not name.endswith("-any.whl"):
                    self.assertIn(tag, name)
                names.add(tuple(name.split("-")[:2]))
            return names

        self.assertEqual(read("amd64", "x86_64"), read("arm64", "aarch64"))

    def test_only_verified_files(self):
        with tempfile.TemporaryDirectory() as root, patch.object(wheelhouse, "BASE", Path(root)):
            directory = Path(root) / "packages"
            directory.mkdir()
            file = directory / "test.whl"
            digest = hashlib.sha256(b"ok").hexdigest()
            (Path(root) / "wheels.arm64.sha256").write_text(f"{digest}  test.whl\n")
            with self.assertRaises(ValueError):
                wheelhouse.verify(directory, "arm64")
            file.write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "SHA256"):
                wheelhouse.verify(directory, "arm64")
            file.write_bytes(b"ok")
            wheelhouse.verify(directory, "arm64")
            (directory / "extra.whl").touch()
            with self.assertRaisesRegex(ValueError, "unexpected"):
                wheelhouse.verify(directory, "arm64")
            with self.assertRaisesRegex(ValueError, "empty"):
                wheelhouse.download(directory, "amd64")
