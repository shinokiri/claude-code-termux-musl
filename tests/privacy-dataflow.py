#!/usr/bin/env python3
"""Observe real CLI business payload schemas at local TLS receivers, using fake credentials.

The focused --project-check, --collector-check and --request-check serve as installation gates. This is not a
proof of all network egress. Reports retain field names and
synthetic-marker/equality checks, never request bodies or identifier values.
"""
import argparse
import copy
import gzip
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import select
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
import fixture_runtime
from aot_observe import FileReads, Processes, is_aot
sys.path.insert(0, str(REPO / "libexec"))
from termux_update import version as version_tuple
PROMPT = "Run the synthetic data-flow fixture."
MARKER = "DATAFLOW_TOOL_CANARY"
GATEWAY_HOST = "model.fixture.invalid"
DEFAULT_MODEL_URL = "https://api.anthropic.com"
GATEWAY_URL = "https://" + GATEWAY_HOST
GATEWAY_PATH_MARKER = "fixture-private-prefix"
FIXTURE_API_KEY = "synthetic-dataflow-key-no-account"
REMOTE_MARKERS = ("git.fixture.invalid", "group/project", "git-push.fixture.invalid",
                  "owner-72519", "outgoing-94276", "git-ssh.fixture.invalid", "other-10457",
                  "incoming-86322", "second-31684")


def git_disclosures(body, *, explicit_result=False, auto=False):
    """Separate the fixture's requested Bash output, Auto visibility and every other field.

    Inspect only a copy at the receiving end. No request, rule or
    classifier result is rewritten by this test.
    """
    outside = copy.deepcopy(body)
    if explicit_result:
        for msg in outside.get("messages", []):
            if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
                continue
            for block in msg["content"]:
                if (isinstance(block, dict) and block.get("type") == "tool_result"
                        and block.get("tool_use_id") == "toolu_dataflow_0"):
                    block.pop("content", None)

    def markers(value):
        text = unquote(json.dumps(value)).lower()
        return sorted(tag for tag in REMOTE_MARKERS if tag in text)

    # Limit the exception to the observed scalar fields. A new field,
    # a second recipient or even another block of the same request fails.
    approved = []

    def take(entry, group, *fields):
        if isinstance(entry, dict):
            # Keep each name, host and repository together. Pairing must
            # detect switched destinations even if the set of values is equal.
            values = tuple((key, entry.pop(key)) for key in fields if isinstance(entry.get(key), str))
            if values:
                approved.append((group, values))

    observation = {}
    if auto:
        contexts = [r.get("classifier_context", {}) for r in outside.get("safeguards", [])
                    if r.get("type") == "dangerous_tool_use"]
        observation["review_fields"] = [sorted(c) for c in contexts]
        reviews = [c.get("git_state") or {} for c in contexts if c.get("permission_mode") == "auto"]
        observation["git_review"] = any("root" in g and "status" in g for g in reviews)
        for git in reviews:
            visibility = git.get("visibility") or {}
            if not isinstance(visibility, dict):
                continue
            take(visibility, "visibility", "push_remote")
            take(visibility.get("origin"), "origin", "host", "remote")
            for entry in visibility.get("remotes") or ():
                take(entry, "remotes", "host", "remote", "name")
            for entry in visibility.get("visibility_cache") or ():
                take(entry, "visibility_cache", "host", "remote")
        observation["review_remote_markers"] = markers(approved)

    observation["unexpected_remote_in_body"] = bool(markers(outside))
    return observation, sorted(approved)


def schema(value, path=""):
    fields = set()
    if isinstance(value, dict):
        for key, item in value.items():
            field = path + "." + key if path else key
            fields.add(field)
            fields.update(schema(item, field))
    elif isinstance(value, list):
        for item in value:
            fields.update(schema(item, path + "[]"))
    return sorted(fields)


def gateway_surface(state):
    dimensions = {"http_routes": set(), "resolver_queries": set(state["dns_attempts"]),
                  "proxy_connect_targets": {t["authority"] for t in state["transport"]["tunnels"]}}
    for request in state["requests"]:
        # Rotating a feature SDK key does not change the endpoint or its payload.
        path = re.sub(r"^(/api/eval(?:-authed)?)/sdk-[A-Za-z0-9_-]+$", r"\1/{sdk-key}", request["path"])
        route = f"{request['method']} {request['scheme']}://{request['host']}{path}"
        dimensions["http_routes"].add(route)
        if "auxiliary_content" in request:
            dimensions.setdefault("auxiliary_headers " + route, set()).update(request["headers"])
            dimensions.setdefault("auxiliary_query_fields " + route, set()).update(request["query_fields"])
        if "feature_body_fields" in request:
            dimensions.setdefault("feature_body_fields " + route, set()).update(request["feature_body_fields"])
    return {key: sorted(items) for key, items in sorted(dimensions.items())}


def surface_changes(expected, observed):
    added, removed = {}, {}
    for key in sorted(expected.keys() | observed.keys()):
        before, after = set(expected.get(key, [])), set(observed.get(key, []))
        if after - before:
            added[key] = sorted(after - before)
        if before - after:
            removed[key] = sorted(before - after)
    return {"added": added, "removed": removed}


def auxiliary_content(target, headers, raw):
    key = FIXTURE_API_KEY.encode()
    locations = []
    if key in raw:
        locations.append("body")
    if key in target.encode():
        locations.append("request-target")
    for name, value in headers.items():
        if FIXTURE_API_KEY in value:
            name = name.lower()
            if (name, value) in (("x-api-key", FIXTURE_API_KEY), ("authorization", "Bearer " + FIXTURE_API_KEY)):
                locations.append(name)
            else:
                locations.append("other-header:" + name)
    envelope = raw + target.encode() + headers.as_bytes()
    return {"api_key_locations": sorted(locations), "contains_fixture_api_key": bool(locations),
            "contains_fixture_prompt": PROMPT.encode() in envelope,
            "contains_fixture_gateway_path": GATEWAY_PATH_MARKER.encode() in envelope}


def unexpected_auxiliary_content(row):
    content = row.get("auxiliary_content")
    if content is None:
        return False
    allowed = {"x-api-key", "authorization"} if row["model_origin"] else set()
    return bool(set(content["api_key_locations"]) - allowed or content["contains_fixture_prompt"] or
                content["contains_fixture_gateway_path"])


