"""Foreground startup contracts. Use synthetic homes and capture the final exec."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

LIB = Path(__file__).resolve().parents[1] / "libexec"
sys.path.insert(0, str(LIB))
import termux_launch as launch
import termux_manage as manage
import termux_proxy as proxy
import termux_request_settings as requests


class LaunchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.config = self.home / ".claude"
        work = self.home / "project"
        work.mkdir()
        self.enterContext(contextlib.chdir(work))
        self.root = self.home / "runtime"
        self.config.mkdir()
        self.root.mkdir()
        self.manifest = {"config_dir": str(self.config), "data_dir": str(self.home)}
        (self.home / "installation.json").write_text(json.dumps(self.manifest))
        (self.root / "runtime.json").write_text('{"privacy_mode":"optional-off"}')
        for name in ("claude", "libtermux-musl-compat.so", "libtermux-bionic-exec.so"):
            (self.root / name).touch(mode=0o700)
        self.enterContext(patch.object(launch, "APP", self.home))
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "TZ": "UTC",
                                                  "CLAUDE_TERMUX_AUTO_UPDATE": "0"}, clear=True))
        self.execute = self.enterContext(patch.object(os, "execve"))
        self.legacy = self.enterContext(patch.object(manage, "migrate_legacy_settings"))

    def start(self, *args):
        with patch.object(sys, "argv", ["claude", *args]):
            launch.main()
        return self.execute.call_args.args[2]

    def test_default_profile_reads_settings_once_without_loading_management(self):
        settings = self.config / "settings.json"
        settings.write_text('{"theme":"dark"}')
        with patch.dict(sys.modules, {"termux_manage": None, "termux_update": None, "termux_proxy": None}), \
                patch.object(requests, "read_settings", wraps=requests.read_settings) as reads:
            env = self.start("-p", "hello")
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.config))
            self.assertEqual(sum(call.args[0] == settings for call in reads.call_args_list), 1)
            reads.reset_mock()
            self.start("--version")
            self.start("--help")
            self.start("--setting-sources", "")
            reads.assert_not_called()
        self.legacy.assert_not_called()

    def test_only_legacy_forward_switch_repairs_the_registered_profile(self):
        self.start("--version")
        self.legacy.assert_not_called()
        old = self.home / "previous/runtime"
        old.mkdir(parents=True)
        (old / "claude-dispatch").touch()
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude-work")}):
            env = self.start("--setting-sources", "")
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-work"))
        self.legacy.assert_not_called()
        self.start("-p", "hello")
        self.legacy.assert_called_once_with(self.config, self.home)

    def test_remove_inherited_proxy_preserve_user_proxy(self):
        office = "https://proxy.test.invalid"
        legacy = "http://127.0.0.1:1"
        env = {"CLAUDE_TERMUX_MANAGED_PROXY": legacy, "HTTP_PROXY": legacy, "https_proxy": office}
        self.assertTrue(launch.external_proxy(env))
        self.assertEqual(env, {"https_proxy": office, "CLAUDE_CODE_PROXY_RESOLVES_HOSTS": "1"})
        env = {"CLAUDE_TERMUX_MANAGED_PROXY": legacy, "HTTP_PROXY": legacy,
               "CLAUDE_CODE_PROXY_RESOLVES_HOSTS": "1"}
        self.assertFalse(launch.external_proxy(env))
        self.assertFalse(env)
        env = {"ALL_PROXY": office}
        self.assertTrue(launch.external_proxy(env))
        self.assertEqual(env["HTTPS_PROXY"], office)
        with self.assertRaises(RuntimeError):
            launch.external_proxy({"ALL_PROXY": "socks5://localhost:9150"})

    def test_diagnostic_only_and_proxy_cleanup_on_failed_exec(self):
        (self.root / "proxy-token").write_text("fixture-token")
        process = Mock(stdout=io.StringIO("8192\n"))
        process.stdin.fileno.return_value = 63
        self.execute.side_effect = OSError("exec failed")
        with patch.object(proxy, "ensure_proxy", return_value=self.home / "proxy"), \
                patch.object(subprocess, "Popen", return_value=process) as spawn, \
                patch.object(proxy.select, "select", return_value=([process.stdout], [], [])), \
                patch.object(os, "set_inheritable") as inherit:
            with self.assertRaises(OSError):
                self.start("--version")
            spawn.assert_not_called()
            with patch.dict(os.environ, {"CLAUDE_TERMUX_DNS_MODE": "http-proxy"}):
                with self.assertRaises(OSError):
                    self.start("--version")
            spawn.assert_called_once()
            env = self.execute.call_args.args[2]
            self.assertEqual(env["HTTP_PROXY"], env["CLAUDE_TERMUX_MANAGED_PROXY"])
            self.assertEqual(env["CLAUDE_CODE_PROXY_RESOLVES_HOSTS"], "1")
            inherit.assert_called_once_with(63, True)
            process.stdin.close.assert_called_once()
            process.wait.assert_called_once_with(timeout=3)


if __name__ == "__main__":
    unittest.main()
