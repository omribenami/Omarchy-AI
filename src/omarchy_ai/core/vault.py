"""The local token vault, for programs -- never for the model.

`omarchy-ai-vault get NAME` puts a stored value (an API key, a service token)
on stdout for the program that asked: a user tool's `run`, a task command
(`curl -H "Authorization: Bearer $(omarchy-ai-vault get 'github')" ...`).

Values live only in the user's GNOME Keyring (the Secret Service, through
`secret-tool`), each as one item with the attributes application=omarchy-ai,
purpose=vault, name=<the name, normalized>. No file holds a value, and a
value never passes through a command line: `set` reads it from stdin (with
no echo at a terminal), and secret-tool gets it on its stdin too. `list`
shows names only.

Every stored value is masked in command output, task files, the agenda and
logs (execution/passwords.py `known_secrets` reads `values()`), so a program
that prints one does not put it in front of a model or on disk.

This replaces the MyApi vault (myapiai.com), retired 2026-12-15 when MyApi
shut down; its values were never copied here, so each one is stored again
once with `omarchy-ai-vault set NAME`.
"""

from __future__ import annotations

import re
import subprocess
import sys

ATTRIBUTES = ("application", "omarchy-ai", "purpose", "vault")
TIMEOUT = 10


class VaultError(Exception):
    pass


def norm(name: str) -> str:
    """The name as stored and matched: lowercase words ("Home Assistant",
    "home-assistant" and "home assistant" are one name)."""
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def _secret_tool(
    args: list[str], value: str | None = None
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["secret-tool", *args],
            input=value,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise VaultError("secret-tool is not installed (package libsecret)") from exc
    except subprocess.TimeoutExpired as exc:
        raise VaultError("the keyring did not answer (is it locked?)") from exc


def _key(name: str) -> list[str]:
    key = norm(name)
    if not key:
        raise VaultError("a vault name needs at least one letter or digit")
    return [*ATTRIBUTES, "name", key]


def get(name: str) -> str | None:
    """The stored value, or None when nothing is stored under that name."""
    out = _secret_tool(["lookup", *_key(name)])
    return out.stdout if out.returncode == 0 and out.stdout else None


def store(name: str, value: str) -> None:
    if not value:
        raise VaultError("refusing to store an empty value")
    key = _key(name)
    out = _secret_tool(
        ["store", "--label", f"Omarchy AI vault: {norm(name)}", *key], value
    )
    if out.returncode != 0:
        raise VaultError(f"the keyring refused to store it: {out.stderr.strip()[:200]}")


def delete(name: str) -> bool:
    """True when something was stored under that name."""
    if get(name) is None:
        return False
    _secret_tool(["clear", *_key(name)])
    return True


def names() -> list[str]:
    """The stored names, never their values."""
    out = _secret_tool(["search", "--all", *ATTRIBUTES])
    # secret-tool prints each item's attributes on stderr (and its secret on
    # stdout); only the name attribute lines are read.
    found = re.findall(
        r"^attribute\.name = (.+)$", out.stderr + "\n" + out.stdout, re.M
    )
    return sorted({n.strip() for n in found if n.strip()})


def values() -> list[str]:
    """Every stored value, for masking (execution/passwords.py caches it).
    Local only: the keyring, never the network."""
    found = []
    for name in names():
        value = get(name)
        if value:
            found.append(value)
    return found


USAGE = (
    "usage: omarchy-ai-vault get NAME | set NAME (value on stdin) | delete NAME | list"
)


def _read_value() -> str:
    if sys.stdin.isatty():
        import getpass

        return getpass.getpass("Value (not shown): ")
    return sys.stdin.read().rstrip("\r\n")


def main(argv: list[str] | None = None) -> int:
    import json

    argv = list(sys.argv[1:] if argv is None else argv)
    command, rest = (argv[0], argv[1:]) if argv else ("", [])
    try:
        if command == "list" and not rest:
            print(json.dumps(names(), ensure_ascii=False))
            return 0
        if command == "get" and len(rest) == 1:
            value = get(rest[0])
            if value is None:
                print(
                    f"omarchy-ai-vault: nothing is stored under {norm(rest[0])!r}. "
                    f"Store it once with: omarchy-ai-vault set {json.dumps(rest[0])}",
                    file=sys.stderr,
                )
                return 1
            sys.stdout.write(value)
            return 0
        if command == "set" and len(rest) == 1:
            store(rest[0], _read_value())
            print(f"omarchy-ai-vault: stored {norm(rest[0])!r}", file=sys.stderr)
            return 0
        if command == "delete" and len(rest) == 1:
            if not delete(rest[0]):
                print(
                    f"omarchy-ai-vault: nothing is stored under {norm(rest[0])!r}",
                    file=sys.stderr,
                )
                return 1
            print(f"omarchy-ai-vault: deleted {norm(rest[0])!r}", file=sys.stderr)
            return 0
    except VaultError as exc:
        print(f"omarchy-ai-vault: {exc}", file=sys.stderr)
        return 1
    if command == "set" and len(rest) > 1:
        print(
            "omarchy-ai-vault: the value is read from stdin, never from the command line",
            file=sys.stderr,
        )
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
