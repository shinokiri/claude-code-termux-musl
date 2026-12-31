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

    def test_one_gateway_launch_does_not_change_the_next_subscription_launch(self):
        self.git("init", "-q")
        self.git("config", "remote.origin.url", "https://git.fixture.invalid/group/repo.git")
        self.write(self.user, {"CLAUDE_CODE_EFFORT_LEVEL": "high"})
        login = self.user.parent / ".credentials.json"
        original = json.dumps({"claudeAiOauth": {"accessToken": SECRET}})
        login.write_text(original)
        # A separate opt-in profile must have no effect on the normal launcher.
        subscription = self.env
        vendor = self.home / "vendor"
        self.write(vendor / "settings.json", {BASE: GATEWAY})
        self.env = dict(subscription, CLAUDE_CONFIG_DIR=str(vendor), ANTHROPIC_AUTH_TOKEN="fixture-key")
        temporary, _, overlay = self.start()
        self.assertEqual(temporary[OFF], "1")
        self.assertEqual(overlay, {"env": {BASE: GATEWAY, OFF: "1"}})
        self.env = subscription
        for args in ((), ("--permission-mode", "auto"), ("remote-control", "--help")):
            self.assertEqual(self.start(*args), (subscription, ["claude", *args], None))
        self.assertEqual(login.read_text(), original)
        self.assertFalse((vendor / ".credentials.json").exists())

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

    def test_gateway_aliases_compare_only_preserving_the_trusted_spelling(self):
        for original, equivalent in (
                ("https://Edge.INVALID:443/api", "https://edge.invalid/api"),
                ("http://edge.invalid:80", "HTTP://EDGE.invalid/"),
                ("https://[2001:DB8::1]:443/v1", "https://[2001:db8::1]/v1"),
                ("https://EDGE.invalid:8443/a%2Fb", "https://edge.invalid:8443/a%2Fb")):
            with self.subTest(original=original):
                match = {BASE: equivalent, "TOKEN": SECRET}
                policy = route.gateway_policy({BASE: original}, [match], [match])
                self.assertEqual(policy, {BASE: original, OFF: "1"})
                self.assertEqual(route.gateway_policy({}, [{BASE: original}], [match]), policy)
                with self.assertRaisesRegex(RuntimeError, "Project gateway"):
                    route.gateway_policy({}, [], [match])

    def test_similar_gateways_remain_distinct(self):
        base = "https://example.invalid/v1"
        for other in ("http://example.invalid/v1", "https://example.invalid:80/v1",
                      "https://example.invalid/v1/", "https://example.invalid/V1",
                      "https://example.invalid/%761", "https://example.invalid/a/../v1",
                      "https://example.invalid./v1", "https://example.invalid:444/v1"):
            with self.subTest(other=other):
                with self.assertRaisesRegex(RuntimeError, "Conflicting"):
                    route.gateway_policy({BASE: base}, [{BASE: other}], [])
                with self.assertRaisesRegex(RuntimeError, "Project gateway"):
                    route.gateway_policy({BASE: base}, [], [{BASE: other}])

    def test_aliases_in_selected_settings_keep_cli_secrets_private(self):
        self.env[BASE] = "https://Gateway.invalid:443/tenant"
        self.write(self.cwd / ".claude/settings.json", {BASE: "https://gateway.INVALID/tenant"})
        self.write(self.user, {BASE: "https://gateway.invalid/tenant"})
        cli = self.home / "settings.json"
        self.write(cli, {BASE: "https://gateway.INVALID:443/tenant", "TOKEN": SECRET})
        env, _, data = self.start("--settings", str(cli))
        self.assertEqual(env[BASE], self.env[BASE])
        self.assertEqual(data["env"], {BASE: self.env[BASE], OFF: "1", "TOKEN": SECRET})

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

    def test_ordinary_checkout_never_spawns_git_or_rewrites_switches(self):
        self.git("init", "-q")
        self.git("config", "remote.origin.url", "https://git.fixture.invalid/group/repo.git")
        for value in (None, "0", "1"):
            if value is not None:
                self.env[OFF] = value
            for args in ((), ("--bg", "task"), ("--permission-mode", "auto"), ("--permission-mode", "plan")):
                with mock.patch.object(route.subprocess, "run", wraps=subprocess.run) as run:
                    env, argv, overlay = self.start(*args)
                run.assert_not_called()
                self.assertEqual((env, argv, overlay), (self.env, ["claude", *args], None))

    def test_not_a_settings_directory_does_not_hide_root_settings(self):
        self.git("init", "-q")
        sub = self.cwd / "sub"
        sub.mkdir()
        (sub / ".claude").write_text("ordinary project file")
        self.assertEqual(self.start(cwd=sub), (self.env, ["claude"], None))
        self.write(self.cwd / ".claude/settings.json", {BASE: GATEWAY})
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start(cwd=sub)

    def test_stale_gitfile_keeps_inner_and_outer_settings_checks(self):
        self.git("init", "-q")
        copy = self.cwd / "copy"
        sub = copy / "nested"
        sub.mkdir(parents=True)
        (copy / ".git").write_text("gitdir: ../removed-worktree\r\n")
        self.assertEqual(self.start(cwd=sub), (self.env, ["claude"], None))
        self.write(copy / ".claude/settings.local.json", {BASE: GATEWAY})
        self.write(self.cwd / ".claude/settings.json", {BASE: GATEWAY})
        for scope in ("project", "local"):
            with self.assertRaisesRegex(RuntimeError, "Project gateway"):
                self.start("--setting-sources=" + scope, cwd=sub)

    def test_empty_git_directory_does_not_hide_enclosing_settings(self):
        self.git("init", "-q")
        sub = self.cwd / "copy"
        (sub / ".git").mkdir(parents=True)
        self.assertEqual(self.start(cwd=sub), (self.env, ["claude"], None))
        self.write(self.cwd / ".claude/settings.json", {BASE: GATEWAY})
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start(cwd=sub)
        (sub / ".git/HEAD").write_text("ref: refs/heads/main\n")
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start(cwd=sub)

    def test_pruned_link_preserves_main_checkout_conflict_detection(self):
        self.git("init", "-q")
        self.write(self.cwd / ".claude/settings.json", {BASE: GATEWAY})
        copy = self.home / "detached copy"
        copy.mkdir()
        (copy / ".git").write_text("gitdir: ../project/.git/worktrees/pruned\n")
        with self.assertRaisesRegex(RuntimeError, "Project gateway"):
            self.start(cwd=copy)
        self.env[BASE] = GATEWAY
        with mock.patch.object(route.subprocess, "run", side_effect=AssertionError):
            self.assertEqual(self.start(cwd=copy)[0][OFF], "1")

    def test_git_fifo_is_never_opened_as_a_gitfile(self):
        os.mkfifo(self.cwd / ".git")
        with mock.patch.object(route.subprocess, "run", side_effect=AssertionError):
            with self.assertRaisesRegex(RuntimeError, "Unexpected .git file type"):
                self.start()

    def test_malformed_gitfile_is_not_treated_as_a_pruned_worktree(self):
        for content in (b"gitdir: \n", b"gitdir: fake\x00path", b"gitdir: a\nb", b"gitdir: " + b"a" * 4096):
            with self.subTest(content=content[:20]):
                (self.cwd / ".git").write_bytes(content)
                with self.assertRaisesRegex(RuntimeError, "Cannot resolve"):
                    self.start()

    def test_unknown_existing_git_target_still_stops_without_echoing_path(self):
        (self.home / SECRET).mkdir()
        (self.cwd / ".git").write_text("gitdir: ../" + SECRET + "\n")
        with self.assertRaisesRegex(RuntimeError, "Cannot resolve") as error:
            self.start()
        self.assertNotIn(SECRET, str(error.exception))

    def test_linked_worktree_runs_only_git_common_dir_and_handles_timeout(self):
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "fixture")
        linked = self.home / "linked worktree"
        self.git("worktree", "add", "-q", "--detach", str(linked))
        with mock.patch.object(route.subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(self.start(cwd=linked), (self.env, ["claude"], None))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:],
                         ["--no-pager", "rev-parse", "--path-format=absolute", "--git-common-dir"])
        with mock.patch.object(route.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 4)):
            with self.assertRaisesRegex(RuntimeError, "Cannot inspect"):
                self.start(cwd=linked)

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

    def test_remote_control_owns_its_settings_option(self):
        self.env[BASE] = GATEWAY
        for verb in ("remote-control", "rc"):
            env, argv, policy = self.start(verb, "--help")
            self.assertEqual(argv[:3], ["claude", verb, "--settings"])
            self.assertEqual(argv[4:], ["--help"])
            self.assertEqual(policy, {"env": {BASE: GATEWAY, OFF: "1"}})
            self.assertNotIn(GATEWAY, " ".join(argv))
            self.assertEqual(env[OFF], "1")
        _, argv, _ = self.start("-p", "rc")
        self.assertEqual(argv[:2], ["claude", "--settings"])
        self.assertEqual(argv[3:], ["-p", "rc"])

    def test_permission_mode_and_server_preferences_survive_gateway_routing(self):
        key = "CLAUDE_CODE_AUTO_MODE_SERVER"
        for value in (None, "0", "1"):
            for base in (None, GATEWAY):
                with self.subTest(value=value, base=base):
                    self.env.pop(key, None)
                    self.env.pop(BASE, None)
                    if base:
                        self.env[BASE] = base
                    if value:
                        self.env[key] = value
                    env, argv, overlay = self.start("--permission-mode", "auto")
                    self.assertEqual(env.get(key), value)
                    self.assertEqual(argv[-2:], ["--permission-mode", "auto"])
                    self.assertEqual(overlay, {"env": {BASE: GATEWAY, OFF: "1"}} if base else None)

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
