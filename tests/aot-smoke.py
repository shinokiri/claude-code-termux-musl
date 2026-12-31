#!/usr/bin/env python3
"""Direct checks against the installed ARM64 AOT program, without JS preloading."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import fixture_runtime

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "libexec"))
import termux_aot


def startup(command, env, cwd, version):
    result = subprocess.run(command, env=env, cwd=cwd, capture_output=True, timeout=12)
    if result.returncode or result.stdout.strip() != (version + " (Claude Code)").encode():
        raise RuntimeError("Unexpected Claude startup: " + repr((result.returncode, result.stdout[:120], result.stderr[:240])))


def shared_lease(pid, lease):
    """A manager or an unrelated session can already own the global lock."""
    proc = Path("/proc", str(pid))
    held = []
    for fd in (proc / "fd").iterdir():
        try:
            if fd.samefile(lease):
                held.append(fd.name)
        except FileNotFoundError:
            continue
    if len(held) > 1:
        raise RuntimeError("Expected a single lease descriptor")
    if not held:
        return False
    info = (proc / "fdinfo" / held[0]).read_text()
    return any(line.startswith("lock:") and line.split()[2:5] == ["FLOCK", "ADVISORY", "READ"]
               for line in info.splitlines())


def lease_check(root, run, env, record):
    lease = root / "release.lease"
    argv = [str(root / "claude"), "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
    installed = (root.parent / "files.json").is_file()
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          cwd=run, env=env) as process:
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Waiting Claude exited: " + process.stderr.read()[-300:].decode(errors="replace"))
                if shared_lease(process.pid, lease):
                    break
                time.sleep(0.04)
            else:
                raise RuntimeError("Claude did not hold its release lease")
            with lease.open("rb") as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise RuntimeError("Claude's shared lease did not block cleanup")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    # Only an unpublished candidate can safely simulate GC. An installed
    # release is protected by the manager itself and may serve other clients.
    result = {"descriptors": 1, "locked_while_running": True, "exclusive_cleanup_blocks_start": None,
              "released_after_exit": None, "scope": "installed" if installed else "candidate"}
    if not installed:
        with lease.open("rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused = subprocess.run([str(root / "claude"), "--version"], env=env, cwd=run,
                                     capture_output=True, timeout=8)
            if refused.returncode != 78 or b"release lease unavailable" not in refused.stderr:
                raise RuntimeError("Exclusive cleanup lease did not prevent startup")
        result.update(released_after_exit=True, exclusive_cleanup_blocks_start=True)
    startup([str(root / "claude"), "--version"], env, run, record["version"])
    return result


def native_check(root, run, env, record):
    driver = run / "exec-driver"
    subprocess.run(["clang", "-O2", "-Wall", "-Wextra", "-Werror", str(REPO / "tests/native-exec-driver.c"),
                    "-o", str(driver)], check=True)
    cases = []
    for api in ("execve", "execv", "execvp", "execvpe", "execl", "execlp", "execle", "fexecve"):
        target = "claude" if api in ("execvp", "execvpe", "execlp") else str(root / "claude")
        child = dict(env, LD_PRELOAD=str(root / "libtermux-bionic-exec.so"), PATH=str(root) + ":" + env["PATH"])
        startup([str(driver), api, target], child, run, record["version"])
        cases.append(api)
    for name in ("ugrep", "bfs"):
        result = subprocess.run([name, "--version"], executable=str(root / "claude"), env=env, cwd=run,
                                timeout=10, capture_output=True, text=True)
        if result.returncode or not any(value in result.stdout.lower()
                                         for value in (("ugrep", "ripgrep") if name == "ugrep" else ("bfs",))):
            raise RuntimeError("Bundled tool failed: " + name + " " + result.stdout[:120])
    return {"exec_family": cases, "target": "Claude AOT", "builtin_argv0": ["ugrep", "bfs"]}


def wrapper_check(root, run, env, record):
    binary = str(root / "claude")
    env["CLAUDE_TERMUX_ROOT"] = str(root)
    for entry in ((str(REPO / "bin/claude-process-wrapper"), binary), (str(REPO / "bin/claude-termux"),)):
        startup([*entry, "--version"], env, run, record["version"])
    return {"wrapper": True, "launcher": True}


def image_check(root, run, env, record):
    termux_aot.verify(root, record)
    program = str(root / "claude")
    preload = run / "ignored.mjs"
    touched = run / "unexpected"
    preload.write_text("import fs from 'node:fs';fs.writeFileSync(" + json.dumps(str(touched)) + ",'unexpected');")
    startup([program, "--version"], dict(env, BUN_OPTIONS="--preload " + str(preload)), run, record["version"])
    if touched.exists():
        raise RuntimeError("The AOT executable unexpectedly accepted an environment preload")
    other = "standard" if record["privacy_mode"] == "optional-off" else "optional-off"
    mismatch = subprocess.run([program, "--version"], env=dict(env, CLAUDE_TERMUX_PRIVACY=other),
                              cwd=run, capture_output=True, timeout=12)
    if mismatch.returncode != 78 or b"does not match" not in mismatch.stderr:
        raise RuntimeError("An executable accepted a mismatched reporting mode")
    image = termux_aot.IMAGES[record["version"]]
    return {"mode": record["privacy_mode"], "profile_sha256": image.profile_sha256,
            "sites": image.site_count, "mismatch_rejected": True, "preload_ignored": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--check", choices=("lease", "native", "wrapper", "image"), required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    record = json.loads((root / "runtime.json").read_text())
    with tempfile.TemporaryDirectory(prefix="claude-aot-") as directory:
        run = Path(directory)
        env = fixture_runtime.environment(run)
        env.pop("LD_LIBRARY_PATH", None)
        env.pop("LD_PRELOAD", None)
        env.update(CLAUDE_TERMUX_PRIVACY=record["privacy_mode"], CLAUDE_CONFIG_DIR=str(run / "config"),
                   TMPDIR=str(run), CLAUDE_CODE_TMPDIR=str(run), DISABLE_AUTOUPDATER="1", DISABLE_UPDATES="1",
                   ANTHROPIC_API_KEY="synthetic-local-only", ANTHROPIC_BASE_URL="http://127.0.0.1:1",
                   CLAUDE_TERMUX_DNS_SOCKET=str(run / "no-dns"))
        report = {"lease": lease_check, "native": native_check, "wrapper": wrapper_check,
                  "image": image_check}[args.check](root, run, env, record)
        report.update(passed=True, version=record["version"])
        args.report.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report))


if __name__ == "__main__":
    fixture_runtime.enter()
    main()
