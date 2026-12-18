"""The local token vault (core/vault.py): GNOME Keyring through secret-tool,
for programs, never the model. secret-tool is replaced by an in-memory fake:
no test reads or writes the user's keyring."""

import io
import json
import secrets
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import no_live_desktop  # run alone too: no keyring, no desktop
from omarchy_ai.core import vault


class FakeSecretTool:
    """secret-tool's store/lookup/clear/search over a dict, recording argv."""

    def __init__(self):
        self.items: dict[tuple, str] = {}
        self.calls: list[list[str]] = []

    @staticmethod
    def _attrs(args: list[str]) -> tuple:
        return tuple(sorted(zip(args[::2], args[1::2])))

    def __call__(self, args, value=None):
        self.calls.append(list(args))
        command, rest = args[0], list(args[1:])
        if command == "store":
            assert args[1] == "--label"
            rest = list(args[3:])
            self.items[self._attrs(rest)] = value
            return subprocess.CompletedProcess(args, 0, "", "")
        if command == "lookup":
            found = self.items.get(self._attrs(rest))
            return subprocess.CompletedProcess(args, 0 if found else 1, found or "", "")
        if command == "clear":
            self.items.pop(self._attrs(rest), None)
            return subprocess.CompletedProcess(args, 0, "", "")
        if command == "search":
            wanted = set(self._attrs([a for a in rest if not a.startswith("--")]))
            out, err = [], []
            for attrs, secret in self.items.items():
                if wanted <= set(attrs):
                    err += [f"attribute.{k} = {v}" for k, v in attrs]
                    out.append(f"secret = {secret}")
            return subprocess.CompletedProcess(args, 0, "\n".join(out), "\n".join(err))
        raise AssertionError(f"unexpected secret-tool call {args}")


def run_cli(*argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with (
        redirect_stdout(out),
        redirect_stderr(err),
        patch("sys.stdin", io.StringIO(stdin)),
    ):
        code = vault.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class VaultTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSecretTool()
        patcher = patch.object(vault, "_secret_tool", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.value = secrets.token_urlsafe(24)  # never a literal secret in the code

    def argv_text(self) -> str:
        return json.dumps(self.fake.calls)

    def test_set_then_get_round_trips_through_stdin(self):
        code, out, err = run_cli("set", "Home Assistant", stdin=self.value + "\n")
        self.assertEqual(code, 0, err)
        self.assertNotIn(self.value, out + err)
        code, out, _ = run_cli("get", "home-assistant")  # the same name, normalized
        self.assertEqual((code, out), (0, self.value))

    def test_value_is_never_in_any_argv(self):
        run_cli("set", "github", stdin=self.value)
        run_cli("get", "github")
        run_cli("list")
        self.assertNotIn(self.value, self.argv_text())

    def test_a_value_on_the_command_line_is_refused(self):
        code, _, err = run_cli("set", "github", self.value)
        self.assertEqual(code, 2)
        self.assertIn("stdin", err)
        self.assertEqual(self.fake.items, {})

    def test_missing_name_exits_1_and_says_how_to_store_it(self):
        code, out, err = run_cli("get", "home assistant")
        self.assertEqual((code, out), (1, ""))
        self.assertIn('omarchy-ai-vault set "home assistant"', err)

    def test_list_shows_names_only(self):
        run_cli("set", "weather api", stdin=self.value)
        code, out, _ = run_cli("list")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), ["weather api"])
        self.assertNotIn(self.value, out)

    def test_delete(self):
        run_cli("set", "github", stdin=self.value)
        self.assertEqual(run_cli("delete", "github")[0], 0)
        self.assertEqual(run_cli("get", "github")[0], 1)
        self.assertEqual(run_cli("delete", "github")[0], 1)

    def test_empty_value_is_refused(self):
        code, _, err = run_cli("set", "github", stdin="\n")
        self.assertEqual(code, 1)
        self.assertIn("empty", err)

    def test_items_carry_the_vault_attributes_only(self):
        vault.store("GitHub", self.value)
        (attrs,) = self.fake.items
        self.assertEqual(
            dict(attrs),
            {"application": "omarchy-ai", "purpose": "vault", "name": "github"},
        )

    def test_stored_values_are_masked(self):
        from omarchy_ai.execution import passwords

        saved = (passwords._cache, passwords._loaded)
        self.addCleanup(lambda: setattr(passwords, "_cache", saved[0]))
        self.addCleanup(lambda: setattr(passwords, "_loaded", saved[1]))
        vault.store("github", self.value)
        with (
            patch.object(passwords, "_key_values", return_value=[]),
            patch.object(passwords.sudo_approval, "retrieve", return_value=None),
            patch.object(passwords, "spoken_password", return_value=None),
            patch("omarchy_ai.execution.site_login.saved_passwords", return_value=[]),
        ):
            passwords._read_secrets()
            self.assertIn(self.value, passwords.known_secrets())
            masked = passwords.redact(f"token={self.value}")
        self.assertNotIn(self.value, masked)

    def test_without_secret_tool_it_says_so(self):
        real = no_live_desktop.real_vault_secret_tool
        with patch("subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(vault.VaultError) as caught:
                real(["search", "--all", *vault.ATTRIBUTES])
        self.assertIn("secret-tool", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
