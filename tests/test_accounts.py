"""账号簿：config.yaml 多账号解析 + 学号解析。"""

from __future__ import annotations

import unittest

from src.config.settings import Account, Settings, init
from src import accounts


class AccountConfigTest(unittest.TestCase):
    def test_flat_student_id_keys(self) -> None:
        cfg = Settings({"ustc": {
            "PB00000064": {"password": "p64"},
            "PB00000031": "p31",
        }}).ustc

        self.assertEqual([a.username for a in cfg.accounts],
                         ["PB00000064", "PB00000031"])
        # 没写 default → 第一个
        self.assertEqual(cfg.username, "PB00000064")
        self.assertEqual(cfg.password, "p64")

    def test_explicit_default(self) -> None:
        cfg = Settings({"ustc": {
            "PB00000064": {"password": "p64"},
            "PB00000031": {"password": "p31"},
            "default": "PB00000031",
        }}).ustc

        self.assertEqual(cfg.username, "PB00000031")
        self.assertEqual(cfg.password, "p31")

    def test_legacy_single_account_still_works(self) -> None:
        cfg = Settings({"ustc": {
            "username": "PB00000064", "password": "old",
        }}).ustc

        self.assertEqual([a.username for a in cfg.accounts], ["PB00000064"])
        self.assertEqual(cfg.username, "PB00000064")
        self.assertEqual(cfg.password, "old")

    def test_legacy_username_is_default_when_mixed(self) -> None:
        cfg = Settings({"ustc": {
            "username": "PB00000064", "password": "old",
            "PB00000031": {"password": "p31"},
        }}).ustc

        self.assertEqual(cfg.username, "PB00000064")
        self.assertIn("PB00000031", [a.username for a in cfg.accounts])

    def test_no_accounts(self) -> None:
        cfg = Settings({"ustc": {}}).ustc
        self.assertEqual(cfg.accounts, [])
        self.assertEqual(cfg.username, "")


class SplitAccountArgTest(unittest.TestCase):
    def setUp(self) -> None:
        init(Settings({"ustc": {
            "PB00000064": {"password": "p64"},
            "PB00000031": {"password": "p31"},
            "default": "PB00000064",
        }}))

    def test_bare_student_id(self) -> None:
        account, rest, err = accounts.split_account_arg(["PB00000031", "all"])
        self.assertIsNone(err)
        self.assertEqual(account.username, "PB00000031")
        self.assertEqual(account.password, "p31")
        self.assertEqual(rest, ["all"])

    def test_u_flag_anywhere(self) -> None:
        account, rest, err = accounts.split_account_arg(["-u", "PB00000031", "all"])
        self.assertIsNone(err)
        self.assertEqual(account.username, "PB00000031")
        self.assertEqual(rest, ["all"])

        account, rest, err = accounts.split_account_arg(["all", "--as=PB00000031"])
        self.assertIsNone(err)
        self.assertEqual(account.username, "PB00000031")
        self.assertEqual(rest, ["all"])

    def test_no_account_means_default(self) -> None:
        account, rest, err = accounts.split_account_arg(["all"])
        self.assertIsNone(account)
        self.assertIsNone(err)
        self.assertEqual(rest, ["all"])

    def test_unknown_account(self) -> None:
        account, rest, err = accounts.split_account_arg(["PB99999999"])
        self.assertIsNone(account)
        self.assertIn("未配置学号", err)
        self.assertIn("PB00000064", err)

    def test_allow_bare_false_for_keyword_commands(self) -> None:
        account, rest, err = accounts.split_account_arg(
            ["PB00000031"], allow_bare=False
        )
        self.assertIsNone(account)
        self.assertIsNone(err)
        self.assertEqual(rest, ["PB00000031"])

    def test_flag_missing_value(self) -> None:
        _, _, err = accounts.split_account_arg(["-u"])
        self.assertIn("需要学号", err)

    def test_accounts_text_hides_password(self) -> None:
        text = accounts.accounts_text()
        self.assertIn("PB00000064", text)
        self.assertIn("PB00000031", text)
        self.assertNotIn("p64", text)
        self.assertNotIn("p31", text)


if __name__ == "__main__":
    unittest.main()
