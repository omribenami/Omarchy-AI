import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.execution import actions, files, tile_logs

from fakes.effects_journal import isolate_journal  # noqa: E402

setUpModule, tearDownModule = isolate_journal()


class LocalFileToolTests(unittest.TestCase):
    def test_sudo_access_uses_keyring_without_exposing_password(self):
        from omarchy_ai.execution import sudo_approval
        stored = SimpleNamespace(returncode=0, stdout="", stderr="")
        looked_up = SimpleNamespace(returncode=0, stdout="not-in-results\n", stderr="")
        with patch.object(sudo_approval, "_run", side_effect=[stored, looked_up]) as run:
            sudo_approval.store("not-in-results")
            self.assertEqual(sudo_approval.retrieve(), "not-in-results")
        self.assertEqual(run.call_count, 2)

    def test_readme_is_not_a_script_but_a_narrated_demo_is(self):
        # Journal 2026-09-27 08:18: README.md was marked a script and grep was blocked.
        readme = "## Install\n- one\n- two\n- three\nThen switch workspace.\n1. a\n2. b\n3. c step\n"
        self.assertFalse(actions._looks_like_script(readme, "~/Git/omarchy-ai/README.md"))
        self.assertFalse(actions._looks_like_script("- a\n- b\n- c\n", "notes.md"))
        demo = "In workspace 5 only:\nAll narration in parallel.\n1. Intro\n2. Terminal\n3. Browser\n"
        self.assertTrue(actions._looks_like_script(demo, "/home/u/commercial_prompt.md"))
        # Journal 2026-10-05 16:08:59: a feature inventory blocked her next find.
        inventory = ("## Features\n" + "| Narration suppression | never spoken | none |\n" * 6
                     + "- step one of the build\n- then the agent\n- finally the store\n")
        self.assertFalse(actions._looks_like_script(inventory, "features.md"))

    def test_submit_sudo_password_never_returns_the_secret(self):
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(actions.sudo_approval, "retrieve", return_value="not-in-results"), \
             patch.object(actions.desktop, "load_config", return_value=SimpleNamespace(sudo_access_enabled=True)), \
             patch.object(actions.shutil, "which", return_value="/usr/bin/wtype"), \
             patch.object(actions.desktop, "_screen_locked", return_value=False), \
             patch.object(actions.subprocess, "run", return_value=completed) as run:
            result = actions.submit_sudo_password({})
        self.assertTrue(result.ok)
        self.assertNotIn("not-in-results", result.message)
        # The password, then Return (_desktop_env also asks hyprctl for the session).
        self.assertEqual([c.args[0][0] for c in run.call_args_list if c.args[0][0] == "wtype"], ["wtype", "wtype"])

    def test_regular_window_sudo_is_pointed_at_submit_sudo_password(self):
        with patch.object(actions.terminal, "load_config", return_value=SimpleNamespace(sudo_access_enabled=True)), \
             patch("omarchy_ai.execution.workbench.exists", return_value=False):
            result = actions.terminal_sudo({"name": "user@desktop:~"})
        self.assertFalse(result.ok)
        self.assertIn("submit_sudo_password", result.message)

    def test_missing_path_suggests_near_names(self):
        # 2026-09-24: 'Docker' asked for, the folder is 'docker'.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "docker").mkdir()
            (root / "minecraft_new").mkdir()
            config = SimpleNamespace(file_access_roots=[str(root)])
            with self.assertRaises(files.FileAccessError) as caught:
                files.list_files(str(root / "Docker"), config)
            self.assertIn("docker", str(caught.exception))
            with self.assertRaises(files.FileAccessError) as caught:
                files.list_files(str(root / "minecraft"), config)
            self.assertIn("minecraft_new", str(caught.exception))

    def test_the_newest_of_many_files_is_listed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for number in range(251):
                path = root / f"file-{number}"
                path.touch()
                # The order they are read in says nothing about their age.
                age = number * 37 % 251
                os.utime(path, (1_700_000_000 - age, 1_700_000_000 - age))
            listed = files.list_files(str(root), SimpleNamespace(file_access_roots=[str(root)]))
        newest = sorted(range(251), key=lambda number: number * 37 % 251)[:200]
        self.assertEqual([Path(e["path"]).name for e in listed], [f"file-{n}" for n in newest])

    def test_an_edit_keeps_windows_line_ends(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "settings.ini"
            target.write_bytes(b"a=1\r\nb=2\r\nc=3\r\n")
            config = SimpleNamespace(file_access_roots=[str(root)])
            files.edit_file(str(target), "a=1\nb=2", "a=1\nb=5\nx=9", config)
            self.assertEqual(target.read_bytes(), b"a=1\r\nb=5\r\nx=9\r\nc=3\r\n")

    def test_a_listing_is_newest_first_with_its_time(self):
        # 2026-11-05 22:29: the zip just sent from the phone was not told apart from older files.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, mtime in (("a_old.pdf", 1_000_000), ("z_new.zip", 3_000_000), ("m_mid.apk", 2_000_000)):
                (root / name).write_text("x")
                os.utime(root / name, (mtime, mtime))
            listed = files.list_files(str(root), SimpleNamespace(file_access_roots=[str(root)]))
        self.assertEqual([Path(e["path"]).name for e in listed], ["z_new.zip", "m_mid.apk", "a_old.pdf"])
        self.assertTrue(all(e["modified"] for e in listed))

    def test_assistant_terminal_gets_a_unique_stable_label(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            thread = MagicMock()
            with patch.object(tile_logs, "TILE_LOG_DIR", root), \
                 patch.object(tile_logs, "_clients", return_value=[]), \
                 patch.object(tile_logs.threading, "Thread", return_value=thread):
                initial, prefix, label = tile_logs.start_terminal_log()
                self.assertEqual(tile_logs.find_log(label), initial)
            self.assertTrue(initial.exists())
            self.assertEqual(prefix[:2], ["env", f"OMARCHY_AI_TERMINAL_TITLE={label}"])
            self.assertTrue(label.startswith("Omarchy AI "))
            with tile_logs._lock:
                tile_logs._aliases.pop(label.lower(), None)

    def test_read_write_and_root_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = SimpleNamespace(file_access_roots=[str(root)])
            saved = files.write_file(str(root / "notes" / "todo.txt"), "hello\nworld", config)
            self.assertEqual(files.read_file(str(saved), config, 2), "world")
            with self.assertRaises(files.FileAccessError):
                files.read_file("/etc/passwd", config)
            with self.assertRaises(files.FileAccessError):
                files.write_file(str(saved), "replace", config)

    def test_exact_edit_is_atomic_and_refuses_stale_or_ambiguous_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = SimpleNamespace(file_access_roots=[str(root)])
            target = root / "settings.conf"
            target.write_text("before\nkey=old\nafter\n")
            path, count = files.edit_file(str(target), "key=old", "key=new", config)
            self.assertEqual((path, count), (target, 1))
            self.assertEqual(target.read_text(), "before\nkey=new\nafter\n")
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)
            with self.assertRaisesRegex(files.FileAccessError, "found 0"):
                files.edit_file(str(target), "key=old", "bad", config)
            target.write_text("key=old\nkey=old\n")
            with self.assertRaisesRegex(files.FileAccessError, "found 2"):
                files.edit_file(str(target), "key=old", "bad", config)

    def test_privileged_edit_is_bounded_to_etc_and_requires_password(self):
        config = SimpleNamespace(file_access_roots=["/tmp"])
        with self.assertRaisesRegex(files.FileAccessError, "limited to files under /etc"):
            files.edit_file("/usr/share", "a", "b", config, privileged=True, sudo_password="x")

    def test_manual_terminal_context_is_discoverable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "pts_2.log"
            log.write_text(f"[2026-01-01T00:00:00] shell=bash pid={os.getpid()} cwd=/work/demo status=0 command=pytest\n")
            with patch.object(tile_logs, "TERMINAL_CONTEXT_DIR", root), \
                 patch.object(tile_logs, "_clients", return_value=[]):
                self.assertTrue(any("/work/demo" in item for item in tile_logs.list_tiles()))
                self.assertIn("pytest", tile_logs.read_log("demo"))

    def test_closed_assistant_transcript_is_removed_on_daemon_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            live = root / "live"
            history = root / "history"
            live.mkdir()
            transcript = live / "Omarchy_AI_1234abcd.log"
            transcript.write_text("installer finished successfully\n")
            with patch.object(tile_logs, "TILE_LOG_DIR", live), \
                 patch.object(tile_logs, "TERMINAL_HISTORY_DIR", history), \
                 patch.object(tile_logs, "_clients", return_value=[]):
                tile_logs.sweep_stale()
                self.assertFalse(transcript.exists())
                self.assertNotIn("installer finished successfully", tile_logs.read_log("Omarchy AI 1234abcd"))
                self.assertFalse(any("completed terminal" in item for item in tile_logs.list_tiles()))


if __name__ == "__main__":
    unittest.main()
