import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent


class ConfigTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "release"
        self.config = self.root / "config.yaml"
        self.data = yaml.safe_load((ROOT / "config.example.yaml").read_text())
        self.data["site"].update(
            internal_domain="campus.example.net",
            external_domain="outside.example.net",
            host_suffix="",
            management_ip="198.51.100.9",
        )

    def render(self, success=True, extra=""):
        self.config.write_text(yaml.safe_dump(self.data) + extra)
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "configure.py"),
                "--config",
                str(self.config),
                "--output",
                str(self.target),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def test_instance_binding_credentials(self):
        key = self.root / "binding.key"
        key.write_text("a" * 64)
        self.data["cube"].update(enabled=True, binding_token_file=str(key))
        self.render()
        target = self.target / "secrets/iam-bindings"
        self.assertEqual(target.read_text(), key.read_text())
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertIn("/run/adm/iam-bindings:ro", (self.target / "compose.cube.yaml").read_text())
        self.assertNotIn(key.read_text(), (self.target / "variables.env").read_text())

    def test_authentication_host(self):
        self.data["site"]["host_suffix"] = "-val9"
        self.data["cube"]["issuer_slug"] = "usage7ab1"
        self.render()
        text = (self.target / "compose.cube.yaml").read_text()
        self.assertIn("CUBE_ISSUER", text)
        self.assertIn("https://id-val9.campus.example.net/application/o/usage7ab1/", text)

    def test_invalid(self):
        self.render(False, "site: {}\n")
        self.render(False, "typo: true\n")
        self.data["site"]["host_suffix"] = "; bad"
        self.render(False)
        self.assertFalse(self.target.exists())

    def test_footer_text(self):
        self.data["footer_text"] = "项目 <A> & $LAB"
        self.render()
        services = yaml.safe_load((self.target / "compose.yaml").read_text())["services"]
        self.assertEqual(services["web"]["environment"]["ADM_FOOTER_TEXT"], "项目 <A> & $$LAB")

    def test_output(self):
        self.render()
        self.assertEqual(self.target.stat().st_mode & 0o077, 0)
        self.assertFalse((self.target / "config.yaml").exists())
        self.render(False)
        for p in self.target.rglob("*"):
            if p.is_file() and "vendor" not in p.parts:
                text = p.read_text()
                for old in (
                    "192.0.2.229",
                    "internal.example.org",
                    "external.example.org",
                ):
                    self.assertNotIn(old, text, str(p))
                if p.suffix == ".py":
                    compile(text, str(p), "exec")
                if p.suffix in (".yml", ".yaml"):
                    yaml.safe_load(text)

    def test_component(self):
        import tomllib

        self.data["collector"].update(include=[1000, "alice"], renames=[["new", "old"]])
        self.data["web"]["port"] = 18888
        self.data["cube"]["enabled"] = False
        self.render()
        env = (self.target / ".env").read_text()
        self.assertNotIn("COMPOSE_FILE", env)
        self.assertIn("ADM_WEB_PORT='18888'", env)
        self.assertIn("usage.campus.example.net", env)
        self.assertEqual(
            tomllib.loads((self.target / "deploy/collector.toml").read_text())[
                "renames"
            ]["new"],
            "old",
        )
