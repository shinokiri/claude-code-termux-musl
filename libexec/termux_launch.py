#!/data/data/com.termux/files/usr/bin/python3
"""Launch Claude and its self-spawned processes across the Bionic/musl boundary."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys

APP = Path(__file__).resolve().parents[1]


def android_timezone():
    """Get Android's configured zone for a process that has no explicit TZ."""
    import ctypes
    import re
    try:
        read_property = ctypes.CDLL(None).__system_property_get
        read_property.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        read_property.restype = ctypes.c_int
        zone = ctypes.create_string_buffer(128)
        if read_property(b"persist.sys.timezone", zone) <= 0:
            return None
        name = zone.value.decode("ascii")
    except (ImportError, AttributeError, OSError, UnicodeError):
        return None
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)*", name):
        return name
    return None


def inherit_zone(env):
    if "TZ" not in env:
        zone = android_timezone()
        if zone:
            env["TZ"] = zone


def repair_previous_wrapper(installation, config_dir):
    """Only a pre-native manager can switch forward without migrating settings."""
    if config_dir != installation.get("config_dir"):
        return
    data = Path(installation["data_dir"])
    if (data / "previous/runtime/claude-dispatch").is_file():
        from termux_manage import migrate_legacy_settings
        migrate_legacy_settings(Path(config_dir), data)


def external_proxy(env):
    """Respect user proxies and discard endpoints owned by an old parent."""
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
    inherited = env.pop("CLAUDE_TERMUX_MANAGED_PROXY", None)
    if inherited:
        for key in keys:
            if env.get(key) == inherited:
                env.pop(key)
        env.pop("CLAUDE_CODE_PROXY_RESOLVES_HOSTS", None)
    if not any(env.get(key) for key in keys):
        fallback = env.get("ALL_PROXY") or env.get("all_proxy")
        if not fallback:
            return False
        if not fallback.startswith(("http://", "https://")):
            raise RuntimeError("For Claude Code, set HTTPS_PROXY to an HTTP CONNECT proxy; an ALL_PROXY-only SOCKS URL is unsupported")
        env["HTTP_PROXY"] = env["HTTPS_PROXY"] = fallback
    env["CLAUDE_CODE_PROXY_RESOLVES_HOSTS"] = "1"
    return True


