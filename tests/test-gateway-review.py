#!/usr/bin/env python3
"""Regression controls for the synthetic gateway and Git privacy receivers."""
import copy
from email.message import Message
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("privacy_dataflow", Path(__file__).with_name("privacy-dataflow.py"))
dataflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dataflow)


class GitReviewTests(unittest.TestCase):
    def setUp(self):
        self.host = "git.fixture.invalid"
        self.visibility = {"origin": {"host": self.host, "remote": "group/project"},
                           "remotes": [{"host": "git-ssh.fixture.invalid", "name": "second-31684"}],
                           "push_remote": "second-31684", "visibility_cache": [{"host": self.host}]}
        self.context = {"permission_mode": "auto", "git_state": {"root": ".", "status": None,
                                                                "visibility": self.visibility}}
        self.body = {"safeguards": [{"type": "dangerous_tool_use", "classifier_context": self.context}]}

    def test_visibility_is_compared_separately_without_changing_the_observation(self):
        original = copy.deepcopy(self.body)
        result, values = dataflow.git_disclosures(self.body, auto=True)
        self.assertEqual(self.body, original)
        self.assertTrue(result["git_review"])
        self.assertFalse(result["unexpected_remote_in_body"])
        self.assertIn(self.host, result["review_remote_markers"])
        self.assertIn(("origin", (("host", self.host), ("remote", "group/project"))), values)
        self.visibility["origin"]["host"] = "changed.invalid"
        self.assertNotEqual(values, dataflow.git_disclosures(self.body, auto=True)[1])

    def test_changing_which_remote_points_to_a_host_fails_pairing(self):
        remotes = self.visibility["remotes"]
        remotes.append({"host": self.host, "name": "origin"})
        old = dataflow.git_disclosures(self.body, auto=True)[1]
        remotes.reverse()
        self.assertEqual(old, dataflow.git_disclosures(self.body, auto=True)[1])
        remotes[0]["host"], remotes[1]["host"] = remotes[1]["host"], remotes[0]["host"]
        self.assertNotEqual(old, dataflow.git_disclosures(self.body, auto=True)[1])

    def test_unexpected_review_types_modes_and_recipients_are_detected(self):
        self.assertTrue(dataflow.git_disclosures(self.body)[0]["unexpected_remote_in_body"])
        self.context["permission_mode"] = "default"
        self.assertTrue(dataflow.git_disclosures(self.body, auto=True)[0]["unexpected_remote_in_body"])
        self.context["permission_mode"] = "auto"
        self.body["safeguards"][0]["type"] = "unknown"
        self.assertTrue(dataflow.git_disclosures(self.body, auto=True)[0]["unexpected_remote_in_body"])

    def test_remote_copies_outside_known_fields_fail_even_in_the_same_request(self):
        for obj in (self.body, self.context, self.context["git_state"], self.visibility,
                    self.visibility["origin"], self.visibility["remotes"][0]):
            obj["extra"] = "group%2Fproject"
            self.assertTrue(dataflow.git_disclosures(self.body, auto=True)[0]["unexpected_remote_in_body"])
            del obj["extra"]
        self.body["messages"] = [{"role": "user", "content": self.host}]
        self.assertTrue(dataflow.git_disclosures(self.body, auto=True)[0]["unexpected_remote_in_body"])

    def test_only_requested_bash_output_is_exempt(self):
        block = {"type": "tool_result", "tool_use_id": "toolu_dataflow_0", "content": self.host}
        body = {"messages": [{"role": "user", "content": [block]}]}
        self.assertFalse(dataflow.git_disclosures(body, explicit_result=True)[0]["unexpected_remote_in_body"])
        self.assertTrue(dataflow.git_disclosures(body)[0]["unexpected_remote_in_body"])
        block["tool_use_id"] = "toolu_dataflow_1"
        self.assertTrue(dataflow.git_disclosures(body, explicit_result=True)[0]["unexpected_remote_in_body"])
        block["tool_use_id"] = "toolu_dataflow_0"
        block["extra"] = self.host
        self.assertTrue(dataflow.git_disclosures(body, explicit_result=True)[0]["unexpected_remote_in_body"])


class GatewayReviewTests(unittest.TestCase):
    def test_comparison_detects_new_fields_at_a_different_recipient_and_unanswered_tunnels(self):
        def view(host, key, fields, tunnels, copies=1):
            request = {"method": "POST", "scheme": "https", "host": host, "path": "/api/eval/sdk-" + key,
                       "feature_body_fields": fields, "auxiliary_content": {}, "headers": ["host"],
                       "query_fields": []}
            return dataflow.gateway_surface({"requests": [request] * copies, "dns_attempts": [],
                                             "transport": {"tunnels": [{"authority": t} for t in tunnels]}})
        old = view("a.invalid", "first", ["attributes", "attributes.deviceID"], ["a.invalid:443"])
        same = view("a.invalid", "next", ["attributes.deviceID", "attributes"], ["a.invalid:443"], 2)
        self.assertEqual(dataflow.surface_changes(old, same), {"added": {}, "removed": {}})
        new = view("b.invalid", "next", ["attributes"], ["a.invalid:443", "b.invalid:443", "unanswered.invalid:8443"])
        changes = dataflow.surface_changes(old, new)
        self.assertIn("attributes", changes["added"]["feature_body_fields POST https://b.invalid/api/eval/{sdk-key}"])
        self.assertIn("attributes.deviceID", changes["removed"]["feature_body_fields POST https://a.invalid/api/eval/{sdk-key}"])
        self.assertEqual(changes["added"]["proxy_connect_targets"], ["b.invalid:443", "unanswered.invalid:8443"])
        smaller = view("a.invalid", "first", ["attributes"], ["a.invalid:443"])
        self.assertFalse(dataflow.surface_changes(old, smaller)["added"])

    def test_plaintext_markers_distinguish_model_service_authentication_from_disclosure(self):
        key = dataflow.FIXTURE_API_KEY
        for origin, header, value, target, body, expected in (
                (True, "x-api-key", key, "/api/settings", b"", False),
                (False, "x-api-key", key, "/api/settings", b"", True),
                (True, "authorization", "Bearer " + key, "/api/settings", b"", False),
                (True, "unrelated", key, "/api/settings", b"", True),
                (True, "x-api-key", key, "/api/settings?value=" + key, b"", True),
                (True, "x-api-key", key, "/api/settings", key.encode(), True),
                (True, "x-api-key", key, "/api/settings", dataflow.PROMPT.encode(), True),
                (False, "accept", "application/json", "/api/eval/x", dataflow.GATEWAY_PATH_MARKER.encode(), True)):
            with self.subTest(origin=origin, header=header, expected=expected):
                headers = Message()
                headers[header] = value
                row = {"model_origin": origin, "auxiliary_content": dataflow.auxiliary_content(target, headers, body)}
                self.assertEqual(dataflow.unexpected_auxiliary_content(row), expected)


if __name__ == "__main__":
    unittest.main()
