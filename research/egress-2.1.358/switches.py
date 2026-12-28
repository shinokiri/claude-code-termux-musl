#!/usr/bin/env python3
"""Compare official environment switches in local fixtures. Run independently of installation gates."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from review import Observation, GATEWAY, aot_control, certificate, fixture_runtime, flow

FLAGS = ("DISABLE_TELEMETRY", "DO_NOT_TRACK", "DISABLE_GROWTHBOOK",
         "CLAUDE_CODE_DISABLE_FEATURE_FLAGS", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")


def scenarios():
    for mode in ("standard", "optional-off"):
        yield "oauth", mode, None, None
        for flag in FLAGS:
            yield "oauth", mode, flag, "1"
            if mode == "standard":
                yield "oauth", mode, flag, "0"
    for flag in (None, "DISABLE_TELEMETRY", "CLAUDE_CODE_DISABLE_FEATURE_FLAGS",
                 "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):
        yield "gateway", "standard", flag, "1" if flag else None


class SettingObservation(Observation):
    def __init__(self, profile, flag, value):
        super().__init__(profile)
        self.setting = {flag: value} if flag else {}

    def run(self, command, *, env, cwd, **options):
        env.update(self.setting)
        return super().run(command, env=env, cwd=cwd, **options)

    def measure(self, state):
        result = self.report(state)
        # The installer tests its own defaults with no global opt-outs, feature
        # fetch enabled, and a positive event control. Here these are variables.
        # Keep the original diagnostics and check precisely which ones differ.
        differences = set()
        if self.setting:
            if state["observer"]["broadFlags"]:
                differences.add("Expected privacy state was not observed")
            if self.profile != "gateway" and not state["features"]:
                differences.add("Feature evaluation path was not exercised")
            if state["mode"] == "standard" and state["event_batches"] == 0:
                differences.update(("Positive control did not receive original event reporting",
                                    "The standard control did not exercise both event types"))
        if (not result["observer_ready"] or set(result["failures"]) != differences or
                result["exit"] != 0 or not result["completed"] or self.counts["model"] != 3):
            raise RuntimeError("Invalid switch experiment: " + repr(result["failures"]))
        return {"mode": state["mode"], "setting": self.setting, "model_requests": self.counts["model"],
                "event_batches": state["event_batches"], "events": state["event_count"],
                "feature_queries": self.counts["features"], "gateway_host_and_port": any(self.features),
                "routes": dict(sorted(self.routes.items())), "first_request": self.first,
                "differences_from_default_checks": result["failures"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    root = parser.parse_args().root.resolve()
    fixture_runtime.enter()
    if not fixture_runtime.inside_guard():
        raise RuntimeError("Refusing unguarded measurements")
    runtime = json.loads((root / "runtime.json").read_text())
    if runtime["privacy_mode"] != "optional-off":
        parser.error("Run on a protected installation with its own temporary standard control")
    with tempfile.TemporaryDirectory(prefix="cli-switches-") as tmp, aot_control.reference(root, runtime) as images:
        folder = Path(tmp)
        cert, key = certificate(folder)
        cases = {}
        for profile, mode, flag, value in scenarios():
            name = " ".join((profile, mode, flag + "=" + value if flag else "control"))
            observer = SettingObservation(profile, flag, value)
            gateway = profile == "gateway"
            state = flow.run_case(root, folder / str(len(cases)), cert, key, mode, False,
                                  control_root=images["standard"], process_runner=observer.run,
                                  request_observer=observer.receive, custom_gateway=gateway,
                                  gateway_url=GATEWAY if gateway else None)
            cases[name] = observer.measure(state)
            print(name, "events", cases[name]["events"], "queries", cases[name]["feature_queries"],
                  file=sys.stderr, flush=True)
    print(json.dumps({"schema": 1, "claude": runtime["version"], "cases": cases}, indent=2))


if __name__ == "__main__":
    os.umask(0o077)
    main()
