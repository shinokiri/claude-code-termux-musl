#!/usr/bin/env python3
"""Regression controls for the synthetic gateway receiver and release comparison."""
from email.message import Message
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("privacy_dataflow", Path(__file__).with_name("privacy-dataflow.py"))
dataflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dataflow)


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
