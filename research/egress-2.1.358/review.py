#!/usr/bin/env python3
"""Compare synthetic CLI requests, feature evaluation, and optional events on this device."""
import argparse
import base64
import binascii
from collections import Counter, defaultdict
import importlib.util
import json
import os
from pathlib import Path
from urllib.parse import unquote
import re
import subprocess
import sys
import tempfile
import threading

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(REPO / "libexec"))
import aot_control
import fixture_runtime

spec = importlib.util.spec_from_file_location("dataflow", REPO / "tests/privacy-dataflow.py")
flow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flow)
GATEWAY = flow.GATEWAY_URL + ":8443/" + flow.GATEWAY_PATH_MARKER
REMOTE = "https://git.fixture.invalid/fixture-unit-7386/fixture-private-8827.git"
DEVICE = "c7319b21" * 8
ACCOUNT = "f5523759-a5b2-4f4f-b0f6-92a9dd6105f2"
EMAIL = "account-4544@example.invalid"
MARKERS = {
    "branch": "branch-privacy-2148", "git_name": "Author Marker 7482",
    "git_email": "git-1893@example.invalid", "untracked_filename": "draft-5187.txt",
    "unread_file_content": "INSIDE_DRAFT_3837", "remote_url": REMOTE,
    "remote_path": "fixture-private-8827", "remote_host": "git.fixture.invalid",
    "npm_registry": "registry.fixture.invalid", "envrc_value": "op://fixture/item/key",
    "environment_value": "AMBIENT_FIXTURE_4840", "prompt": flow.PROMPT,
    "tool_output": flow.MARKER, "file_read_result": "DATAFLOW_FILE_CANARY",
    "account_email": EMAIL, "account_uuid": ACCOUNT, "seeded_device": DEVICE,
    "gateway_path": flow.GATEWAY_PATH_MARKER, "gateway_host": flow.GATEWAY_HOST,
    **{"commit_" + str(i): "test-history-" + str(74820 + i) for i in range(6)},
}
EVENTS = ("tengu_init", "tengu_cli_flags")


