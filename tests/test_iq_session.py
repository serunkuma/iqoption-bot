"""Tests for session credential handling."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from iqoption_api.errors import SessionError
from iqoption_api.session import (
    ENV_VAR,
    Session,
    load_ssid,
    mask,
    parse_env_file,
)


class MaskTest(unittest.TestCase):
    def test_middle_is_hidden(self) -> None:
        masked = mask("06986db1e04b5dda6c3b8cc60ea696en")
        self.assertTrue(masked.startswith("0698"))
        self.assertTrue(masked.endswith("en"))
        self.assertNotIn("db1e04b5", masked)

    def test_short_secret_is_fully_hidden(self) -> None:
        self.assertEqual("******", mask("abcdef"))

    def test_empty_is_labelled(self) -> None:
        self.assertEqual("<empty>", mask(""))


class ParseEnvFileTest(unittest.TestCase):
    def test_comments_blanks_export_and_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ssid.env"
            path.write_text(
                "# comment\n\nIQ_SSID=abc123\nexport OTHER='x y'\nmalformed\n",
                encoding="utf-8",
            )
            values = parse_env_file(path)
        self.assertEqual("abc123", values["IQ_SSID"])
        self.assertEqual("x y", values["OTHER"])
        self.assertNotIn("malformed", values)


class LoadSsidTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_environment_wins(self) -> None:
        (self.root / "ssid.env").write_text("IQ_SSID=from-file\n", encoding="utf-8")
        token = load_ssid(repo_root=self.root, env={ENV_VAR: "from-env"})
        self.assertEqual("from-env", token)

    def test_file_is_used_when_environment_is_empty(self) -> None:
        (self.root / "ssid.env").write_text("IQ_SSID=from-file\n", encoding="utf-8")
        token = load_ssid(repo_root=self.root, env={})
        self.assertEqual("from-file", token)

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(SessionError):
            load_ssid(repo_root=self.root, env={})

    def test_empty_value_raises(self) -> None:
        (self.root / "ssid.env").write_text("IQ_SSID=\n", encoding="utf-8")
        with self.assertRaises(SessionError):
            load_ssid(repo_root=self.root, env={})

    def test_session_repr_never_leaks_the_token(self) -> None:
        session = Session(ssid="06986db1e04b5dda6c3b8cc60ea696en")
        self.assertNotIn("db1e04b5", repr(session))
        self.assertNotIn("db1e04b5", str(session))


if __name__ == "__main__":
    unittest.main()
