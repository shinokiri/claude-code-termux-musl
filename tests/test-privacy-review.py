#!/usr/bin/env python3
"""Offline checks for the synthetic egress review and its report boundary."""
import base64
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "research/egress-2.1.358/review.py"
spec = importlib.util.spec_from_file_location("review", SCRIPT)
review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review)
switch_spec = importlib.util.spec_from_file_location("switches", SCRIPT.with_name("switches.py"))
switches = importlib.util.module_from_spec(switch_spec)
with mock.patch.dict(sys.modules, {"review": review}):
    switch_spec.loader.exec_module(switches)


class ReviewTests(unittest.TestCase):
    def test_decode_objects_only(self):
        obj = {"is_git": True}
        for value in (obj, json.dumps(obj), base64.b64encode(json.dumps(obj).encode()).decode()):
            self.assertEqual(review.decoded(value), obj)
        for invalid in ("unparsed", "{}", "e30=", "W10=", "/w==", 4, None, []):
            self.assertEqual(review.decoded(invalid), {})

    def test_separate_first_request_from_headers_and_tool_results(self):
        observer = review.Observation("oauth-protected")
        observer.active = True
        header = "x-claude-code-wiggly-dove"
        req = {"method": "POST", "host": "localhost", "path": "/v1/messages", "headers": [header]}
        headers = {header: "git.fixture.invalid%2Ffixture-private-8827", "authorization": "secret-marker"}
        for marker in ("branch", "tool_output"):
            body = {"metadata": {"user_id": json.dumps({"device_id": review.DEVICE, "account_uuid": ""})},
                    "content": review.MARKERS[marker]}
            observer.receive(req, headers, json.dumps(body).encode(), body)
        self.assertEqual(observer.first["markers"], ["branch", "seeded_device"])
        self.assertEqual(observer.first["identity_nonempty"], ["device_id"])
        self.assertEqual(observer.header_matches[header], {"remote_host", "remote_path"})
        self.assertIn("tool_output", observer.matches["model"])
        self.assertEqual(observer.auth_scheme, {"authorization"})
        self.assertNotIn("secret-marker", repr(vars(observer)))

    def test_event_names_and_decoded_field_names_only(self):
        observer = review.Observation("default-standard")
        observer.active = True
        metadata = {"has_remote": True, "example": "secret-marker"}
        event = {"event_name": "tengu_init", "additional_metadata":
                 base64.b64encode(json.dumps(metadata).encode()).decode()}
        body = {"events": [{"event_data": event}]}
        observer.receive({"method": "POST", "host": "localhost", "path": "/api/event_logging/v2/batch"},
                         {}, json.dumps(body).encode(), body)
        self.assertEqual(observer.keys["tengu_init.additional_metadata"], set(metadata))
        self.assertEqual(observer.decisions, {"has_remote": True})
        self.assertNotIn("secret-marker", repr(vars(observer)))

    def test_refuse_existing_report_and_install_paths_before_launch(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(review.fixture_runtime, "run") as launch:
            base = Path(temp)
            root = base / "current/runtime"
            root.mkdir(parents=True)
            existing = base / "existing"
            existing.write_text("preserve me")
            link = base / "link"
            link.symlink_to(base / "missing")
            for report in (existing, link, root / "new", root.parent / "new"):
                with mock.patch.object(sys, "argv", [str(SCRIPT), "--root", str(root), "--report", str(report)]), \
                        contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    review.main()
            launch.assert_not_called()
            self.assertEqual(existing.read_text(), "preserve me")
            self.assertFalse(link.exists())

    def test_no_unguarded_launch(self):
        with mock.patch.object(review.fixture_runtime, "inside_guard", return_value=False), \
                self.assertRaises(RuntimeError):
            review.Observation("default-standard").run([], env={}, cwd=Path("."))

    def test_official_switch_matrix_has_independent_controls(self):
        rows = list(switches.scenarios())
        self.assertEqual(len(rows), 21)
        self.assertEqual(len(set(rows)), len(rows))
        for profile, mode, flag, value in rows:
            self.assertIn((profile, mode, None, None), rows)
            if profile == "oauth" and mode == "standard" and flag:
                self.assertIn((profile, mode, flag, "0"), rows)
                self.assertIn((profile, mode, flag, "1"), rows)

    def test_switch_measurements_keep_all_default_diagnostics(self):
        observer = switches.SettingObservation("oauth", "DISABLE_TELEMETRY", "1")
        observer.counts["model"] = 3
        state = {"mode": "standard", "features": [], "event_batches": 0, "event_count": 0,
                 "observer": {"broadFlags": True}}
        expected = ["Expected privacy state was not observed", "Feature evaluation path was not exercised",
                    "Positive control did not receive original event reporting",
                    "The standard control did not exercise both event types"]
        result = {"failures": expected.copy(), "observer_ready": True, "exit": 0, "completed": True}
        with mock.patch.object(observer, "report", return_value=result):
            measurement = observer.measure(state)
            self.assertEqual(measurement["differences_from_default_checks"], expected)
            result["failures"].append("Synthetic tool 0 failed")
            with self.assertRaises(RuntimeError):
                observer.measure(state)
            result.update(failures=expected, observer_ready=False)
            with self.assertRaises(RuntimeError):
                observer.measure(state)

    def test_report_created_during_run_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "current/runtime"
            output = Path(temp) / "concurrent.json"

            def concurrent(command, **options):
                output.write_text("new user file")
                Path(command[-1]).write_text("{}")
                return mock.Mock(returncode=0, fixture={})

            with mock.patch.object(sys, "argv", [str(SCRIPT), "--root", str(root), "--report", str(output)]), \
                    mock.patch.object(review.fixture_runtime, "inside_guard", return_value=False), \
                    mock.patch.object(review.fixture_runtime, "run", side_effect=concurrent), \
                    mock.patch.dict(review.os.environ, {}, clear=True), self.assertRaises(FileExistsError):
                review.main()
            self.assertEqual(output.read_text(), "new user file")


if __name__ == "__main__":
    unittest.main()
