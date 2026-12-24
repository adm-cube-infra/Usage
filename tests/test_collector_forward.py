import unittest
from scripts.collector_forward import render


class ForwardTest(unittest.TestCase):
    template = ("ExecStart=/bin/bash -c '/usr/bin/ssh -p 222 -o StrictHostKeyChecking=yes "
                "-o UserKnownHostsFile=/etc/adm-accounting/hosts "
                "-L 127.0.0.1:14336:127.0.0.1:14338 CUSER@management.example.com'")
    mgmt = "[management.example.com]:222 ssh-ed25519 " + "a" * 68
    app = "usage.example.com ssh-ed25519 " + "b" * 68

    def test_independent(self):
        service, pin, host = render(self.template, "c15", self.app, self.mgmt)
        self.assertIn("usage15@usage.example.com", service)
        self.assertIn("-p 22 ", service)
        self.assertNotIn("management.example.com", service)
        self.assertEqual(pin, self.app)
        self.assertEqual(host, "usage.example.com")

    def test_colocated(self):
        service, pin, host = render(self.template, "c1", "management", self.mgmt)
        self.assertIn("usage1@management.example.com", service)
        self.assertIn("-p 222 ", service)
        self.assertEqual(pin, self.mgmt)
        self.assertFalse(host)

    def test_invalid(self):
        for bad in ["", "192.0.2.1", self.app + "\n" + self.mgmt, "../" + self.app]:
            with self.assertRaises(ValueError):
                render(self.template, "c1", bad, self.mgmt)
