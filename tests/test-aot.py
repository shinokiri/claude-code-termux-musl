#!/usr/bin/env python3
"""Tests for exact AOT approval, single-mode activation and minimal request changes."""
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "libexec"))
import termux_aot as aot
import termux_manage as manage
import termux_privacy as privacy
import termux_request_settings as request


class AotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.profile = aot.profile_for(aot.VERSION)
        self.env = {"TMPDIR": tmp.name, "CLAUDE_CONFIG_DIR": tmp.name}

    def test_profile_exact_and_complete(self):
        self.assertIsNone(aot.profile_for("99.0.0"))
        self.assertEqual(privacy.profiles(REPO)[aot.VERSION], self.profile)
        self.assertEqual(len(list(aot.sites(self.profile))), 38)
        self.assertEqual(len(aot.guard_header(self.profile).splitlines()),
                         sum(len(before) // 4 for _, before, _ in aot.sites(self.profile)))
        raw = (REPO / "libexec/privacy-profiles" / (aot.VERSION + ".json")).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), aot.PROFILE)
        self.assertNotEqual(self.profile["code_sha256"], self.profile["optional_code_sha256"])

    def test_altered_site_rejected(self):
        changed = copy.deepcopy(self.profile)
        changed["sites"]["rawApiRecording"][0]["offset"] += 4
        with self.assertRaisesRegex(RuntimeError, "profile mismatch"):
            aot.guard_header(changed)

    def test_incorrect_binary_is_not_modified(self):
        path = self.data / "claude.candidate"
        path.write_bytes(b"fixture")
        rec = dict(version=aot.VERSION, original_sha256="0" * 64, patched_sha256=aot.digest(path))
        with self.assertRaisesRegex(RuntimeError, "original Claude"):
            aot.prepare(self.data, path, rec)
        rec["original_sha256"] = self.profile["original_sha256"]
        with self.assertRaisesRegex(RuntimeError, "Truncated"):
            aot.prepare(self.data, path, rec)
        self.assertEqual(path.read_bytes(), b"fixture")

    def test_no_live_switch(self):
        release = self.data / "candidate"
        (release / "runtime").mkdir(parents=True)
        manage.atomic_json(release / "runtime/runtime.json", {"privacy_mode": "optional-off"})
        marker = self.data / "privacy-mode"
        marker.write_text("optional-off\n")
        with self.assertRaisesRegex(RuntimeError, "Reinstall"):
            privacy.set_mode(self.data, release, "standard")
        self.assertEqual(marker.read_text(), "optional-off\n")

    def test_install_selection_is_rolled_back_on_activation_failure(self):
        for before, after in (("standard", "optional-off"), ("optional-off", "standard")):
            with self.subTest(mode=before):
                path = self.data / "privacy-mode"
                if before == "optional-off":
                    path.write_text(before + "\n")
                with self.assertRaisesRegex(RuntimeError, "test failure"):
                    with manage.install_preference(self.data, before, after):
                        self.assertEqual(privacy.read_mode(self.data), after)
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                        raise RuntimeError("test failure")
                self.assertEqual(privacy.read_mode(self.data), before)
                self.assertEqual(path.exists(), before == "optional-off")

    def test_concurrent_preference_change_preserved(self):
        (self.data / "privacy-mode").write_text("optional-off\n")
        with self.assertRaisesRegex(RuntimeError, "changed during"):
            with manage.install_preference(self.data, "standard", "standard"):
                self.fail("Unexpected activation")
        self.assertEqual(privacy.read_mode(self.data), "optional-off")

    def test_headers_keep_custom_and_timing(self):
        other = "X-Test: " + request.DIAGNOSIS + "\nX-Claude-Code-Prev-Tool-Durations: test=3"
        source = "AnThRoPiC-BeTa: control, " + request.DIAGNOSIS + "\n" + other
        self.assertEqual(request.clean_headers(source), "AnThRoPiC-BeTa: control\n" + other)
        self.assertEqual(request.clean_headers("anthropic-beta: " + request.DIAGNOSIS), "")

    def test_body_preserves_unrelated_values(self):
        body = {"diagnostics": {"previous_message_id": "fixture"}, "betas": [request.DIAGNOSIS],
                "anthropic_beta": [request.DIAGNOSIS, "custom"], "temperature": 0.37,
                "nested": {"diagnostics": "preserved"}}
        expected = {"anthropic_beta": ["custom"], "temperature": 0.37, "nested": body["nested"]}
        self.assertEqual(json.loads(request.clean_body(json.dumps(body))), expected)
        for raw in (' { "temperature": 0.3 } ', "[1]", "not ordinary JSON"):
            self.assertEqual(request.clean_body(raw), raw)

    def test_bad_diagnostic_override_is_rejected_without_echoing_secrets(self):
        with self.assertRaises(RuntimeError) as failure:
            request.clean_body('{"diagnostics": "private-fixture"')
        self.assertNotIn("private-fixture", str(failure.exception))

    def test_file_settings_never_put_values_on_command_line_or_disk(self):
        settings = self.data / "extra.json"
        original = json.dumps({"env": {request.BODY: '{"diagnostics":{},"temperature":0.37}', "SECRET": "private-fixture"},
                               "model": "control", "showThinkingSummaries": True})
        settings.write_text(original)
        argv = ["claude", "--settings=" + str(settings), "--", "--settings", "prompt"]
        request.prepare(argv, self.env)
        fd = int(self.env[request.DESCRIPTORS])
        self.addCleanup(os.close, fd)
        self.assertTrue(os.get_inheritable(fd))
        self.assertEqual(os.fstat(fd).st_nlink, 0)
        self.assertEqual(argv[1], "--settings=/proc/self/fd/" + str(fd))
        self.assertNotIn("private-fixture", str(argv))
        self.assertEqual(argv[-3:], ["--", "--settings", "prompt"])
        filtered = json.loads(Path(argv[1].partition("=")[2]).read_text())
        self.assertEqual(filtered["env"]["SECRET"], "private-fixture")
        self.assertEqual(json.loads(filtered["env"][request.BODY]), {"temperature": 0.37})
        self.assertTrue(filtered["showThinkingSummaries"])
        self.assertEqual(settings.read_text(), original)
        self.assertEqual(list(self.data.iterdir()), [settings])

    def test_excluded_user_settings_and_stream_are_untouched(self):
        (self.data / "settings.json").write_text(json.dumps({"env": {request.BODY: '{"diagnostics":{}}'}}))
        pipe = self.data / "pipe"
        os.mkfifo(pipe)
        args = ["claude", "--setting-sources=", "--settings", str(pipe)]
        original = list(args)
        request.prepare(args, self.env)
        self.assertEqual(args, original)
        self.assertNotIn(request.DESCRIPTORS, self.env)

    def test_no_change_to_ordinary_launch(self):
        (self.data / "settings.json").write_text('{"env":{"CLAUDE_CODE_EFFORT_LEVEL":"max"},"showThinkingSummaries":true}')
        args, env = ["claude", "-p", "fixture"], dict(self.env)
        request.prepare(args, env)
        self.assertEqual(args, ["claude", "-p", "fixture"])
        self.assertEqual(env, self.env)


if __name__ == "__main__":
    unittest.main()
