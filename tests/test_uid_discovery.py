import unittest
from types import SimpleNamespace
from unittest.mock import patch

from adm_accounting.host import account_list


class UidDiscovery(unittest.TestCase):
    def test_non_enumerated_accounts(self):
        entries = {i: SimpleNamespace(pw_uid=i, pw_name=f"u{i}", pw_shell="/bin/bash")
                   for i in (100, 22014, 22015, 22016, 22017)}
        entries[22016].pw_shell = "/usr/sbin/nologin"
        by_name = {e.pw_name: e for e in entries.values()}
        by_name["u22017"] = entries[22015]
        with patch("adm_accounting.host.pwd.getpwall", return_value=[]), \
                patch("adm_accounting.host.pwd.getpwnam", side_effect=by_name.__getitem__), \
                patch("adm_accounting.host.pwd.getpwuid", side_effect=entries.__getitem__), \
                patch("adm_accounting.host.active_uids", return_value=[22014]):
            self.assertEqual(account_list(set(), set()), {})
            found = account_list(set(), set(), [100, 22015, 22016, 22017, 22018])
            self.assertEqual(set(found), {22014, 22015})
            self.assertEqual(account_list({"u22015"}, {"u22014", "22015"}, [22015]), {})
