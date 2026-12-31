"""Launch and supervise automatic updates. Only the manager performs downloads."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

DEFAULTS = {"automatic": True, "channel": "latest", "interval_seconds": 3600,
            "pinned_version": None, "paused": False}


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ValueError("Expected an exact numeric version, got " + repr(value))
    return tuple(int(part) for part in value.split("."))


def settings(data):
    saved = read_json(data / "update-settings.json", {})
    if not isinstance(saved, dict):
        raise ValueError("update-settings.json must be an object")
    value = dict(DEFAULTS, **saved)
    if value["channel"] not in ("latest", "stable"):
        raise ValueError("Update channel must be latest or stable")
    if type(value["automatic"]) is not bool or type(value["paused"]) is not bool:
        raise ValueError("automatic and paused must be booleans")
    if type(value["interval_seconds"]) is not int or not 60 <= value["interval_seconds"] <= 86400:
        raise ValueError("Update interval must be 60..86400 seconds")
    if value["pinned_version"] is not None:
        version(value["pinned_version"])
    return value


def due(data, now=None, *, options=None):
    if options is None:
        options = settings(data)
    if not options["automatic"] or options["paused"]:
        return False
    last = read_json(data / "update-status.json", {}).get("checked_at", 0)
    now = time.time() if now is None else now
    # A clock adjustment must not suppress checks indefinitely.
    return now < last or now - last >= options["interval_seconds"]


def process_identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19] if fields[0] != "Z" else None
    except (OSError, IndexError):
        return None


def start_monitor(installation, arguments):
    """No network or waiting on the foreground launch path."""
    if (not installation or not sys.stdin.isatty() or not sys.stdout.isatty()
            or os.environ.get("CLAUDE_TERMUX_SESSION") or os.environ.get("CLAUDE_TERMUX_ROOT")
            or os.environ.get("CLAUDE_TERMUX_AUTO_UPDATE") == "0"
            or os.environ.get("DISABLE_AUTOUPDATER") == "1" or os.environ.get("DISABLE_UPDATES") == "1"
            or any(arg in ("-p", "--print", "--version", "-v", "--help", "-h", "--init-only", "--bg") for arg in arguments)
            or arguments[:1] in (["auth"], ["daemon"], ["mcp"], ["doctor"], ["install"], ["plugin"])):
        return
    data = Path(installation["data_dir"])
    options = settings(data)
    if not options["automatic"] or options["paused"]:
        return
    last = read_json(data / "update-status.json", {})
    if last.get("privacy_hold"):
        print("Claude Termux: a newer official version awaits privacy verification; the verified version remains active. See claude-termux-manage updates.", file=sys.stderr)
    elif last.get("result") in ("failed", "partial"):
        print("Claude Termux: the last update was incomplete; run claude-termux-manage updates for details.", file=sys.stderr)
    identity = process_identity(os.getpid())
    if identity is None:
        return
    env = dict(os.environ)
    # A detached updater needs no model credentials or parent-owned DNS proxy.
    inherited = env.pop("CLAUDE_TERMUX_MANAGED_PROXY", None)
    for key in list(env):
        if key.startswith(("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDE_CONFIG_")) or (inherited and env[key] == inherited):
            env.pop(key)
    env["CLAUDE_TERMUX_AUTO_UPDATE"] = "0"
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--watch", str(data),
                      "--parent", str(os.getpid()), "--identity", identity],
                     cwd=data, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def cleanup_pending(data):
    releases = data / "releases"
    current = (data / "current").resolve()
    return (data / "previous").is_symlink() or (releases.is_dir() and any(
        path.is_dir() and not path.is_symlink() and path.resolve() != current for path in releases.iterdir()))


def watch(data, parent, identity):
    # A small watcher follows each top-level interactive session. Shared due
    # timestamps and a nonblocking installation lock deduplicate actual work.
    try:
        while process_identity(parent) == identity:
            try:
                options = settings(data)
                if not options["automatic"]:
                    return
                command = [sys.executable, str(data / "current/bin/claude-termux-manage")]
                if due(data, options=options):
                    subprocess.run([*command, "_auto-update", "--data-dir", str(data)], timeout=1200)
                elif cleanup_pending(data):
                    subprocess.run([*command, "_gc", "--data-dir", str(data)], timeout=60)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                # A failed attempt is reported by the manager; never affect Claude.
                pass
            time.sleep(30)
    finally:
        # One local-only pass after the foreground process releases its lease.
        # Remaining background holders are checked again by a later session.
        try:
            if cleanup_pending(data):
                subprocess.run([sys.executable, str(data / "current/bin/claude-termux-manage"),
                                "_gc", "--data-dir", str(data)], timeout=60)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", type=Path, required=True)
    parser.add_argument("--parent", type=int, required=True)
    parser.add_argument("--identity", required=True)
    args = parser.parse_args()
    watch(args.watch, args.parent, args.identity)
