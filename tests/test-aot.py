#!/usr/bin/env python3
"""Tests for exact AOT approval, single-mode activation and minimal request changes."""
import copy
import fcntl
import hashlib
import json
import os
from itertools import permutations
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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
        self.profile = aot.profile_for("2.1.354")
        self.env = {"TMPDIR": tmp.name, "CLAUDE_CONFIG_DIR": tmp.name}

    def test_lease_must_belong_to_the_probed_client(self):
        with mock.patch.object(sys, "path", [str(REPO / "tests"), *sys.path]):
            owns_lock = runpy.run_path(str(REPO / "tests/aot-smoke.py"))["shared_lease"]
        lease = self.data / "release.lease"
        lease.touch()
        # This is the same shared lock the installed manager holds on test.
        with lease.open("rb") as manager:
            fcntl.flock(manager, fcntl.LOCK_SH)
            with self.assertRaises(BlockingIOError), lease.open("rb") as contender:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code = ("import fcntl, sys\n"
                    "stream = open(sys.argv[1], 'rb')\n"
                    "if int(sys.argv[2]): fcntl.flock(stream, fcntl.LOCK_SH)\n"
                    "print('ready', flush=True)\n"
                    "sys.stdin.read()\n")
            for acquired in (False, True):
                with self.subTest(acquired=acquired), subprocess.Popen(
                        [sys.executable, "-IB", "-c", code, str(lease), str(int(acquired))],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as client:
                    self.assertEqual(client.stdout.readline().strip(), "ready")
                    self.assertEqual(owns_lock(client.pid, lease), acquired)

    def test_profile_exact_and_complete(self):
        self.assertIsNone(aot.profile_for("99.0.0"))
        self.assertIsNone(aot.profile_for("../2.1.354"))
        profiles = privacy.profiles(REPO)
        expected = {"2.1.346": 39, "2.1.354": 41, "2.1.358": 41}
        self.assertEqual(set(expected), set(aot.IMAGES))
        for version, count in expected.items():
            with self.subTest(version=version):
                profile = aot.profile_for(version)
                self.assertEqual(profiles[version], profile)
                self.assertEqual(len(list(aot.sites(profile))), count)
                self.assertEqual(len(aot.guard_header(profile).splitlines()),
                                 sum(len(before) // 4 for _, before, _ in aot.sites(profile)))
                raw = (REPO / "libexec/privacy-profiles" / (version + ".json")).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), aot.IMAGES[version].profile_sha256)
                self.assertNotEqual(profile["code_sha256"], profile["optional_code_sha256"])

    def test_profiles_are_bound_to_their_own_installed_version(self):
        (self.data / "libexec").mkdir()
        (self.data / "runtime").mkdir()
        (self.data / "runtime/claude").touch()
        selected = self.data / "libexec/privacy-profile.json"
        for version, other in permutations(aot.IMAGES, 2):
            with self.subTest(version=version):
                profile = aot.profile_for(version)
                selected.write_text(json.dumps(profile))
                record = dict(privacy=aot.RUNTIME, version=version, privacy_mode="optional-off",
                              original_sha256=profile["original_sha256"],
                              privacy_profile_sha256=aot.IMAGES[version].profile_sha256)
                self.assertTrue(privacy.supported(self.data, record))
                for change in (dict(version=other), dict(version="2.1.999"), dict(privacy_mode="standard"),
                               dict(privacy_profile_sha256=aot.IMAGES[other].profile_sha256),
                               dict(original_sha256=aot.profile_for(other)["original_sha256"])):
                    self.assertFalse(privacy.supported(self.data, dict(record, **change)))
                selected.write_text(json.dumps(aot.profile_for(other)))
                self.assertFalse(privacy.supported(self.data, record))
                with self.assertRaisesRegex(RuntimeError, "profile mismatch"):
                    aot.guard_header(dict(profile, claude=other))

    def test_354_exporters_take_the_reviewed_exit_paths(self):
        # Function-relative positions of the eligibility call and the existing
        # disabled path. In the queue flush loop this continues to the next item.
        exits = {30506: (216, 224), 30314: (148, 456), 31225: (624, 1248),
                 503244: (76, 416), 503326: (52, 96), 31220: (40, 1488),
                 31221: (32, 384)}  # shared product analytics and health metrics
        self.check_exporter_exits(self.profile, exits)

    def test_358_exporters_take_the_reviewed_exit_paths(self):
        # In this build the function reference is its byte offset in the
        # application image. Check both the call position and destination.
        exits = {3609632: (216, 224), 4589508: (148, 456), 3678932: (624, 1248),
                 4600456: (76, 416), 11802300: (52, 96), 57457220: (40, 1488),
                 57459236: (32, 384)}
        profile = aot.profile_for("2.1.358")
        for site in profile["sites"]["eventExporter"]:
            self.assertEqual(site["offset"] - site["function"], exits[site["function"]][0])
        self.check_exporter_exits(profile, exits)

    def check_exporter_exits(self, profile, exits):
        sites = profile["sites"]["eventExporter"]
        self.assertCountEqual((s["function"] for s in sites), exits)
        for site in sites:
            start, destination = exits[site["function"]]
            before = int.from_bytes(bytes.fromhex(site["before"]), "little")
            after = int.from_bytes(bytes.fromhex(site["after"]), "little")
            self.assertEqual(before >> 26, 0b100101)  # BL
            self.assertEqual(after >> 26, 0b000101)   # B
            self.assertEqual(start + (after & 0x03ffffff) * 4, destination)

    def test_354_project_keeps_result_initialization(self):
        # The suspended project probe needs defined temporaries and the
        # original result initialization before the two platform fields.
        self.check_project(self.profile, 35937048)

    def test_358_project_keeps_result_initialization(self):
        self.check_project(aot.profile_for("2.1.358"), 35947304)

    def check_project(self, profile, base):
        edits = {s["offset"] - base: bytes.fromhex(s["after"]) for s in profile["sites"]["project"]}
        self.assertEqual(set(edits), {248, 344, 376, 700, 1320, 1412, 1524, 1716})
        self.assertEqual(len(edits[248]), 16)
        self.assertEqual(len(edits[700]), 40)
        self.assertFalse(any(pos < 1320 and pos + len(edit) > 1224 for pos, edit in edits.items()))
        for pos, destination in ((248, 328), (700, 1224), (1320, 1380)):
            last = pos + len(edits[pos]) - 4
            branch = int.from_bytes(edits[pos][-4:], "little")
            self.assertEqual(branch >> 26, 0b000101)
            self.assertEqual(last + 4 * (branch & 0x03ffffff), destination)

    def test_header_origin_uses_native_missing_value_only_at_its_collection_call(self):
        # Offsets of the header input builder, its origin call and its callee.
        expected = {"2.1.346": (64151040, 64151960, 64150284),
                    "2.1.354": (70192412, 70193396, 70191656),
                    "2.1.358": (70203428, 70204412, 70202672)}
        self.assertEqual(set(expected), set(aot.IMAGES))
        for version, (builder, call, target) in expected.items():
            with self.subTest(version=version):
                profile = aot.profile_for(version)
                self.assertEqual(profile["policy_revision"], 11)
                site, = profile["sites"]["headerGitOrigin"]
                self.assertEqual((site["function"], site["offset"]), (builder, call))
                self.assertEqual(site.get("function_reference", profile.get("function_reference")),
                                 "byte offset from start of application code")
                branch = 0x94000000 | (((target - call) // 4) & 0x03ffffff)
                self.assertEqual(site["before"], branch.to_bytes(4, "little").hex())
                self.assertEqual(site["after"], "400180d2")  # mov x0, #10 (undefined)

    def test_358_reviewed_locations_and_changes(self):
        profile = aot.profile_for("2.1.358")
        sites = [s for group in profile["sites"].values() for s in group]
        self.assertEqual(len({s["function"] for s in sites}), 34)
        self.assertEqual(sum(len(bytes.fromhex(s["before"])) // 4 for s in sites), 68)
        for site in sites:
            self.assertEqual(site["function"] % 4, 0)
            self.assertLessEqual(site["function"], site["offset"])
        # The same reviewed control instructions apply to separate layouts.
        for group, entries in profile["sites"].items():
            self.assertEqual([s["after"] for s in entries],
                             [s["after"] for s in self.profile["sites"][group]])

    def test_replaced_profile_file_is_rejected_before_loading(self):
        directory = self.data / "privacy-profiles"
        directory.mkdir()
        for version, other in permutations(aot.IMAGES, 2):
            (directory / (version + ".json")).write_bytes(
                (REPO / "libexec/privacy-profiles" / (other + ".json")).read_bytes())
            with self.subTest(version=version), mock.patch.object(aot, "__file__", str(self.data / "termux_aot.py")):
                with self.assertRaisesRegex(RuntimeError, "Unrecognized Claude"):
                    aot.profile_for(version)

    def test_altered_site_rejected(self):
        changed = copy.deepcopy(self.profile)
        changed["sites"]["rawApiRecording"][0]["offset"] += 4
        with self.assertRaisesRegex(RuntimeError, "profile mismatch"):
            aot.guard_header(changed)

    def test_incorrect_binary_is_not_modified(self):
        path = self.data / "claude.candidate"
        path.write_bytes(b"fixture")
        rec = dict(version=self.profile["claude"], original_sha256="0" * 64, patched_sha256=aot.digest(path))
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
