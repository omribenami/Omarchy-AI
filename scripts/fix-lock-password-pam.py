#!/usr/bin/env python3
"""Remove the Flux prompt from Omarchy's password-only lock authentication.

Run with pkexec. Other PAM services and fingerprint authentication are unchanged.
"""

import os
from pathlib import Path
import shutil
import tempfile
import time


def password_only(text: str) -> str:
    lines = text.splitlines(keepends=True)
    return "".join(
        line
        for line in lines
        if not (
            line.split()[:3] == ["auth", "sufficient", "pam_exec.so"]
            and "/usr/lib/flux/flux-approve" in line.split()
        )
    )


def main() -> None:
    if os.geteuid() != 0:
        raise SystemExit("Run with pkexec: the PAM file is owned by root.")
    path = Path("/etc/pam.d/omarchy-lock-password")
    original = path.read_text()
    updated = password_only(original)
    if updated == original:
        print("Password authentication already has no Flux prompt.")
        return
    if "pam_unix.so" not in updated and "pam_systemd_home.so" not in updated:
        raise SystemExit("Refusing: no known password authentication module remains.")
    backup = path.with_name(path.name + f".bak-{time.time_ns()}")
    shutil.copy2(path, backup)
    fd, temporary = tempfile.mkstemp(prefix=".omarchy-lock-password-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(updated)
            out.flush()
            os.fsync(out.fileno())
        shutil.copystat(path, temporary)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    print(f"Password-only authentication restored. Backup: {backup}")


if __name__ == "__main__":
    main()
