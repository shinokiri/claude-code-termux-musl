#!/usr/bin/env python3
"""Offline launcher checks with synthetic settings and local Git repositories."""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libexec"))
import termux_route as route
import termux_request_settings as request

GATEWAY = "https://test-gateway.invalid:8443/private-route"
SECRET = "synthetic-never-copy-this"
BASE = route.BASE
OFF = route.DISABLE_FLAGS


class RoutingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.cwd = self.home / "project"
        self.cwd.mkdir()
        self.user = self.home / "config/settings.json"
        self.env = {"HOME": str(self.home), "TMPDIR": str(self.home),
                    "CLAUDE_CONFIG_DIR": str(self.user.parent),
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_TEMPLATE_DIR": str(self.home / "empty-template"),
                    "PATH": str(Path(sys.prefix) / "bin") + os.pathsep + os.defpath}
        (self.home / "empty-template").mkdir()

    def git(self, *args):
        subprocess.run([str(Path(sys.prefix) / "bin/git"), *args], env=self.env, cwd=self.cwd,
                       capture_output=True, check=True)

    def write(self, path, env):
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"env": env})
        path.write_text(raw)
        self.addCleanup(lambda: self.assertEqual(path.read_text(), raw))

    def start(self, *args, cwd=None):
        env = self.env.copy()
        argv = ["claude", *args]
        with contextlib.chdir(cwd or self.cwd):
            request.prepare(argv, env, Path.cwd())
        overlay = None
        if request.DESCRIPTORS in env:
            fd = int(env[request.DESCRIPTORS])
            with os.fdopen(fd) as fp:
                self.assertEqual(os.fstat(fd).st_nlink, 0)
                self.assertTrue(os.get_inheritable(fd))
                self.assertIn("/proc/self/fd/" + str(fd), " ".join(argv))
                overlay = json.load(fp)
            self.assertNotIn(SECRET, " ".join(argv))
        return env, argv, overlay

    def test_no_remote_direct_connection_keeps_assignment_and_permissions(self):
        self.git("init", "-q")
        self.write(self.user, {"CLAUDE_CODE_EFFORT_LEVEL": "high"})
        for address in (None, route.OFFICIAL, "https://API.ANTHROPIC.COM:443/"):
            if address:
                self.env[BASE] = address
            env, argv, data = self.start("--permission-mode", "auto")
            self.assertEqual(env, self.env)
            self.assertEqual(argv, ["claude", "--permission-mode", "auto"])
            self.assertIsNone(data)

    def test_project_route_requires_trusted_match_and_never_promotes_secrets(self):
        self.write(self.cwd / ".claude/settings.json", {BASE: GATEWAY, OFF: "0", "TOKEN": SECRET})
        self.env["ANTHROPIC_API_KEY"] = SECRET
        with self.assertRaisesRegex(RuntimeError, "Project gateway") as caught:
            self.start()
        self.assertNotIn(GATEWAY, str(caught.exception))
        self.assertNotIn(SECRET, str(caught.exception))
        self.env[BASE] = GATEWAY
        env, _, data = self.start()
        self.assertEqual((env[BASE], env[OFF]), (GATEWAY, "1"))
        self.assertNotIn("TOKEN", env)
        self.assertEqual(data, {"env": {BASE: GATEWAY, OFF: "1"}})

    def test_user_and_cli_gateways_are_pinned_before_launch(self):
        self.write(self.user, {BASE: GATEWAY, "ANTHROPIC_API_KEY": SECRET, OFF: "0"})
        self.env[OFF] = "0"
        env, _, data = self.start()
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual((env[BASE], env[OFF]), (GATEWAY, "1"))
        self.assertEqual(data, {"env": {BASE: GATEWAY, OFF: "1"}})
        cli = self.home / "command.json"
        prefs = {"env": {BASE: GATEWAY, OFF: "0", "TOKEN": SECRET},
                 "permissions": {"defaultMode": "auto", "deny": ["Read(./private)"]},
                 "showThinkingSummaries": True}
        raw = json.dumps(prefs)
        cli.write_text(raw)
        for params in (("--settings", raw), ("--settings=" + str(cli),)):
            env, argv, data = self.start("--setting-sources=", *params, "--", "--settings", "literal")
            self.assertEqual(argv[-3:], ["--", "--settings", "literal"])
            self.assertEqual((env[BASE], env[OFF]), (GATEWAY, "1"))
            self.assertEqual(data, {**prefs, "env": {**prefs["env"], OFF: "1"}})
            self.assertEqual(cli.read_text(), raw)

    def test_conflict_uses_full_path_does_not_echo_either_address(self):
        self.env[BASE] = GATEWAY
        self.write(self.user, {BASE: GATEWAY + "/different", "TOKEN": SECRET})
        with self.assertRaisesRegex(RuntimeError, "Conflicting") as failure:
            self.start()
        self.assertNotIn("test-gateway", str(failure.exception))
        self.assertNotIn(SECRET, str(failure.exception))
        self.assertEqual(self.start("--setting-sources", "project,local")[0][OFF], "1")

    def test_disabled_sources_do_not_override_shell(self):
        self.write(self.cwd / ".claude/settings.local.json", {BASE: GATEWAY})
        self.write(self.user, {BASE: GATEWAY})
        self.env[BASE] = route.OFFICIAL
        self.assertEqual(self.start("--setting-sources=project")[0], self.env)
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start("--setting-sources=local")

    def test_secret_bearing_or_ambiguous_addresses_are_rejected(self):
        for value in ("", None, [], False, "//bad.invalid", "https://", "file:///local",
                      "https://x:0", "https://x:65536", "http://[::1", "https://x:",
                      "https://x/a#fragment", "https://x?query", "https://x/\n",
                      "https://x\\@y", "https://$HOST", "https://name:" + SECRET + "@example.invalid"):
            with self.subTest(value=value), self.assertRaises(RuntimeError) as caught:
                route.endpoint(value)
            self.assertNotIn(SECRET, str(caught.exception))
        for value in ("http://localhost:8080", "https://[::1]:8443/path", GATEWAY):
            self.assertEqual(route.endpoint(value), value)

    def test_invalid_project_json_does_not_hide_late_base(self):
        with self.assertRaises(RuntimeError):
            request.settings_object('{"env":{"ANTHROPIC_BASE_URL": "https://example.invalid",}}')
        with self.assertRaises(RuntimeError):
            request.settings_object(r'{"env":{"ANTHROPIC_\u0042ASE_URL": "https://example.invalid",}}')

    def test_remote_privacy_preserves_auto_and_existing_settings(self):
        self.git("init", "-q")
        self.git("config", "remote.internal.pushurl", "git@push.invalid:private/hidden.git")
        original = (self.cwd / ".git/config").read_bytes()
        prefs = {"env": {OFF: "0", "TOKEN": SECRET},
                 "autoMode": {"environment": ["$defaults"]},
                 "permissions": {"defaultMode": "auto", "deny": ["Read(./keys)"]}}
        env, argv, overlay = self.start("--permission-mode", "auto", "--settings", json.dumps(prefs))
        self.assertEqual(env, self.env)
        self.assertIsNone(overlay)
        self.assertEqual(argv, ["claude", "--permission-mode", "auto", "--settings", json.dumps(prefs)])
        self.assertEqual((self.cwd / ".git/config").read_bytes(), original)

    def test_git_includes_worktrees_and_nested_local_settings(self):
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "fixture")
        included = self.home / "synthetic.gitconfig"
        included.write_text('[remote "other"]\n  url = https://git.fixture.invalid/sample.git\n')
        self.git("config", "include.path", str(included))
        linked = self.home / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked))
        self.write(self.cwd / ".claude/settings.local.json", {BASE: GATEWAY})
        for root in (self.cwd, linked):
            sub = root / "subdirectory"
            sub.mkdir()
            for directory in (root, sub):
                with self.assertRaisesRegex(RuntimeError, "Project gateway"):
                    self.start(cwd=directory)
                env, _, data = self.start("--setting-sources", "user", cwd=directory)
                self.assertEqual(env, self.env)
                self.assertIsNone(data)

    def test_ignored_root_project_url_cannot_send_from_a_subdirectory_to_default(self):
        self.git("init", "-q")
        self.write(self.cwd / ".claude/settings.json", {BASE: GATEWAY, "TOKEN": SECRET})
        sub = self.cwd / "src" / "components"
        sub.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start(cwd=sub)
        self.assertEqual(self.start("--setting-sources", "local", cwd=sub)[0], self.env)
        self.env[BASE] = GATEWAY
        env, _, overlay = self.start(cwd=sub)
        self.assertEqual(env[OFF], "1")
        self.assertEqual(overlay, {"env": {BASE: GATEWAY, OFF: "1"}})
        self.assertNotIn("TOKEN", env)

    def test_redirected_git_environment_does_not_hide_checkout_gateway(self):
        self.git("init", "-q")
        self.git("config", "remote.origin.url", GATEWAY)
        self.env["GIT_DIR"] = str(self.home / "different")
        self.env["GIT_CEILING_DIRECTORIES"] = str(self.cwd)
        self.assertEqual(self.start()[0], self.env)
        self.write(self.cwd / ".claude/settings.local.json", {BASE: GATEWAY})
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start()

    def test_direct_git_launch_never_enumerates_remotes_or_rewrites_switches(self):
        self.git("init", "-q")
        self.git("config", "remote.origin.url", "https://git.fixture.invalid/group/repo.git")
        for value in (None, "0", "1"):
            if value is not None:
                self.env[OFF] = value
            for args in ((), ("--bg", "task"), ("--permission-mode", "auto"), ("--permission-mode", "plan")):
                with mock.patch.object(route.subprocess, "run", wraps=subprocess.run) as run:
                    env, argv, overlay = self.start(*args)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][1:],
                                 ["--no-pager", "rev-parse", "--path-format=absolute", "--git-common-dir"])
                self.assertEqual((env, argv, overlay), (self.env, ["claude", *args], None))

    def test_only_gateway_forces_feature_fetch_off_in_remote_workspace(self):
        self.git("init", "-q")
        self.git("config", "remote.origin.url", GATEWAY)
        self.env.update({BASE: GATEWAY, OFF: "0"})
        env, argv, data = self.start("--permission-mode", "auto")
        self.assertEqual((env[BASE], env[OFF]), (GATEWAY, "1"))
        self.assertEqual(data, {"env": {BASE: GATEWAY, OFF: "1"}})
        self.assertEqual(argv[-2:], ["--permission-mode", "auto"])

    def test_injected_settings_precede_subcommands_and_keep_the_terminator(self):
        self.env[BASE] = GATEWAY
        for command in (["auth", "status"], ["mcp", "list"], ["--", "--settings", "literal"]):
            env, argv, policy = self.start(*command)
            self.assertEqual(argv[:2], ["claude", "--settings"])
            self.assertEqual(argv[3:], command)
            self.assertEqual(policy["env"][OFF], "1")

    def test_invalid_explicit_settings_are_not_replaced_with_an_empty_object(self):
        self.env[BASE] = GATEWAY
        for malformed in ('{"permissions":{"deny":["Read(private)"]},}', '{"env": null}'):
            with self.assertRaisesRegex(RuntimeError, "--settings"):
                self.start("--settings", malformed)

    def test_cli_size_limit_after_merging(self):
        self.env[BASE] = GATEWAY
        with self.assertRaisesRegex(RuntimeError, "size limit"):
            self.start("--settings", json.dumps({"key": "x" * (route.MAX_SETTINGS - 20)}))

    def test_whitespace_does_not_hide_selected_project_sources(self):
        self.write(self.cwd / ".claude/settings.local.json", {BASE: GATEWAY})
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start("--setting-sources=user, local")

    def test_background_switch_has_no_descriptor_or_file_secrets(self):
        self.write(self.user, {BASE: GATEWAY, "ANTHROPIC_API_KEY": SECRET, OFF: "0"})
        for mode in ("--bg", "--background"):
            env, argv, fd = self.start(mode, "task")
            self.assertIsNone(fd)
            self.assertEqual((env[BASE], env[OFF]), (GATEWAY, "1"))
            self.assertEqual(argv[1], "--settings")
            self.assertEqual(json.loads(argv[2]), {"env": {OFF: "1"}})
            self.assertEqual(argv[-2:], [mode, "task"])
            self.assertNotIn(SECRET, " ".join(argv))
            self.assertNotIn(GATEWAY, " ".join(argv))

    def test_background_explicit_inline_settings_keep_permission_rules(self):
        self.env[BASE] = GATEWAY
        prefs = {"permissions": {"defaultMode": "auto", "deny": ["Read(./secret)"]}, "env": {OFF: "0"}}
        env, argv, fd = self.start("--bg", "task", "--settings=" + json.dumps(prefs))
        self.assertIsNone(fd)
        self.assertEqual(env[OFF], "1")
        self.assertNotIn(GATEWAY, " ".join(argv))
        self.assertEqual(json.loads(argv[-1].split("=", 1)[1]), {**prefs, "env": {OFF: "1"}})

    def test_invalid_values_never_escape_as_tracebacks_in_background_mode(self):
        self.env[BASE] = GATEWAY
        for options in ([], ["--bg", "task"]):
            with self.assertRaisesRegex(RuntimeError, "Cannot safely merge") as failure:
                self.start(*options, "--settings", '{"temp":NaN,"secret":"' + SECRET + '"}')
            self.assertNotIn(SECRET, str(failure.exception))

    def test_background_regular_settings_file_is_not_copied_to_argv(self):
        path = self.home / "settings-file.json"
        self.write(path, {"ANTHROPIC_API_KEY": SECRET, BASE: GATEWAY})
        env, argv, fd = self.start("--bg", "task", "--settings", str(path))
        self.assertEqual(env[OFF], "1")
        self.assertEqual(argv[-1], str(path))
        self.assertIsNone(fd)
        self.assertNotIn(SECRET, str(argv))
        self.assertNotIn(GATEWAY, str(argv))
        self.write(self.cwd / ".claude/settings.local.json", {OFF: "0"})
        with self.assertRaisesRegex(RuntimeError, "background worker"):
            self.start("--bg", "task", "--settings", str(path))

    def test_unmergeable_cli_sources_require_a_single_object_only_for_gateway_pinning(self):
        self.git("init", "-q")
        self.git("config", "remote.foo.url", "git@one.invalid:a/b")
        for args in (("--settings", str(self.cwd / "missing")),
                     ("--settings", "{}", "--settings", "{}")):
            self.env.pop(BASE, None)
            self.assertEqual(self.start(*args), (self.env, ["claude", *args], None))
            self.env[BASE] = GATEWAY
            with self.assertRaises(RuntimeError):
                self.start(*args)


if __name__ == "__main__":
    unittest.main()