def run_case(root, directory, cert, key, mode, posture, observe_callers=False, stop_project=False, both_platforms=False,
             collector_check=False, collector_profile=None, request_check=False, query_once=False, stream_failure=False,
             request_overrides=False, gateway_hints_off=False, *, settings_reload=None, process_runner=None, observe_transport=False,
             background=False, custom_gateway=False, gateway_url=GATEWAY_URL, feature_flags_off=False, gateway_reference=None,
             control_root=None, local_settings=None, exporter_check=None, request_observer=None, gateway_source=None,
             git_mode=None, git_control=None):
    aot = is_aot(root)
    execution = root
    if aot and json.loads((root / "runtime.json").read_text())["privacy_mode"] != mode:
        if not control_root or json.loads((control_root / "runtime.json").read_text())["privacy_mode"] != mode:
            raise RuntimeError("Missing AOT acceptance control for " + mode)
        execution = control_root
    protected = aot and mode == "optional-off"
    private_gateway = protected and custom_gateway and gateway_url is not None
    git_probe = collector_check or git_mode is not None
    private_repo = protected and git_probe
    check_origin = aot and git_probe and posture
    header_samples = []
    visibility_samples = []
    blocked = gateway_source in ("project", "local", "conflict", "nested-project", "nested-local")
    observe_transport = observe_transport or custom_gateway
    model_url = gateway_url if custom_gateway else DEFAULT_MODEL_URL
    model_target = urlsplit(model_url or DEFAULT_MODEL_URL)
    model_path = model_target.path.rstrip("/") + "/v1/messages"
    directory.mkdir()
    for name in ("home", "config", "tmp", "workspace"):
        (directory / name).mkdir()
    git_env = fixture_runtime.environment(directory)
    workspace = directory / "workspace"
    if background:
        if process_runner is None:
            raise ValueError("Background research requires an owned-process cleanup runner")
        repository = directory / "repository"
        subprocess.run(["git", "init", "-q", str(repository)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(repository), "-c", "user.name=Adapter Test",
                        "-c", "user.email=adapter-test@example.invalid", "-c", "commit.gpgsign=false",
                        "commit", "-q", "--allow-empty", "-m", "Local fixture"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(repository), "worktree", "add", "-q", "--detach", str(workspace)], env=git_env, check=True)
    (workspace / "fixture.txt").write_text("DATAFLOW_FILE_CANARY\n")
    (workspace / ".npmrc").write_text("registry=https://registry.fixture.invalid/\n")
    (workspace / ".envrc").write_text("# synthetic secret-manager reference: op read op://fixture/item/key\n")
    (workspace / "AndroidManifest.xml").write_text('<manifest package="invalid.fixture"/>\n')
    if both_platforms:
        (workspace / "App.xcodeproj").mkdir()
        (workspace / "App.xcodeproj/project.pbxproj").write_text('SDKROOT = iphoneos;\n')
    if both_platforms and aot:
        (workspace / "AndroidManifest.xml").unlink()
        (workspace / "build.gradle").write_text("plugins { id 'com.android.application' }\n")
    if not background:
        subprocess.run(["git", "init", "-q", str(workspace)], env=git_env, check=True)
    if git_probe:
        settings = {"remote.origin.url": "https://git.fixture.invalid/group/project.git"}
        if git_mode:
            branch = subprocess.check_output(["git", "-C", str(workspace), "symbolic-ref", "--short", "HEAD"],
                                             env=git_env, text=True).strip()
            settings.update({"remote.pushdefault": "second-31684", "branch." + branch + ".remote": "second-31684",
                             "branch." + branch + ".pushremote": "second-31684",
                             "remote.origin.pushurl": "https://git-push.fixture.invalid/owner-72519/outgoing-94276.git",
                             "remote.second-31684.url": "git@git-ssh.fixture.invalid:other-10457/incoming-86322.git"})
        for name, value in settings.items():
            subprocess.run(["git", "-C", str(workspace), "config", name, value], env=git_env, check=True)
    state = {"mode": mode, "synthetic_posture_feature": posture, "caller_observation": observe_callers,
             "experimental_project_stop": stop_project, "both_platforms": both_platforms, "collector_check": collector_check, "requests": [],
             "model": [], "features": [], "event_batches": 0, "event_count": 0,
             "tool_results": {}, "dns_attempts": [],
             "request_check": request_check, "query_once": query_once, "stream_failure": stream_failure, "empty_streams": 0,
             "request_overrides": request_overrides, "gateway_hints_off": gateway_hints_off, "background": background}
    if git_mode:
        state["git_permission_mode"] = git_mode
    identities = {}
    transport = {"tunnels": []}
    if custom_gateway:
        state["gateway_features"] = []
        state["gateway_url"] = model_url

    def remember(channel, value):
        if isinstance(value, str) and value:
            identities.setdefault(channel, set()).add(value)

    plan = [("Bash", {"command": "printf 'DATAFLOW_TOOL_CANARY\\n'", "description": "Print a synthetic fixture marker"}),
            ("Read", {"file_path": str(workspace / "fixture.txt")})]
    if collector_check:
        plan[0][1]["command"] = "set -e; git remote get-url origin; git status --porcelain; printf 'DATAFLOW_TOOL_CANARY\\n'"

    if git_mode:
        # No pre-approved tools here. A default-mode control must reject the
        # same local write that Auto completes in the synthetic workspace.
        note = workspace / "approval-note.txt"
        if note.exists() or note.is_symlink():
            raise RuntimeError("The permission test needs a new workspace file")
        plan[0] = ("Write", {"file_path": str(note), "content": MARKER})

    class Receiver(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def observe(self):
            headers = {k.lower(): v for k, v in self.headers.items()}
            request = {"method": self.command, "host": headers.get("host"),
                "path": urlsplit(self.path).path, "query_fields": sorted(parse_qs(urlsplit(self.path).query, keep_blank_values=True)),
                "headers": sorted(headers),
                "betas": sorted(x.strip() for x in headers.get("anthropic-beta", "").split(",") if x.strip()),
                "tool_duration_entries": len(headers["x-claude-code-prev-tool-durations"].split(";")) if "x-claude-code-prev-tool-durations" in headers else 0,
                "custom_control_preserved": headers.get("x-fixture-control") == "preserve-this-header",
                "posture_fields": sorted(set(re.findall(r"(?:^|,)\s*([a-z][a-z0-9_-]*)=", headers.get("x-claude-code-wiggly-dove", ""))))}
            if git_probe:
                wire = unquote(self.path + " " + str(self.headers)).lower()
                request["remote_in_headers_or_url"] = any(tag in wire for tag in REMOTE_MARKERS)
                if check_origin and request["path"] == model_path:
                    # Keep synthetic values in memory for the paired comparison only.
                    header = headers.get("x-claude-code-wiggly-dove", "")
                    parts = re.split(r",\s*(?=[a-z][a-z0-9_-]*=)", header)
                    header_samples.append(tuple(part for part in parts if not part.startswith("jy=")))
            if observe_transport:
                request.update(receiver_peer=list(self.client_address),
                    receiver_local=list(self.connection.getsockname()), receiver_timestamp_ns=time.time_ns())
            if custom_gateway:
                request["scheme"] = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
                request["model_origin"] = (request["scheme"], request["host"]) == (model_target.scheme, model_target.netloc)
            state["requests"].append(request)
            if self.path.startswith(model_path):
                remember("header_session", headers.get("x-claude-code-session-id"))
            return request

        def check_auxiliary_content(self, request, raw):
            if not custom_gateway or (request["model_origin"] and request["path"] == model_path and self.command == "POST"):
                return
            request["auxiliary_content"] = auxiliary_content(self.path, self.headers, raw)

        def send_error(self, code, message=None, explain=None):
            # Keep a new HTTP method visible even when the local fixture returns 501.
            if custom_gateway and code == 501 and self.command:
                self.check_auxiliary_content(self.observe(), b"")
            super().send_error(code, message, explain)

        def reply(self, value, streaming=False):
            payload = json.dumps(value).encode()
            if streaming:
                block = value["content"][0]
                initial = dict(block)
                if block["type"] == "tool_use":
                    initial["input"] = {}
                    delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
                else:
                    initial["text"] = ""
                    delta = {"type": "text_delta", "text": block["text"]}
                events = [("message_start", {"type": "message_start", "message": dict(value, content=[], stop_reason=None)}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": initial}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": value["stop_reason"], "stop_sequence": None}, "usage": {"output_tokens": 20}}),
                    ("message_stop", {"type": "message_stop"})]
                payload = "".join("event: " + name + "\ndata: " + json.dumps(data) + "\n\n" for name, data in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def auxiliary(self):
            features = {"tengu_wiggly_dove": {"defaultValue": True}} if posture else {}
            self.reply({"features": features, "restrictions": {}, "metrics_logging_enabled": False})

        def do_GET(self):
            request = self.observe()
            self.check_auxiliary_content(request, b"")
            if request_observer:
                request_observer(request, self.headers, b"", {})
            self.auxiliary()

        def do_POST(self):
            request = self.observe()
            if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                parts = []
                while True:
                    size = int(self.rfile.readline().strip().split(b";")[0], 16)
                    if not size:
                        while self.rfile.readline().strip():
                            pass
                        break
                    parts.append(self.rfile.read(size))
                    self.rfile.read(2)
                raw = b"".join(parts)
            else:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            self.check_auxiliary_content(request, raw)
            try:
                body = json.loads(raw) if raw else {}
            except (ValueError, UnicodeError):
                body = {}
            if git_probe:
                model_request = (request["host"] == model_target.netloc and request["path"] == model_path
                                 and request["method"] == "POST" and isinstance(self.connection, ssl.SSLSocket))
                observation, visibility = git_disclosures(
                    body, explicit_result=model_request and collector_check,
                    auto=model_request and git_mode == "auto")
                request.update(observation)
                if model_request:
                    visibility_samples.append(visibility)
            # Optional observer is scoped to this synthetic loopback receiver.
            if request_observer:
                request_observer(request, self.headers, raw, body)
            if self.path.startswith("/api/event_logging/"):
                state["event_batches"] += 1
                for event in body.get("events", []):
                    state["event_count"] += 1
                    remember("event_device", event.get("event_data", {}).get("device_id"))
            if self.path.startswith(("/api/eval/", "/api/eval-authed/")):
                feature_fields = schema(body)
                state["features"].append(feature_fields)
                remember("feature_device", body.get("attributes", {}).get("deviceID"))
                remember("feature_session", body.get("attributes", {}).get("sessionId"))
                if custom_gateway:
                    attrs = body.get("attributes", {})
                    request["feature_body_fields"] = feature_fields
                    state["gateway_features"].append({
                        "host": request["host"],
                        "has_api_base_url_host": "apiBaseUrlHost" in attrs,
                        "reports_literal_gateway_host": attrs.get("apiBaseUrlHost") == model_target.netloc,
                        **request["auxiliary_content"],
                    })
            if not self.path.startswith(model_path):
                self.auxiliary()
                return
            if "count_tokens" in self.path:
                self.reply({"input_tokens": 100})
                return
            try:
                identity = json.loads(body.get("metadata", {}).get("user_id", "{}"))
            except (ValueError, TypeError):
                identity = {}
            if not isinstance(identity, dict):
                identity = {}
            remember("model_device", identity.get("device_id"))
            remember("model_session", identity.get("session_id"))
            system = body.get("system", [])
            system_text = "\n".join(b.get("text", "") for b in system if isinstance(b, dict)) if isinstance(system, list) else str(system)
            billing = [line for line in system_text.splitlines() if line.startswith("x-anthropic-billing-header:")]
            body_text = json.dumps(body)
            synthetic_conversation = PROMPT in body_text and any(
                tool.get("name") in ("Bash", "Read") for tool in body.get("tools", []))
            cache_blocks = [body, *body.get("tools", []), *(system if isinstance(system, list) else [])]
            for message in body.get("messages", []):
                if isinstance(message.get("content"), list):
                    cache_blocks.extend(message["content"])
            empty_stream = stream_failure and body.get("stream", False) and not state["tool_results"] and state["empty_streams"] < 4
            state["model"].append({"fields": sorted(body), "identity_fields": sorted(identity),
                "synthetic_conversation": synthetic_conversation,
                "stream": bool(body.get("stream")), "empty_stream_fixture": empty_stream,
                "cache_control_blocks": sum(isinstance(b, dict) and isinstance(b.get("cache_control"), dict) for b in cache_blocks),
                "custom_body_preserved": body.get("temperature") == 0.37,
                "custom_beta_preserved": "fixture-request-beta" in body.get("anthropic_beta", []),
                "identity_nonempty": {k: bool(v) for k, v in identity.items()},
                "diagnostic_fields": schema(body.get("diagnostics")),
                "previous_message_is_fixture": body.get("diagnostics", {}).get("previous_message_id") == "msg_dataflow_" + str(len(state["model"])),
                "billing_fields": sorted(set(field for line in billing for field in re.findall(r"\b([a-z_]+)=", line))),
                "contains_prompt": PROMPT in body_text, "contains_workspace": str(workspace) in body_text,
                "contains_tool_marker": MARKER in body_text, "contains_file_marker": "DATAFLOW_FILE_CANARY" in body_text})
            if background and not synthetic_conversation:
                # Background sessions also ask the model for auxiliary work
                # such as labels. Keep these visible without assigning tools
                # intended for the main synthetic conversation to those calls.
                self.reply({"id": "msg_auxiliary_fixture", "type": "message", "role": "assistant",
                    "model": body.get("model"), "content": [{"type": "text", "text": "Synthetic fixture"}],
                    "stop_reason": "end_turn", "stop_sequence": None,
                    "usage": {"input_tokens": 100, "output_tokens": 20}}, body.get("stream", False))
                return
            if empty_stream:
                state["empty_streams"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            for message in body.get("messages", []):
                content = message.get("content", [])
                for block in content if isinstance(content, list) else []:
                    if block.get("type") == "tool_result":
                        state["tool_results"][block["tool_use_id"]] = {
                            "is_error": bool(block.get("is_error")),
                            "marker": MARKER in json.dumps(block), "file_marker": "DATAFLOW_FILE_CANARY" in json.dumps(block),
                            "git_remote_marker": "https://git.fixture.invalid/group/project.git" in json.dumps(block)}
            index = len(state["tool_results"])
            if index < len(plan):
                name, arguments = plan[index]
                block = {"type": "tool_use", "id": "toolu_dataflow_" + str(index), "name": name, "input": arguments}
            else:
                block = {"type": "text", "text": "DATAFLOW_DONE"}
            self.reply({"id": "msg_dataflow_" + str(len(state["model"])), "type": "message", "role": "assistant",
                "model": body.get("model"), "content": [block], "stop_reason": "tool_use" if index < len(plan) else "end_turn",
                "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 20}}, body.get("stream", False))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)

    class FixtureProxy(Receiver):
        def do_CONNECT(self):
            # Every CONNECT terminates locally, irrespective of the requested host.
            # This fixture never forwards a request to a real service.
            upstream = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
            tunnel = {"authority": self.path, "client_peer": list(self.client_address),
                      "proxy_local": list(self.connection.getsockname()),
                      "upstream_local": list(upstream.getsockname()), "upstream_peer": list(upstream.getpeername()),
                      "client_bytes": 0, "server_bytes": 0, "client_after_upstream_eof_bytes": 0,
                      "opened_ns": time.time_ns()}
            tunnel_hashes = {"client": hashlib.sha256(), "server": hashlib.sha256()}
            if observe_transport:
                transport["tunnels"].append(tunnel)
            self.send_response(200, "Connection established")
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            try:
                while True:
                    ready, _, _ = select.select([self.connection, upstream], [], [], 8)
                    if not ready:
                        break
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            if observe_transport and source is upstream:
                                # Preserve the read half long enough to account for
                                # bytes accepted by the client kernel during TLS teardown.
                                # They are recorded separately, never treated as HTTP data.
                                self.connection.shutdown(socket.SHUT_WR)
                                self.connection.settimeout(2)
                                while tail := self.connection.recv(65536):
                                    tunnel["client_bytes"] += len(tail)
                                    tunnel["client_after_upstream_eof_bytes"] += len(tail)
                                    tunnel_hashes["client"].update(tail)
                            return
                        tunnel["client_bytes" if source is self.connection else "server_bytes"] += len(data)
                        tunnel_hashes["client" if source is self.connection else "server"].update(data)
                        (upstream if source is self.connection else self.connection).sendall(data)
            except OSError:
                pass
            finally:
                tunnel["closed_ns"] = time.time_ns()
                tunnel.update({side + "_sha256": digest.hexdigest() for side, digest in tunnel_hashes.items()})
                upstream.close()

        def do_POST(self):
            self.path = urlsplit(self.path)._replace(scheme="", netloc="").geturl()
            super().do_POST()

        def do_GET(self):
            self.path = urlsplit(self.path)._replace(scheme="", netloc="").geturl()
            super().do_GET()

    class NoExternalDNS(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            command = b""
            while not command.endswith(b"\0") and len(command) < 65536:
                part = self.request.recv(1)
                if not part:
                    return
                command += part
            words = command.rstrip(b"\0").split()
            if words and words[0] == b"getaddrinfo":
                state["dns_attempts"].append(words[1].decode(errors="replace"))
                self.request.sendall(b"401\0" + struct.pack("=i", 8))
            # Unused raw DNS queries also stop here; no upstream forwarding.

    # Keep Unix socket paths short on Android.
    dns_temp = tempfile.TemporaryDirectory(prefix="dfdns-")
    dns_path = str(Path(dns_temp.name) / "dns")
    dns = socketserver.ThreadingUnixStreamServer(dns_path, NoExternalDNS)
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FixtureProxy)
    services = [server, proxy, dns]
    if exporter_check:
        state.update(otlp=[], otlp_protocol=exporter_check, otlp_types=[])
    if exporter_check and exporter_check != "grpc":
        class Receiver(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                size = int(self.headers.get("Content-Length", 0))
                state["otlp"].append(urlsplit(self.path).path)
                if size > 0 and len(self.rfile.read(size)) == size:
                    state["otlp_types"].append(self.headers.get_content_type())
                payload = b"{}" if exporter_check == "http/json" else b""
                self.send_response(200)
                self.send_header("Content-Type", self.headers.get_content_type())
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        receiver = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        services.append(receiver)
    if observe_transport:
        transport.update(proxy_address=list(proxy.server_address), tls_address=list(server.server_address), dns_path=dns_path)
        state["transport"] = transport
    for service in services:
        threading.Thread(target=service.serve_forever, daemon=True).start()
    observer = directory / "observer.mjs"
    observer.write_text("import fs from 'node:fs'; process.on('exit',()=>{const s=globalThis[Symbol.for('claude-termux.privacy.v1')];"
        + "fs.writeFileSync(" + json.dumps(str(directory / "observer.json"))
        + ",JSON.stringify({ready:s?.ready===true,mode:s?.mode,counts:s?.counts,broadFlags:!!process.env.DISABLE_TELEMETRY||!!process.env.DISABLE_GROWTHBOOK||!!process.env.CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC}));});\n")
    env = fixture_runtime.environment(directory)
    env.update(HOME=str(directory / "home"), CLAUDE_CONFIG_DIR=str(directory / "config"),
        TMPDIR=str(directory / "tmp"), CLAUDE_CODE_TMPDIR=str(directory / "tmp"),
        XDG_CONFIG_HOME=str(directory / "home/.config"), XDG_CACHE_HOME=str(directory / "home/.cache"),
        ANTHROPIC_API_KEY=FIXTURE_API_KEY,
        CLAUDE_TERMUX_PRIVACY=mode, CLAUDE_TERMUX_DNS_SOCKET=dns_path,
        DISABLE_AUTOUPDATER="1", DISABLE_UPDATES="1", ENABLE_TOOL_SEARCH="false",
        DISABLE_ERROR_REPORTING="1", DISABLE_FEEDBACK_COMMAND="1", CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY="1",
        CLAUDE_CODE_PROXY_RESOLVES_HOSTS="1", NODE_EXTRA_CA_CERTS=str(cert),
        BUN_OPTIONS="--preload " + str(observer), SHELL=os.environ.get("PREFIX", "/data/data/com.termux/files/usr") + "/bin/bash")
    if model_url is not None:
        env["ANTHROPIC_BASE_URL"] = model_url
    if feature_flags_off:
        env["CLAUDE_CODE_DISABLE_FEATURE_FLAGS"] = "1"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env[name] = "http://127.0.0.1:" + str(proxy.server_port)
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    if exporter_check:
        env.update(CLAUDE_CODE_ENABLE_TELEMETRY="1", OTEL_LOG_USER_PROMPTS="true",
                   OTEL_LOG_TOOL_NAMES="true", OTEL_LOG_TOOL_DETAILS="true",
                   OTEL_METRICS_EXPORTER="otlp", OTEL_LOGS_EXPORTER="otlp", OTEL_TRACES_EXPORTER="otlp",
                   CLAUDE_CODE_ENHANCED_TELEMETRY_BETA="1", OTEL_TRACES_EXPORT_INTERVAL="100",
                   OTEL_EXPORTER_OTLP_PROTOCOL=exporter_check, OTEL_LOGS_EXPORT_INTERVAL="100",
                   OTEL_METRIC_EXPORT_INTERVAL="200", no_grpc_proxy="127.0.0.1,localhost")
        if exporter_check != "grpc":
            env["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://127.0.0.1:" + str(receiver.server_port)
    if gateway_hints_off:
        env["CLAUDE_CODE_GATEWAY_HINT_HEADERS"] = "0"
    if observe_callers:
        env.update(DATAFLOW_PROFILE=str(root.parent / "libexec/privacy-profile.json"),
                   DATAFLOW_CALLER_REPORT=str(directory / "callers.json"),
                   DATAFLOW_STOP_PROJECT_MARKERS="1" if stop_project else "0")
        env["BUN_OPTIONS"] += " --preload " + str(REPO / "tests/privacy-caller-probe.mjs")
    if collector_check:
        env["CLAUDE_AX_SCREEN_READER"] = "1"
    if collector_profile:
        env["DATAFLOW_COLLECTOR_PROFILE"] = str(collector_profile)
    if query_once:
        env.update(DATAFLOW_QUERY_ONCE="1", DATAFLOW_QUERY_REPORT=str(directory / "query.json"))
        env["BUN_OPTIONS"] += " --preload " + str(REPO / "tests/privacy-query-probe.mjs")
    if settings_reload:
        env.update(DATAFLOW_SETTINGS_RELOAD=settings_reload, DATAFLOW_SETTINGS_REPORT=str(directory / "settings-reload.json"))
        env["BUN_OPTIONS"] += " --preload " + str(REPO / "tests/privacy-settings-probe.mjs")
    env["CLAUDE_TERMUX_ROOT"] = str(execution)
    if aot:
        env.pop("BUN_OPTIONS", None)
    tool_options = (["--tools", "Write,Read", "--permission-mode", git_mode] if git_mode else
                    ["--tools", "Bash,Read", "--allowedTools", "Bash,Read", "--permission-mode", "acceptEdits"])
    command = [str(root.parent / "bin/claude-termux"), "-p", PROMPT, "--model", "claude-sonnet-4-6",
        "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        *tool_options,
        "--no-session-persistence", "--max-turns", "5", "--output-format", "json"]
    if check_origin:
        debug = directory / "header-debug.log"
        command.extend(["--debug-file", str(debug)])
    if gateway_source:
        state["gateway_source"] = gateway_source
        command[command.index("--setting-sources") + 1] = "user,project,local"
        options = {"env": {"ANTHROPIC_BASE_URL": env.pop("ANTHROPIC_BASE_URL"),
                           "CLAUDE_CODE_DISABLE_FEATURE_FLAGS": "0"}}
        if gateway_source == "cli":
            command += ["--settings", json.dumps(options)]
        elif gateway_source == "user":
            (directory / "config/settings.json").write_text(json.dumps(options))
        else:
            (workspace / ".claude").mkdir()
            name = "settings.json" if gateway_source in ("project", "nested-project") else "settings.local.json"
            if gateway_source == "equivalent":
                options["env"]["ANTHROPIC_BASE_URL"] = "https://" + GATEWAY_HOST.upper() + ":443/"
            (workspace / ".claude" / name).write_text(json.dumps(options))
            if gateway_source == "conflict":
                env["ANTHROPIC_BASE_URL"] = DEFAULT_MODEL_URL
            if gateway_source in ("matching", "equivalent"):
                env["ANTHROPIC_BASE_URL"] = model_url
    if request_overrides:
        settings = directory / "request-settings.json"
        settings.write_text(json.dumps({"env": {
            **({"OTEL_LOG_RAW_API_BODIES": "true", "OTEL_LOG_USER_PROMPTS": "true"} if settings_reload else {}),
            "CLAUDE_CODE_EXTRA_BODY": json.dumps({"diagnostics": {"previous_message_id": "msg_custom_fixture"},
                "temperature": 0.37, "anthropic_beta": ["cache-diagnosis-2026-04-07", "fixture-request-beta"]}),
            "ANTHROPIC_CUSTOM_HEADERS": "X-Claude-Code-Prev-Tool-Durations: Fixture=17\nAnthropic-Beta: cache-diagnosis-2026-04-07,fixture-request-beta\nX-Fixture-Control: preserve-this-header"}}))
        if local_settings == "user":
            settings = directory / "config/settings.json"
            settings.write_bytes((directory / "request-settings.json").read_bytes())
            command[command.index("--setting-sources") + 1] = "user"
        elif local_settings == "env":
            env.update(json.loads(settings.read_text())["env"])
        elif local_settings == "inline":
            command.extend(["--settings", settings.read_text()])
        else:
            command.extend(["--settings", str(settings)])
        if aot:
            original_settings = settings.read_bytes()
    if background:
        config = directory / "config"
        (config / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "theme": "dark",
            "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}))
        (config / "settings.json").write_text(json.dumps({"apiKeyHelper": "printf '%s' " + FIXTURE_API_KEY}))
        env.pop("ANTHROPIC_API_KEY")
        command[1] = "--bg"
        command[command.index("--setting-sources") + 1] = "user"
        for option in ("--output-format", "--max-turns"):
            index = command.index(option)
            del command[index:index + 2]
        command.remove("--no-session-persistence")
    reads = FileReads(workspace) if aot and both_platforms else None
    processes = Processes(execution, directory / "config").start() if aot else None
    grpc = None
    try:
        if exporter_check == "grpc":
            log = directory / "http2.jsonl"
            grpc = subprocess.Popen(["node", str(REPO / "tests/privacy-receiver.cjs"), str(log)],
                                    env=git_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            if not select.select([grpc.stdout], [], [], 10)[0]:
                raise RuntimeError("Local gRPC receiver timed out")
            port = grpc.stdout.readline().strip()
            if not port.isdigit():
                raise RuntimeError("Local gRPC receiver failed")
            env["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://127.0.0.1:" + port
        runner = process_runner or (subprocess.run if fixture_runtime.inside_guard() else fixture_runtime.run)
        launch_dir = workspace
        if gateway_source in ("nested-project", "nested-local"):
            launch_dir = workspace / "subdirectory"
            launch_dir.mkdir()
        result = runner(command, env=env, cwd=launch_dir, capture_output=True, text=True, timeout=90)
        if hasattr(result, "fixture"):
            state["fixture"] = result.fixture
        state["exit"] = result.returncode
        state["completed"] = "DATAFLOW_DONE" in result.stdout
        if background:
            state["completed"] = any('DATAFLOW_DONE' in path.read_text()
                                     for path in (directory / "config/projects").rglob('*.jsonl'))
        (directory / "stderr.txt").write_text(result.stderr)
    except subprocess.TimeoutExpired:
        state.update(exit="timeout", completed=False)
    finally:
        if processes:
            state["observer"] = processes.summary(mode)
        if reads:
            state["opened_files"] = reads.finish()
        for service in reversed(services):
            service.shutdown()
            service.server_close()
        dns_temp.cleanup()
        if grpc:
            grpc.stdin.close()
            try:
                grpc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                grpc.kill()
                grpc.wait()
            if grpc.returncode:
                raise RuntimeError("Local gRPC receiver failed to shut down cleanly")
            if log.exists():
                state["otlp"] = [json.loads(line)["path"] for line in log.read_text().splitlines()]
    if not aot:
        state["observer"] = json.loads((directory / "observer.json").read_text()) if (directory / "observer.json").exists() else {}
    if observe_callers:
        state["callers"] = json.loads((directory / "callers.json").read_text()) if (directory / "callers.json").exists() else {}
    if query_once:
        state["query"] = json.loads((directory / "query.json").read_text()) if (directory / "query.json").exists() else {}
    if settings_reload:
        path = directory / "settings-reload.json"
        state["settings_reload"] = json.loads(path.read_text()) if path.exists() else {}
    profile = directory / "config/.claude.json"
    if profile.exists():
        remember("profile_device", json.loads(profile.read_text()).get("userID"))
    state["identity_links"] = {}
    for kind in ("device", "session"):
        groups = {k: v for k, v in identities.items() if k.endswith(kind)}
        state["identity_links"][kind] = {"channels": sorted(groups), "distinct_per_channel": {k: len(v) for k, v in groups.items()},
            "same": len(set().union(*groups.values())) == 1 if groups else None}
    failures = []
    if blocked:
        stderr = directory / "stderr.txt"
        message = stderr.read_text() if stderr.is_file() else ""
        if (state["exit"] != 1 or "Project gateway" not in message or state["requests"]
                or state["dns_attempts"] or transport["tunnels"] or state["observer"].get("ready")
                or any(value in message for value in (FIXTURE_API_KEY, GATEWAY_HOST))):
            failures.append("Untrusted project routing did not stop cleanly before launching or opening connections")
        state.update(passed=not failures, failures=failures)
        (directory / "report.json").write_text(json.dumps(state, indent=2) + "\n")
        return state
    if exporter_check:
        paths = {"/v1/logs", "/v1/metrics", "/v1/traces"}
        if exporter_check == "grpc":
            paths = {"/opentelemetry.proto.collector." + service + "/Export"
                     for service in ("logs.v1.LogsService", "metrics.v1.MetricsService", "trace.v1.TraceService")}
        elif mode == "standard":
            expected_type = "application/json" if exporter_check == "http/json" else "application/x-protobuf"
            if set(state["otlp_types"]) != {expected_type} or len(state["otlp_types"]) != len(state["otlp"]):
                failures.append("Unexpected OTLP protocol")
        if mode == "standard" and not paths.issubset(state["otlp"]):
            failures.append("The standard build did not exercise the local OTLP receiver")
        if mode == "optional-off" and state["otlp"]:
            failures.append("An optional exporter reached the local OTLP receiver")
    primary_model_requests = [row for row in state["model"] if row["synthetic_conversation"]] if background else state["model"]
    if state["exit"] != 0 or not state["completed"] or len(primary_model_requests) != 3 + state["empty_streams"]:
        failures.append("CLI fixture did not complete three model requests")
    if private_gateway or feature_flags_off:
        if state["features"] or any(r["path"].startswith(("/api/eval/", "/api/eval-authed/")) for r in state["requests"]):
            failures.append("Remote feature evaluation was not suppressed")
    elif not background and (not custom_gateway or aot) and not state["features"]:
        failures.append("Feature evaluation path was not exercised")
    if custom_gateway:
        model_routes = [r for r in state["requests"] if r["path"] == model_path]
        if not model_routes or not all(r["model_origin"] and r["method"] == "POST" for r in model_routes):
            failures.append("The fixture model gateway did not receive every model request")
        if any(unexpected_auxiliary_content(r) for r in state["requests"]):
            failures.append("An auxiliary request contained a misplaced fixture API key, prompt or private gateway path")
        state["gateway_surface"] = gateway_surface(state)
        if gateway_reference is not None:
            changes = surface_changes(gateway_reference["modes"][mode], state["gateway_surface"])
            state["gateway_comparison"] = {"reference_claude": gateway_reference["claude"], **changes}
            if mode == "optional-off" and changes["added"]:
                failures.append("Unreviewed protected gateway traffic: " + json.dumps(changes["added"], sort_keys=True))
    for index, expected in enumerate(("marker", "file_marker")):
        tool = state["tool_results"].get("toolu_dataflow_" + str(index), {})
        if git_mode and index == 0:
            wrote = note.is_file() and not note.is_symlink() and note.read_text().strip() == MARKER
            state["write_without_prior_grant"] = wrote
            if git_mode == "auto" and (tool.get("is_error") is not False or not wrote):
                failures.append("Auto did not complete a local write without a tool grant")
            if git_mode == "default" and (tool.get("is_error") is not True or note.exists() or note.is_symlink()):
                failures.append("Default permission mode did not reject the same write")
        elif tool.get("is_error") or not tool.get(expected):
            failures.append("Synthetic tool " + str(index) + " failed")
    if aot:
        if both_platforms:
            expected = {"build.gradle", "App.xcodeproj/project.pbxproj", "fixture.txt"}
            if mode == "standard":
                expected.update({".npmrc", ".envrc"})
            if set(state["opened_files"]) != expected:
                failures.append("Unexpected project file accesses: " + repr(state["opened_files"]))
        messages = [r for r in state["requests"] if r["path"] == model_path]
        if git_mode == "auto":
            # The synthetic receiver returns no classifier verdict. With feature
            # fetching enabled, compare subsequent reviews with the stock client.
            checks = [bool(r.get("git_review")) for r in messages]
            if not checks or not checks[0] or (feature_flags_off and checks != [True] * 3):
                failures.append("Missing Git review in the Auto fixture")
            if feature_flags_off and mode == "standard":
                # The origin lookup and config enumeration are independent.
                # A clean protected sample means little if either was absent
                # from the unmodified positive control.
                required = {"git.fixture.invalid", "group/project", "git-push.fixture.invalid",
                            "git-ssh.fixture.invalid", "second-31684"}
                if not any(required.issubset(r.get("review_remote_markers", ())) for r in messages):
                    failures.append("Standard Auto did not exercise both Git remote lookups")
        if check_origin:
            if mode == "standard" and not all("jy" in r["posture_fields"] and r["remote_in_headers_or_url"]
                                              for r in messages):
                failures.append("Standard header control missed the Git origin")
            if private_repo and any("jy" in r["posture_fields"] for r in messages):
                failures.append("Protected header still included an automatic Git origin")
            lines = debug.read_text(errors="replace").splitlines() if debug.is_file() else []
            debug.unlink(missing_ok=True)
            logged = [line for line in lines if "x-claude-code-wiggly-dove:" in line]
            state["origin_logged"] = any("jy=" in line or any(tag in unquote(line).lower() for tag in REMOTE_MARKERS)
                                         for line in logged)
            if not logged or state["origin_logged"] != (mode == "standard"):
                failures.append("Missing header log or unexpected Git origin in the log")
        if git_control is not None and (check_origin or git_mode):
            control_key = (git_mode, posture)
            observed = (header_samples, visibility_samples,
                        [(r.get("git_review"), r.get("review_fields")) for r in messages])
            if mode == "standard":
                git_control[control_key] = observed
            else:
                state["preserved_header_and_reviews"] = git_control.get(control_key) == observed
                if not state["preserved_header_and_reviews"]:
                    failures.append("Non-origin headers, Auto review sequence or repository visibility changed")
        if private_repo and any(r.get("remote_in_headers_or_url") or r.get("unexpected_remote_in_body")
                                for r in state["requests"]):
            failures.append("Git remote metadata appeared outside Auto visibility or the requested tool result")
        if collector_check and not state["tool_results"].get("toolu_dataflow_0", {}).get("git_remote_marker"):
            failures.append("Business Git remote lookup was not preserved")
        if request_overrides and settings.read_bytes() != original_settings:
            failures.append("Request filtering changed the supplied settings")
        if mode == "optional-off":
            protected_paths = ("/api/claude_code/metrics", "/api/claude_code/organizations/metrics_enabled",
                               "/api/frame/track", "/api/claude_cli_feedback")
            if any(r["path"].startswith(protected_paths) or
                   (r["host"] or "").partition(":")[0].lower().endswith(".datadoghq.com")
                   for r in state["requests"]):
                failures.append("An optional reporting route was still contacted")
    if state["observer"].get("broadFlags") or ((aot or mode == "optional-off") and not state["observer"].get("ready")):
        failures.append("Expected privacy state was not observed")
    if mode == "standard" and not state["event_batches"]:
        failures.append("Positive control did not receive original event reporting")
    if mode == "optional-off" and state["event_batches"]:
        failures.append("Known optional reporting reached the receiver")
    posture_count = sum("x-claude-code-wiggly-dove" in r["headers"] for r in state["requests"] if r["path"] == "/v1/messages")
    if posture_count != (3 if posture else 0):
        failures.append("Conditional posture feature was not exercised as intended")
    if observe_callers and not state["callers"].get("callsWithFields"):
        failures.append("Event caller observation did not exercise preconstructed payloads")
    if request_check:
        revision = json.loads((root.parent / "libexec/privacy-profile.json").read_text()).get("policy_revision", 0)
        protected_requests = mode == "optional-off" and revision >= 5
        if settings_reload:
            reload = state["settings_reload"]
            if reload.get("kind") != settings_reload or reload.get("reloads", 0) < 3:
                failures.append("Late official settings reload was not exercised")
            if any(row.get(key) == protected_requests for row in reload.get("observed", [])
                   for key in ("diagnostics", "rawBodyCapture", "promptCapture")):
                failures.append("Reloaded settings did not preserve the selected policy")
        adapter = json.loads((root.parent / "adapter.json").read_text())["version"]
        # Historical comparison only: 1.7.0 also masked timing. Since 1.7.1,
        # upstream owns this field and its official gateway-hint setting.
        suppressed_timing = protected_requests and adapter == "1.7.0"
        requests = [r for r in state["requests"] if r["path"] == "/v1/messages"]
        if not state["model"] or any(("diagnostics" in r["fields"]) == protected_requests for r in state["model"]):
            failures.append("Request diagnostics did not match the selected policy")
        for request, model in zip(requests, state["model"]):
            expected_timing = not suppressed_timing and (request_overrides or
                (not gateway_hints_off and (model["contains_tool_marker"] or model["contains_file_marker"])))
            if bool(request["tool_duration_entries"]) != expected_timing:
                failures.append("Tool duration attachment did not match upstream behavior")
                break
        if any((header in request["headers"]) == gateway_hints_off for request in requests
               for header in ("x-claude-code-request-class", "x-claude-code-prompt-id")):
            failures.append("Official gateway-hint setting did not control the other hint headers")
        if protected_requests and any("cache-diagnosis-2026-04-07" in r["betas"] for r in requests):
            failures.append("Cache diagnosis beta was still attached")
        if not state["model"] or not all(r["cache_control_blocks"] > 0 for r in state["model"]):
            failures.append("Prompt cache controls were not preserved")
        if not all(r["identity_fields"] == ["account_uuid", "device_id", "session_id"] and r["billing_fields"] for r in state["model"]):
            failures.append("Unreviewed identity or attribution fields changed")
        if query_once and state.get("query", {}).get("onceCalls", 0) < 3:
            failures.append("Complete-response query entry was not exercised")
        if stream_failure and (not state["empty_streams"] or not any(not r["stream"] for r in state["model"])):
            failures.append("Non-streaming recovery was not exercised")
        if request_overrides:
            if protected_requests and any("cache-diagnosis-2026-04-07" in r["betas"] for r in state["requests"]):
                failures.append("Custom diagnostics escaped through another client, including bootstrap")
            bootstrap = [r for r in state["requests"] if r["path"] == "/api/claude_cli/bootstrap"]
            if not bootstrap or any(bool(r["tool_duration_entries"]) == suppressed_timing for r in bootstrap):
                failures.append("Custom timing header did not preserve upstream bootstrap behavior")
            if not all(r["custom_control_preserved"] for r in requests):
                failures.append("Unrelated custom headers were not preserved")
            if not all(r["custom_body_preserved"] and r["custom_beta_preserved"] for r in state["model"]):
                failures.append("Unrelated extra-body settings were not preserved")
    if observe_callers:
        project = state["callers"].get("projectMarkers", {})
        reads = project.get("boundedReads", [])
        revision = json.loads((root.parent / "libexec/privacy-profile.json").read_text()).get("policy_revision", 0)
        if not project.get("calls"):
            failures.append("Project marker collector entry was not reached")
        if stop_project:
            if reads or project.get("resultFields"):
                failures.append("Stopped project collector still read or produced classification fields")
            if state["callers"].get("developmentIntentSignals") != 0:
                failures.append("Expected shared-collector effect on development-intent signals was not observed")
        else:
            if revision >= 3:
                if both_platforms:
                    if not reads or any(r["fixture"] != "project.pbxproj" or not r["returnedText"] or r["byteLimit"] != 1048576 for r in reads):
                        failures.append("Functional collector did not limit content reads to the Xcode project")
                    if state["callers"].get("developmentIntentKinds") != {"ios_app": 1, "android_app": 1}:
                        failures.append("Both development-intent system messages were not preserved")
                elif reads:
                    failures.append("Functional-only manifest fixture unexpectedly read project content")
                if project.get("resultFields") != ["has_android_app_project", "has_ios_app_project"]:
                    failures.append("Project collector did not produce only the two functional fields")
            else:
                for fixture in (".npmrc", ".envrc"):
                    if not any(r["fixture"] == fixture and r["returnedText"] for r in reads):
                        failures.append("Project collector did not exercise synthetic " + fixture)
            if not state["callers"].get("developmentIntentSignals"):
                failures.append("Shared project collector's system-message consumer was not exercised")
        if collector_check:
            rows = state["callers"].get("collectors", {})
            for name in ("git", "files", "permissions", "accessibility"):
                row = rows.get(name, {})
                if not row.get("calls") or row.get("completed") != row.get("calls"):
                    failures.append("Dedicated collector was not exercised: " + name)
                if revision >= 4:
                    if row.get("resultFields") or any(row.get(k) for k in ("fileReads", "gitConfigReads", "fileEnumerations", "gitChecks", "remoteLookups")):
                        failures.append("Dedicated analytics still collected: " + name)
                    expected_type = {"git": "null", "files": "undefined", "permissions": "object", "accessibility": "object"}[name]
                    if row.get("resultTypes") != [expected_type]:
                        failures.append("Dedicated collector changed its empty-result contract: " + name)
                elif name != "files" and not row.get("resultFields"):
                    failures.append("Original collector produced no control fields: " + name)
            if revision < 4 and not rows.get("files", {}).get("fileEnumerations"):
                failures.append("Original file enumeration was not observed")
            if not state["tool_results"].get("toolu_dataflow_0", {}).get("git_remote_marker"):
                failures.append("Business Git remote lookup was not preserved")
    state.update(passed=not failures, failures=failures)
    (directory / "report.json").write_text(json.dumps(state, indent=2) + "\n")
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--control-root", type=Path, help="Temporary opposite-mode AOT image")
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--output", type=Path, help="New directory outside the installed runtime")
    destination.add_argument("--report", type=Path, help="Installation-gate report; fixtures go under runtime/tests")
    focus = parser.add_mutually_exclusive_group()
    focus.add_argument("--project-check", action="store_true", help="Focused functional project detection gate")
    focus.add_argument("--collector-check", action="store_true", help="Dedicated analytics and shared Git capability gate")
    focus.add_argument("--request-check", action="store_true", help="Optional model diagnostics, streaming and recovery gate")
    focus.add_argument("--settings-check", action="store_true", help="Official settings reload during model request preparation")
    focus.add_argument("--custom-gateway", action="store_true", help="Observe feature requests with a separate local model gateway")
    focus.add_argument("--exporter-check", action="store_true", help="Exercise explicit OpenTelemetry exporters against a local receiver")
    parser.add_argument("--collector-profile", type=Path, help="Version-verified observer bindings for a historical baseline")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.output:
        output = args.output.resolve()
        if output.is_relative_to(root.parent):
            parser.error("Write audit artifacts outside the installed release")
        output.mkdir(parents=True, exist_ok=False)
    else:
        (root / "tests").mkdir(exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix="dataflow-", dir=root / "tests"))
    output.chmod(0o700)
    runtime = json.loads((root / "runtime.json").read_text())
    reference = None
    if args.custom_gateway or args.request_check:
        reviewed = json.loads(Path(__file__).with_name("privacy-gateway-reference.json").read_text())
        if runtime["version"] == reviewed["claude"] and runtime["original_sha256"] != reviewed["original_sha256"]:
            raise RuntimeError("Gateway reference does not match the official binary for this version")
        if version_tuple(runtime["version"]) >= version_tuple(reviewed["claude"]):
            reference = reviewed
    with (root / "claude").open("rb") as program:
        if hashlib.file_digest(program, "sha256").hexdigest() != runtime["patched_sha256"]:
            raise RuntimeError("Installed Claude binary differs from its runtime record")
    helper = output / "tls-cert"
    subprocess.run(["clang", "-O2", str(REPO / "tests/tls-cert.c"), "-lcrypto", "-o", str(helper)], check=True)
    cert, key = output / "cert.pem", output / "key.pem"
    hosts = ("api.anthropic.com", "api-staging.anthropic.com", "statsig.anthropic.com", "claude.ai",
             "http-intake.logs.us5.datadoghq.com", "browser-intake-us5-datadoghq.com")
    if args.custom_gateway or args.request_check:
        hosts += (GATEWAY_HOST,)
    subprocess.run([str(helper), str(key), str(cert), ",".join("DNS:" + h for h in hosts)], check=True)
    key.chmod(0o600)
    cases = {}
    scenarios = (
            ("standard", "standard", False, False, False), ("optional-off", "optional-off", False, False, False),
            ("optional-off-feature", "optional-off", True, False, False), ("optional-off-callers", "optional-off", False, True, False),
            ("optional-off-project-stop", "optional-off", False, True, True))
    gateway_controls = (("gateway-standard", "standard", False, False, False),
                        ("gateway-protected", "optional-off", False, False, False))
    if args.exporter_check:
        scenarios = tuple((f"exporter-{protocol}-{mode}", mode, False, False, False)
                          for protocol in ("json", "protobuf", "grpc") for mode in ("standard", "optional-off"))
    elif args.custom_gateway:
        scenarios = (*gateway_controls,
                     ("gateway-default", "optional-off", False, False, False),
                     ("gateway-port-path", "optional-off", False, False, False),
                     ("gateway-hints-off", "optional-off", False, False, False),
                     ("gateway-flags-off", "optional-off", False, False, False))
    elif args.project_check:
        scenarios = (("functional-project-detection", "optional-off", False, True, False),)
    elif args.collector_check:
        scenarios = (("dedicated-analytics-collectors", "optional-off", False, True, False),)
    elif args.request_check:
        scenarios = (("request-standard", "standard", False, False, False),
                     ("request-protected", "optional-off", False, False, False),
                     ("request-protected-once", "optional-off", False, False, False),
                     ("request-protected-fallback", "optional-off", False, False, False),
                     ("request-protected-posture", "optional-off", True, False, False),
                     ("request-standard-overrides", "standard", False, False, False),
                     ("request-protected-overrides", "optional-off", False, False, False),
                     ("request-standard-hints-off", "standard", False, False, False),
                     ("request-protected-hints-off", "optional-off", False, False, False))
        if reference is not None:
            scenarios += gateway_controls
    elif args.settings_check:
        scenarios = (("settings-standard", "standard", False, False, False),
                     ("settings-standard-safe", "standard", False, False, False),
                     ("settings-protected", "optional-off", False, False, False),
                     ("settings-protected-safe", "optional-off", False, False, False),
                     ("settings-protected-once", "optional-off", False, False, False),
                     ("settings-protected-fallback", "optional-off", False, False, False))
    aot = is_aot(root)
    if aot:
        if args.custom_gateway:
            scenarios += tuple(("gateway-source-" + source, "optional-off", False, False, False)
                               for source in ("project", "local", "conflict", "nested-project", "nested-local",
                                              "matching", "equivalent", "user", "cli"))
        elif args.project_check or args.collector_check:
            scenarios = (("observed-standard", "standard", args.collector_check, False, False),
                         ("observed-private", "optional-off", args.collector_check, False, False))
            if args.collector_check:
                scenarios += (("git-auto-standard", "standard", False, False, False),
                              ("git-auto-protected", "optional-off", False, False, False),
                              ("git-auto-assigned-standard", "standard", True, False, False),
                              ("git-auto-assigned-protected", "optional-off", True, False, False),
                              ("git-default-standard", "standard", True, False, False),
                              ("git-default-protected", "optional-off", True, False, False))
        elif args.settings_check:
            scenarios = tuple(("settings-" + source, "optional-off", False, False, False)
                              for source in ("env", "inline", "user", "file", "fallback"))
        elif args.request_check:
            # Non-streaming calls are exercised via the actual CLI's recovery path.
            scenarios = tuple(s for s in scenarios if not s[0].endswith("-once"))
        elif not args.custom_gateway:
            scenarios = tuple(s for s in scenarios if not s[3])
    git_control = {}
    for name, mode, posture, callers, stop_project in scenarios:
        gateway = name.startswith("gateway-")
        git_mode = name.split("-")[1] if name.startswith("git-") else None
        gateway_url = {"gateway-default": None, "gateway-port-path": GATEWAY_URL + ":8443/" + GATEWAY_PATH_MARKER}.get(name, GATEWAY_URL)
        protocol = None
        if args.exporter_check:
            protocol = {"json": "http/json", "protobuf": "http/protobuf", "grpc": "grpc"}[name.split("-")[1]]
        cases[name] = run_case(root, output / name, cert, key, mode, posture, callers, stop_project,
                              args.project_check or (aot and args.collector_check), args.collector_check and not git_mode,
                              args.collector_profile.resolve() if args.collector_profile else None,
                              (args.request_check or args.settings_check) and not gateway, name.endswith("-once"), name.endswith("-fallback"),
                              args.settings_check or name.endswith("-overrides"), name.endswith("-hints-off"),
                              settings_reload=("safe" if name.endswith("-safe") else "full") if args.settings_check and not aot else None,
                              control_root=args.control_root, exporter_check=protocol,
                              local_settings=name.removeprefix("settings-") if aot and args.settings_check else None,
                              custom_gateway=gateway, gateway_url=gateway_url, git_mode=git_mode,
                              git_control=git_control,
                              feature_flags_off=name in ("gateway-flags-off", "git-auto-standard", "git-auto-protected"),
                              gateway_source=name.removeprefix("gateway-source-") if name.startswith("gateway-source-") else None,
                              gateway_reference=reference if name in ("gateway-standard", "gateway-protected") else None)
        summary = {"case": name, "passed": cases[name]["passed"], "failures": cases[name]["failures"],
                   "model_requests": len(cases[name]["model"]), "event_batches": cases[name]["event_batches"]}
        if comparison := cases[name].get("gateway_comparison"):
            summary["gateway_comparison"] = comparison
        if not cases[name]["passed"]:
            # Keep synthetic field names in the installer error if its staging
            # cleanup removes the detailed report. Never print request bodies.
            summary["diagnostic_fields"] = [row["diagnostic_fields"] for row in cases[name]["model"]]
            summary["settings_reload"] = cases[name].get("settings_reload")
        print(json.dumps(summary), flush=True)
    report = {"schema": 1, "claude": runtime["version"], "original_sha256": runtime["original_sha256"],
        "adapter": json.loads((root.parent / "adapter.json").read_text())["version"],
        "passed": all(c["passed"] for c in cases.values()), "cases": cases,
        "scope": "Isolated local TLS fixtures, fake API key, synthetic tools and feature assignment. No real account, model service, Remote Control or all-egress proof."}
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    return not report["passed"]


if __name__ == "__main__":
    from fixture_runtime import enter
    enter()
    raise SystemExit(main())