def decoded(value):
    """Accept direct JSON and base64 JSON. Never persist unparsed strings."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and len(value) < 1_000_000:
        try:
            payload = value if value.startswith("{") else base64.b64decode(value, validate=True)
            obj = json.loads(payload)
            return obj if isinstance(obj, dict) else {}
        except (ValueError, binascii.Error, UnicodeError):
            pass
    return {}


class Observation:
    def __init__(self, profile):
        self.profile = profile
        self.lock = threading.Lock()
        self.markers = MARKERS.copy()
        self.keys = defaultdict(set)
        self.matches = defaultdict(set)
        self.counts = Counter()
        self.first = {}
        self.routes = Counter()
        self.events = Counter()
        self.model_headers = set()
        self.features = []
        self.model_counts = Counter()
        self.active = False
        self.header_matches = defaultdict(set)
        self.auth_scheme = set()
        self.key_fragments = Counter()
        self.decisions = {}

    def seed(self, workspace, env):
        def git(*args):
            subprocess.run(["git", "-C", str(workspace), *args], env=env, check=True)
        git("symbolic-ref", "HEAD", "refs/heads/" + MARKERS["branch"])
        git("config", "user.name", MARKERS["git_name"])
        git("config", "user.email", MARKERS["git_email"])
        git("config", "remote.origin.url", REMOTE)
        for i in range(6):
            git("-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", MARKERS["commit_" + str(i)])
        (workspace / MARKERS["untracked_filename"]).write_text(MARKERS["unread_file_content"])
        self.markers["workspace"] = str(workspace)

    def run(self, command, *, env, cwd, **options):
        if not fixture_runtime.inside_guard():
            raise RuntimeError("Refusing an unguarded run")
        self.seed(cwd, fixture_runtime.environment(cwd.parent))
        env["TERMUX_PRIVACY_AUDIT_MARKER"] = MARKERS["environment_value"]
        for name in ("DISABLE_ERROR_REPORTING", "DISABLE_FEEDBACK_COMMAND", "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY"):
            env.pop(name, None)
        config = Path(env["CLAUDE_CONFIG_DIR"])
        if "oauth" in self.profile:
            env.pop("ANTHROPIC_API_KEY")
            env["CLAUDE_CODE_OAUTH_TOKEN"] = "synthetic-non-authenticating-fixture-token"
        if "account" in self.profile or "oauth" in self.profile:
            (config / ".claude.json").write_text(json.dumps({
                "userID": DEVICE, "oauthAccount": {"accountUuid": ACCOUNT, "emailAddress": EMAIL,
                "organizationUuid": "f675598c-aa32-4492-84fb-77017855cba3"}
            }))
        if self.profile == "bare":
            command.append("--bare")
        if "git-env" in self.profile:
            env["CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS"] = "1"
        if "git-setting" in self.profile:
            command += ["--settings", '{"includeGitInstructions":false}']
        self.active = True
        return subprocess.run(command, env=env, cwd=cwd, **options)

    def receive(self, request, headers, raw, body):
        with self.lock:
            if not self.active:
                raise RuntimeError("Receiver saw traffic before fixture setup")
            path = request["path"]
            host = request["host"] or ""
            label = re.sub(r"^(/api/eval(?:-authed)?)/[^/]+$", r"\1/{sdk-key}", path)
            self.routes[request["method"] + " " + host + label] += 1
            channel = "auxiliary"
            material = raw.decode("utf-8", "replace")
            if path.startswith("/api/event_logging/"):
                channel = "events"
                for event in body.get("events", []):
                    fields = event.get("event_data", {})
                    self.keys["event"].update(fields)
                    name = fields.get("event_name")
                    self.events[name if name in EVENTS else "other"] += 1
                    for field in ("env", "process", "additional_metadata", "core_metadata"):
                        obj = decoded(fields.get(field))
                        if obj:
                            self.keys[field].update(obj)
                            if name in EVENTS:
                                self.keys[name + "." + field].update(obj)
                            material += json.dumps(obj)
                            if field == "additional_metadata":
                                if name == "tengu_init":
                                    for k in ("has_remote", "is_git", "has_secrets_manager_refs", "has_private_registry",
                                              "has_env_file", "has_dockerfile", "has_ci_config", "has_xcode_project"):
                                        if isinstance(obj.get(k), bool):
                                            self.decisions[k] = obj[k]
                                if "api_key_prefix" in obj:
                                    prefix = obj["api_key_prefix"]
                                    self.key_fragments["prefix_field"] += 1
                                    if isinstance(prefix, str) and prefix and flow.FIXTURE_API_KEY.startswith(prefix):
                                        self.key_fragments["matching_prefix_length"] = len(prefix)
                                if name == "tengu_cli_flags":
                                    flags = json.dumps(obj.get("flags"))
                                    self.decisions["has_flag_list"] = bool(obj.get("flags"))
                                    self.decisions["includes_output_flag"] = any(
                                        text in flags for text in ("output-format", "outputFormat", "output_format"))
                                    self.decisions["includes_prompt_value"] = flow.PROMPT in flags
                    if isinstance(fields.get("rh"), str) and re.fullmatch("[0-9a-f]{16}", fields["rh"]):
                        self.counts["rh_hex16"] += 1
                    if fields.get("email"):
                        self.counts["nonempty_email_field"] += 1
            elif path.startswith(("/api/eval/", "/api/eval-authed/")):
                channel = "features"
                attr = body.get("attributes", {})
                self.keys["features"].update(attr)
                self.features.append(attr.get("apiBaseUrlHost") == flow.GATEWAY_HOST + ":8443")
            elif path.endswith("/v1/messages"):
                channel = "model"
                self.model_headers.update(request["headers"])
                for auth in ("authorization", "x-api-key"):
                    if headers.get(auth):
                        self.auth_scheme.add(auth)
                for key, value in headers.items():
                    hits = self.detect(unquote(value))
                    if hits:
                        self.header_matches[key.lower()].update(hits)
                identity = decoded(body.get("metadata", {}).get("user_id"))
                self.keys["identity"].update(identity)
                for key, value in identity.items():
                    if value:
                        self.model_counts[key] += 1
                if not self.first:
                    self.first = {"markers": self.detect(material),
                                  "identity_nonempty": sorted(k for k,v in identity.items() if v),
                                  "context_labels": sorted(key for key in (
                                      "Working directory", "Is directory a git repo", "Platform:", "Shell:",
                                      "OS Version:", "Current branch:", "Git user:", "Status:", "Recent commits:")
                                      if key.lower() in material.lower())}
            self.counts[channel] += 1
            self.matches[channel].update(self.detect(material + "\n" + "\n".join(headers.values())))
            if channel != "model" and flow.FIXTURE_API_KEY in material:
                self.key_fragments["whole_api_key"] += 1
            if channel != "model" and "synthetic-non-authenticating-fixture-token" in material:
                self.key_fragments["whole_mock_token"] += 1

    def detect(self, text):
        return sorted(key for key,value in self.markers.items() if value in text)

    def report(self, state):
        failures = list(state["failures"])
        if (sum(self.events.values()) != state["event_count"] or
                self.counts["events"] != state["event_batches"] or
                self.counts["model"] != len(state["model"]) or
                self.counts["features"] != len(state["features"]) or
                sum(self.routes.values()) != len(state["requests"])):
            failures.append("The observer could not account for every receiver request")
        if state["mode"] == "standard" and not all(self.events[name] for name in EVENTS):
            failures.append("The standard control did not exercise both event types")
        if self.key_fragments["whole_api_key"] or self.key_fragments["whole_mock_token"]:
            failures.append("The observer found the synthetic credential in a non-model payload")
        return {"mode": state["mode"], "passed": not failures, "failures": failures,
                "completed": state["completed"], "exit": state["exit"], "observer_ready": state["observer"]["ready"],
                "authentication_headers": sorted(self.auth_scheme), "init_and_flag_checks": self.decisions,
                "key_checks": dict(self.key_fragments),
                "model_header_markers": {k:sorted(v) for k,v in self.header_matches.items()},
                "routes": dict(self.routes), "counts": dict(self.counts), "event_names": dict(self.events),
                "event_count": sum(self.events.values()), "event_batches": state["event_batches"],
                "fields": {key: sorted(value) for key,value in self.keys.items()},
                "first_request": self.first, "model_nonempty": dict(self.model_counts),
                "model_headers": sorted(self.model_headers),
                "observed_markers": {key: sorted(value) for key,value in self.matches.items()},
                "feature_literal_host_and_port": any(self.features), "identity_links": state["identity_links"]}


def certificate(folder):
    cert, key, helper = (folder / name for name in ("cert.pem", "key.pem", "tls-cert"))
    subprocess.run(["clang", "-O2", str(REPO / "tests/tls-cert.c"), "-lcrypto", "-o", str(helper)], check=True)
    hosts = ("api.anthropic.com", "api-staging.anthropic.com", "statsig.anthropic.com", "claude.ai",
             "http-intake.logs.us5.datadoghq.com", "browser-intake-us5-datadoghq.com", flow.GATEWAY_HOST)
    subprocess.run([str(helper), str(key), str(cert), ",".join("DNS:" + h for h in hosts)], check=True)
    return cert, key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.report.exists() or args.report.is_symlink() or args.report.resolve().is_relative_to(root.parent):
        parser.error("Specify a new report outside the installation")
    if not args.report.parent.is_dir():
        parser.error("Report directory does not exist")
    if not fixture_runtime.inside_guard():
        if "TERMUX_FIXTURE_BROKER" in os.environ:
            raise RuntimeError("Cannot verify inherited fixture guard")
        # The broker writes to a private directory. Never modify an existing user file,
        # even if the report path was created during the run.
        with tempfile.TemporaryDirectory(prefix="cli-review-result-") as temp:
            result_file = Path(temp) / "result.json"
            result = fixture_runtime.run([sys.executable, "-B", Path(__file__).resolve(),
                                          "--root", root, "--report", result_file], timeout=1200)
            if result_file.is_file():
                data = json.loads(result_file.read_text())
                data["fixture"] = result.fixture
                with args.report.open("x") as target:
                    target.write(json.dumps(data, indent=2) + "\n")
            elif result.returncode == 0:
                raise RuntimeError("Missing child report")
            print("Fixture boundary: " + json.dumps(result.fixture, separators=(",", ":")), file=sys.stderr)
            return result.returncode
    runtime = json.loads((root / "runtime.json").read_text())
    if runtime["privacy_mode"] != "optional-off":
        parser.error("Run on a protected installation with its own temporary standard control")
    results = {}
    profiles = ["default-standard", "default-protected", "gateway-standard", "gateway-protected",
                "gateway-flags-off", "git-env", "git-setting", "account-standard", "account-protected",
                "oauth-standard", "oauth-protected", "posture-standard", "posture-protected", "posture-git-env",
                "oauth-git-env", "oauth-git-env-flags-off", "posture-oauth-git-setting",
                "gateway-git-env-flags-off", "bare"]
    with tempfile.TemporaryDirectory(prefix="cli-review-") as tmp, aot_control.reference(root, runtime) as images:
        folder = Path(tmp)
        cert, key = certificate(folder)
        for name in profiles:
            mode = "standard" if name.endswith("-standard") else "optional-off"
            review = Observation(name)
            gateway = name.startswith("gateway")
            state = flow.run_case(root, folder / name, cert, key, mode, name.startswith("posture"),
                                  control_root=images["standard"],
                                  process_runner=review.run, request_observer=review.receive,
                                  custom_gateway=gateway or name.endswith("flags-off") or name == "bare",
                                  gateway_url=GATEWAY if gateway else None,
                                  feature_flags_off=name.endswith("flags-off"))
            result = review.report(state)
            results[name] = result
            print(name, result["passed"], state["exit"], state["event_batches"], result["event_count"],
                  result["failures"], flush=True)
    data = {"schema": 1, "claude": runtime["version"], "original_sha256": runtime["original_sha256"],
            "profile_sha256": runtime["privacy_profile_sha256"], "cases": results}
    with args.report.open("x") as target:
        target.write(json.dumps(data, indent=2) + "\n")
    return int(any(not row["passed"] for row in results.values()))


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