def main(process_wrapper=False):
    manifest = APP / "installation.json"
    installation = json.loads(manifest.read_text()) if manifest.exists() else {}
    root = Path(os.environ.get("CLAUDE_TERMUX_ROOT", APP / ("runtime" if installation else "build/runtime"))).resolve()
    arguments = sys.argv[1:]
    if not process_wrapper and installation and arguments[:1] == ["update"]:
        command = APP / "bin/claude-termux-manage"
        os.execv(sys.executable, [sys.executable, str(command), "update", *arguments[1:]])
    if process_wrapper:
        if not arguments:
            raise RuntimeError("process wrapper requires a Claude binary and its arguments")
        if not (root / "claude").exists() or not os.path.samefile(root / "claude", arguments[0]):
            root = Path(arguments[0]).resolve().parent
    else:
        arguments = [str(root / "claude"), *arguments]
    prefix = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
    dns_mode = os.environ.get("CLAUDE_TERMUX_DNS_MODE", "native")
    if dns_mode not in ("native", "http-proxy"):
        raise RuntimeError("CLAUDE_TERMUX_DNS_MODE must be native or http-proxy")
    native_execution = (root / "libtermux-musl-compat.so").is_file()
    if native_execution and not os.access(root / "libtermux-bionic-exec.so", os.R_OK):
        raise RuntimeError("Bionic execution compatibility library is missing")
    required = ["claude"] if native_execution else ["claude", "claude-dispatch", "termux-shell"]
    if any(not os.access(root / name, os.X_OK) for name in required):
        sys.exit("claude-termux: run tools/prepare-runtime.py and tools/build-bridges.py first")
    if dns_mode == "native" and not os.access(root / ("libtermux-musl-compat.so" if native_execution else "libtermux-musl-dns.so"), os.R_OK):
        raise RuntimeError("Android DNS compatibility library is missing; rebuild bridges")
    env = dict(os.environ)
    inherit_zone(env)
    env.setdefault("CLAUDE_TERMUX_BIONIC_PRELOAD", env.get("LD_PRELOAD") or str(prefix / "lib/libtermux-exec-ld-preload.so"))
    env.setdefault("CLAUDE_TERMUX_BIONIC_LIBRARY_PATH", env.get("LD_LIBRARY_PATH", ""))
    env.setdefault("CLAUDE_CODE_SHELL", str(prefix / "bin/bash"))
    if native_execution:
        owned_wrappers = {str(APP / "bin/claude-process-wrapper")}
        if installation:
            owned_wrappers.add(str(Path(installation["data_dir"]) / "current/bin/claude-process-wrapper"))
        owned_wrappers |= {json.dumps([value]) for value in tuple(owned_wrappers)}
        if env.get("CLAUDE_CODE_PROCESS_WRAPPER") in owned_wrappers:
            env.pop("CLAUDE_CODE_PROCESS_WRAPPER")
        shell_prefix = env.get("CLAUDE_CODE_SHELL_PREFIX", "")
        if shell_prefix == str(root / "termux-shell") or (installation and shell_prefix.startswith(installation["data_dir"] + "/releases/") and shell_prefix.endswith("/runtime/termux-shell")):
            env.pop("CLAUDE_CODE_SHELL_PREFIX", None)
    if not native_execution:
        env.setdefault("CLAUDE_CODE_PROCESS_WRAPPER", str(APP / "bin/claude-process-wrapper"))
        env["CLAUDE_CODE_SHELL_PREFIX"] = str(root / "termux-shell")
    elif dns_mode == "http-proxy":
        # Explicit legacy transport needs a separately owned proxy for each
        # Claude child. Native DNS has no parent-owned resource to re-create.
        env.setdefault("CLAUDE_CODE_PROCESS_WRAPPER", str(APP / "bin/claude-process-wrapper"))
    env.update(DISABLE_AUTOUPDATER="1", DISABLE_UPDATES="1", CLAUDE_TERMUX_SESSION="1")
    env.setdefault("SSL_CERT_FILE", str(prefix / "etc/tls/cert.pem"))
    env.setdefault("CLAUDE_CONFIG_DIR", installation.get("config_dir", str(root / "config")))
    if native_execution and installation:
        repair_previous_wrapper(installation, env["CLAUDE_CONFIG_DIR"])
    env.setdefault("TMPDIR", str(root / "tmp"))
    env.setdefault("CLAUDE_CODE_TMPDIR", env["TMPDIR"])
    Path(env["CLAUDE_CODE_TMPDIR"]).mkdir(parents=True, exist_ok=True, mode=0o700)
    if native_execution and (root / "runtime.json").is_file():
        record = json.loads((root / "runtime.json").read_text())
        if record.get("privacy_mode") == "optional-off" and arguments[1:] not in (
                ["--version"], ["-v"], ["--help"], ["-h"]):
            from termux_request_settings import prepare
            prepare(arguments, env, Path.cwd())
    if not process_wrapper:
        try:
            from termux_monitor import start_monitor
            start_monitor(installation, sys.argv[1:])
        except (OSError, ValueError, RuntimeError):
            # Offline/disabled/broken update checks must never block starting.
            pass
    proxy = nullcontext()
    if not external_proxy(env) and dns_mode == "http-proxy" and env.get("CLAUDE_MUSL_NO_PROXY") != "1":
        from termux_proxy import diagnostic_proxy
        proxy = diagnostic_proxy(root, env, process_wrapper=process_wrapper)

    # Exec preserves the foreground TTY. Only the legacy Bionic dispatcher
    # requires the loader environment here. The native bridge restores it for tools.
    with proxy:
        if native_execution:
            env.pop("LD_PRELOAD", None)
            env.pop("LD_LIBRARY_PATH", None)
            return os.execve(str(root / "claude"), arguments, env)
        return os.execve(str(root / "claude-dispatch"), arguments, env)


def entry(process_wrapper=False):
    try:
        sys.exit(main(process_wrapper))
    except (OSError, RuntimeError) as error:
        sys.exit("claude-termux: " + str(error))
