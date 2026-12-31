#!/usr/bin/env python3
"""Check release switching, unrelated commands and existing user settings."""
import json
import fcntl
from contextlib import ExitStack
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libexec"))
import termux_manage as manage
import termux_storage as storage


class ManagedInstallTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        (self.data / "releases").mkdir()

    def release(self, name):
        release = self.data / "releases" / name
        release.mkdir()
        manage.atomic_json(release / "installation.json", {"data_dir": str(self.data)})
        return release

    def test_config_dir_for_fresh_and_existing_installations(self):
        home = self.data / "home"
        env = {"HOME": str(home), "XDG_CONFIG_HOME": str(self.data / "xdg")}
        with patch.dict("os.environ", env, clear=True), patch.object(manage, "APP", self.data):
            self.assertIsNone(manage.defaults()["config_dir"])
            self.assertEqual(manage.config_directory(None, None), home / ".claude")
            current = self.release("current")
            legacy = home / ".config/claude-termux/claude"
            manage.atomic_json(current / "installation.json", {"config_dir": str(legacy)})
            self.assertEqual(manage.config_directory(None, current), legacy)
            explicit = home / ".claude-work"
            with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(explicit)}):
                selected = Path(manage.defaults()["config_dir"])
                self.assertEqual(manage.config_directory(selected, None), explicit)
                self.assertEqual(manage.config_directory(explicit, current), explicit)
                with patch.object(manage, "APP", current):
                    self.assertEqual(manage.defaults()["config_dir"], str(legacy))

    def test_rejected_tools_keep_current_and_previous(self):
        old, current, candidate = [self.release(name) for name in ("old", "current", "candidate")]
        manage.atomic_link(self.data / "current", current.relative_to(self.data))
        manage.atomic_link(self.data / "previous", old.relative_to(self.data))
        def reject(_):
            raise RuntimeError("Bash tool failed")
        with self.assertRaisesRegex(RuntimeError, "Bash"):
            manage.promote(self.data, candidate, validator=reject)
        self.assertEqual(manage.release_at(self.data, "current"), current)
        self.assertEqual(manage.release_at(self.data, "previous"), old)

    def test_promotion_switches_whole_release_and_retains_previous(self):
        first, second = self.release("first"), self.release("second")
        for release in (first, second):
            (release / "adapter.py").write_text(release.name)
            (release / "claude").write_text(release.name)
        manage.promote(self.data, first, validator=lambda _: None)
        manage.promote(self.data, second, validator=lambda _: None)
        for name in ("adapter.py", "claude"):
            self.assertEqual((self.data / "current" / name).read_text(), "second")
            self.assertEqual((self.data / "previous" / name).read_text(), "first")

    def test_entry_releases_manager_and_install_locks_before_cleanup(self):
        old, current = self.release("old"), self.release("current")
        for release in (old, current):
            (release / "runtime").mkdir()
            manage.atomic_json(release / "runtime/runtime.json", {"root": str(release / "runtime"), "release_lease": 1})
            (release / "runtime/release.lease").touch()
        manage.atomic_link(self.data / "current", current.relative_to(self.data))
        manage.atomic_link(self.data / "previous", old.relative_to(self.data))

        def command():
            with (self.data / "install.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(storage.collect(self.data, True)["removed"], [])
            return self.data

        def cleanup(args, **kwargs):
            self.assertEqual(args[1:3], [str(self.data / "current/bin/claude-termux-manage"), "_gc"])
            with (self.data / "install.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(storage.collect(self.data, True)["removed"], ["old"])
            return subprocess.CompletedProcess(args, 0)

        with patch.object(manage, "APP", old), patch.object(manage, "main", side_effect=command), patch.object(manage.subprocess, "run", side_effect=cleanup):
            manage.entry()
        self.assertFalse(old.exists())
        self.assertTrue(current.exists())

    def test_outside_release_link_is_rejected(self):
        (self.data / "current").symlink_to(self.data.parent)
        with self.assertRaisesRegex(RuntimeError, "outside"):
            manage.release_at(self.data, "current")

    def test_unrelated_command_is_not_replaced(self):
        commands = self.data / "bin"
        commands.mkdir()
        (commands / "claude").write_text("existing user executable")
        with self.assertRaisesRegex(RuntimeError, "another installation"):
            manage.check_links(self.data, commands)
        self.assertEqual((commands / "claude").read_text(), "existing user executable")

    def test_existing_settings_preserved_and_wrapper_conflict_rejected(self):
        config = self.data / "config"
        config.mkdir()
        original = {"model": "sonnet", "env": {"MY_SETTING": "keep"}, "permissions": {"allow": ["Read"]}}
        manage.atomic_json(config / "settings.json", original)
        with patch.dict("os.environ", {}, clear=True):
            settings = manage.check_settings(config, self.data)
            settings["env"]["CLAUDE_CODE_PROCESS_WRAPPER"] = manage.wrapper_value(self.data)
            manage.atomic_json(config / "settings.json", settings)
            checked = manage.check_settings(config, self.data)
            self.assertEqual(checked["permissions"], original["permissions"])
            self.assertEqual(checked["env"]["MY_SETTING"], "keep")
            settings["processWrapper"] = "/a/corporate/wrapper"
            manage.atomic_json(config / "settings.json", settings)
            with self.assertRaisesRegex(RuntimeError, "existing Claude process wrapper"):
                manage.check_settings(config, self.data, native=False)

    def test_native_migration_and_rollback_preserve_privacy_and_custom_settings(self):
        original = {"env": {"CLAUDE_CODE_PROCESS_WRAPPER": manage.wrapper_value(self.data),
                            "DISABLE_ERROR_REPORTING": "1", "DISABLE_FEEDBACK_COMMAND": "1",
                            "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1"}, "model": "sonnet"}
        native = manage.execution_settings(original, self.data, native=True)
        self.assertNotIn("CLAUDE_CODE_PROCESS_WRAPPER", native["env"])
        self.assertNotIn("DISABLE_TELEMETRY", native["env"])
        self.assertEqual(manage.execution_settings(native, self.data, native=False), original)
        custom = {"env": {"CLAUDE_CODE_PROCESS_WRAPPER": "/custom/wrapper"}, "processWrapper": "/another/wrapper"}
        self.assertEqual(manage.execution_settings(custom, self.data, native=True), custom)

    def test_failed_switch_restores_configuration_and_both_pointers(self):
        old, current, candidate = [self.release(name) for name in ("old", "current", "candidate")]
        manage.atomic_link(self.data / "current", current.relative_to(self.data))
        manage.atomic_link(self.data / "previous", old.relative_to(self.data))
        config = self.data / "config"
        original = {"env": {"CLAUDE_CODE_PROCESS_WRAPPER": manage.wrapper_value(self.data), "DISABLE_ERROR_REPORTING": "1"}}
        config.mkdir()
        original_bytes = json.dumps(original, separators=(",", ":")).encode()
        (config / "settings.json").write_bytes(original_bytes)
        real_link = manage.atomic_link
        def fail_current(path, target):
            if path.name == "current":
                raise OSError("simulated switch failure")
            real_link(path, target)
        with patch.object(manage, "validate_release"), patch.object(manage, "atomic_link", side_effect=fail_current):
            with self.assertRaisesRegex(OSError, "switch failure"):
                manage.promote_with_settings(self.data, candidate, config, native=True)
        self.assertEqual((config / "settings.json").read_bytes(), original_bytes)
        self.assertEqual(manage.release_at(self.data, "current"), current)
        self.assertEqual(manage.release_at(self.data, "previous"), old)

    def test_legacy_manager_forward_switch_configuration_is_repaired(self):
        config = self.data / "config"
        original = {"env": {"CLAUDE_CODE_PROCESS_WRAPPER": manage.wrapper_value(self.data), "DISABLE_ERROR_REPORTING": "1"}}
        manage.atomic_json(config / "settings.json", original)
        manage.migrate_legacy_settings(config, self.data)
        self.assertEqual(manage.read_json(config / "settings.json"), {"env": {"DISABLE_ERROR_REPORTING": "1"}})

    def test_native_update_preserves_unmodified_settings_file_and_link(self):
        candidate = self.release("candidate")
        target = self.data / "dotfile"
        target.write_bytes(b'{ "language": "chinese" }')
        path = self.data / "settings.json"
        path.symlink_to(target)
        before = target.stat()
        with patch.object(manage, "validate_release"):
            manage.promote_with_settings(self.data, candidate, self.data, native=True)
        self.assertEqual(path.readlink(), target)
        self.assertEqual(target.read_bytes(), b'{ "language": "chinese" }')
        self.assertEqual((target.stat().st_ino, target.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_migration_uses_edits_made_during_integrity_check(self):
        candidate = self.release("candidate")
        original = {"env": {"CLAUDE_CODE_PROCESS_WRAPPER": manage.wrapper_value(self.data)}}
        target = self.data / "dotfile"
        manage.atomic_json(target, original)
        path = self.data / "settings.json"
        path.symlink_to(target)
        def editor_save(_):
            manage.atomic_json(target, {**original, "showThinkingSummaries": True})
        with patch.object(manage, "validate_release", side_effect=editor_save):
            manage.promote_with_settings(self.data, candidate, self.data, native=True)
        self.assertEqual(path.readlink(), target)
        self.assertEqual(manage.read_json(target), {"env": {}, "showThinkingSummaries": True})

    def test_migration_detects_edit_during_staged_write(self):
        candidate = self.release("candidate")
        path = self.data / "settings.json"
        manage.atomic_json(path, {"processWrapper": manage.wrapper_value(self.data)})
        edit = b'{"processWrapper":"custom"}'
        with patch.object(manage, "validate_release"), patch.object(manage.os, "fsync", side_effect=lambda _: path.write_bytes(edit)):
            with self.assertRaisesRegex(RuntimeError, "settings changed"):
                manage.promote_with_settings(self.data, candidate, self.data, native=True)
        self.assertEqual(path.read_bytes(), edit)
        self.assertFalse((self.data / "current").is_symlink())

    def test_failed_promotion_preserves_intervening_formatting_edit(self):
        candidate = self.release("candidate")
        path = self.data / "settings.json"
        manage.atomic_json(path, {"processWrapper": manage.wrapper_value(self.data), "theme": "light"})
        edit = b'{ "theme": "light" }'
        def failed_switch(*args, **kwargs):
            path.write_bytes(edit)
            raise OSError("switch failed")
        with patch.object(manage, "validate_release"), patch.object(manage, "promote", side_effect=failed_switch):
            with self.assertRaisesRegex(OSError, "switch failed"):
                manage.promote_with_settings(self.data, candidate, self.data, native=True)
        self.assertEqual(path.read_bytes(), edit)

    def test_install_rechecks_command_ownership_before_promotion(self):
        current = self.release("old")
        config, commands = self.data / "config", self.data / "bin"
        config.mkdir()
        commands.mkdir()
        manage.atomic_json(current / "installation.json", {"data_dir": str(self.data), "bin_dir": str(commands), "config_dir": str(config)})
        manage.atomic_link(self.data / "current", current.relative_to(self.data))
        settings = config / "settings.json"
        settings.write_bytes(b'{"effortLevel":"high"}')
        occupied = commands / "claude-termux-manage"
        with ExitStack() as stack:
            for name in ("check_requirements", "snapshot", "preparer", "seal", "validate_release"):
                stack.enter_context(patch.object(manage, name))
            stack.enter_context(patch.object(manage.shutil, "disk_usage")).return_value.free = 2**30
            stack.enter_context(patch.object(manage, "accept", side_effect=lambda _: occupied.write_text("user command")))
            with self.assertRaisesRegex(RuntimeError, "another installation"):
                manage.install(self.data, config, commands, "2.1.330")
        self.assertEqual(occupied.read_text(), "user command")
        self.assertFalse((commands / "claude").is_symlink())
        self.assertEqual(manage.release_at(self.data, "current"), current)
        self.assertEqual(list((self.data / "releases").iterdir()), [current])
        self.assertEqual(settings.read_bytes(), b'{"effortLevel":"high"}')

    def test_checksum_change_is_detected_before_rollback(self):
        release = self.release("candidate")
        runtime = release / "runtime"
        runtime.mkdir()
        (runtime / "claude").write_bytes(b"accepted binary")
        manage.atomic_json(runtime / "runtime.json", {"version": "1.0.0", "root": str(runtime)})
        manage.seal(release)
        (runtime / "claude").write_bytes(b"corrupted binary")
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            manage.validate_release(release)

    def test_refreshing_acceptance_reports_keeps_release_integrity(self):
        release = self.release("candidate")
        runtime = release / "runtime"
        runtime.mkdir()
        (runtime / "claude").write_bytes(b"accepted binary")
        manage.atomic_json(runtime / "runtime.json", {"version": "1.0.0", "root": str(runtime)})
        manage.atomic_json(release / "acceptance.json", {"run": 1})
        manage.atomic_json(release / "tests/tools.json", {"input": 1})
        manage.seal(release)
        manage.atomic_json(release / "acceptance.json", {"run": 2})
        self.assertEqual(manage.validate_release(release)["version"], "1.0.0")
        # A fixture with a former report name is still a sealed input.
        manage.atomic_json(release / "tests/tools.json", {"input": 2})
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            manage.validate_release(release)

    def test_checks_keep_only_a_complete_aggregate(self):
        release = self.release("candidate")
        runtime = release / "runtime"
        checks = [("tools", "device-smoke.py", [], runtime),
                  ("privacy_project", "privacy-dataflow.py", ["--project-check"], runtime)]
        boundary = {"ready": True, "all_descendants_reaped": True}
        temporary = []

        def run(command, **kwargs):
            path = Path(command[command.index("--report") + 1])
            self.assertFalse(path.is_relative_to(release))
            self.assertFalse(path.exists())
            temporary.append(path.parent)
            manage.atomic_json(path, {"tested": path.stem})
            result = subprocess.CompletedProcess(command, 0, "", "")
            result.fixture = boundary
            return result

        with patch.object(manage, "fixture_runner") as runner, patch("builtins.print"):
            runner.return_value.run.side_effect = run
            manage.run_checks(release, {"version": "1.0.0"}, checks)
        self.assertEqual({p.name for p in release.iterdir()}, {"acceptance.json", "installation.json"})
        self.assertEqual(manage.read_json(release / "acceptance.json")["checks"],
                         {name: {"tested": name, "fixture": boundary} for name, *_ in checks})
        self.assertEqual(len(temporary), 2)
        self.assertFalse(any(p.exists() for p in temporary))

    def test_failed_recheck_cannot_reuse_or_publish_partial_reports(self):
        release = self.release("candidate")
        report = release / "acceptance.json"
        manage.atomic_json(report, {"last": "complete"})
        legacy = release / "tools.json"
        manage.atomic_json(legacy, {"old": True})
        checks = [(name, "device-smoke.py", [], release / "runtime") for name in ("tools", "background_tools")]
        for failure in ("rejected", "missing", "incomplete"):
            temporary = []

            def run(command, **kwargs):
                output = Path(command[command.index("--report") + 1])
                temporary.append(output.parent)
                last = len(temporary) == 2
                if not last or failure != "missing":
                    manage.atomic_json(output, {"tested": True})
                result = subprocess.CompletedProcess(command, int(last and failure == "rejected"), "", "")
                result.fixture = {"ready": True, "all_descendants_reaped": not (last and failure == "incomplete")}
                return result

            with self.subTest(failure=failure), patch.object(manage, "fixture_runner") as runner, patch("builtins.print"):
                runner.return_value.run.side_effect = run
                with self.assertRaises(FileNotFoundError if failure == "missing" else RuntimeError):
                    manage.run_checks(release, {"version": "1.0.0"}, checks)
                self.assertEqual(len(temporary), 2)
                self.assertFalse(any(p.exists() for p in temporary))
                self.assertEqual(manage.read_json(report), {"last": "complete"})
                self.assertEqual(manage.read_json(legacy), {"old": True})

    def test_native_library_checksums_are_checked(self):
        for index, name in enumerate(("libtermux-musl-dns.so", "libtermux-musl-compat.so", "libtermux-bionic-exec.so")):
            with self.subTest(library=name):
                release = self.release("native-" + str(index))
                runtime = release / "runtime"
                runtime.mkdir()
                (runtime / "claude").write_bytes(b"accepted binary")
                library = runtime / name
                library.write_bytes(b"accepted native library")
                manage.atomic_json(runtime / "runtime.json", {"version": "1.0.0", "root": str(runtime)})
                manage.seal(release)
                library.write_bytes(b"corrupted library")
                with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                    manage.validate_release(release)


if __name__ == "__main__":
    unittest.main()
