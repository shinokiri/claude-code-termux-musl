"""Install and switch complete, tested Claude Code releases on Termux."""
import argparse
from contextlib import contextmanager
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import termux_privacy as privacy
from termux_trust import UpdateTrustError

APP = Path(__file__).resolve().parents[1]
BINARIES = ("claude-termux", "claude-process-wrapper", "claude-termux-manage")
_ANY_CONTENT = object()


def read_json(path):
    return json.loads(path.read_text())


def optional_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def atomic_write(path, content, *, expected=_ANY_CONTENT):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not _ANY_CONTENT and optional_bytes(path) != expected:
            return False
        temporary.replace(path)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def atomic_json(path, value):
    atomic_write(path, json_bytes(value))


def atomic_link(path, target):
    temporary = path.with_name(path.name + ".new-" + uuid.uuid4().hex[:8])
    try:
        temporary.symlink_to(target)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def preparer():
    spec = importlib.util.spec_from_file_location("prepare_runtime", APP / "tools/prepare-runtime.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def defaults():
    manifest = APP / "installation.json"
    if manifest.exists():
        return read_json(manifest)
    home = Path.home()
    return {
        "data_dir": str(Path(os.environ.get("XDG_DATA_HOME", home / ".local/share")) / "claude-termux"),
        "config_dir": os.environ.get("CLAUDE_CONFIG_DIR") or None,
        "bin_dir": str(home / ".local/bin"),
    }


def config_directory(requested, current):
    """Keep the active profile on reinstall. Only a new install chooses a default."""
    if requested is not None:
        return requested.expanduser().resolve()
    if current is not None:
        return Path(read_json(current / "installation.json")["config_dir"])
    return (Path.home() / ".claude").resolve()


def release_at(data, name, required=True):
    pointer = data / name
    if not os.path.lexists(pointer) and not required:
        return None
    if not pointer.is_symlink():
        raise RuntimeError(str(pointer) + " is not a managed release link")
    release = pointer.resolve(strict=True)
    if release.parent != (data / "releases").resolve() or not (release / "installation.json").is_file():
        raise RuntimeError("Release link points outside this installation: " + str(pointer))
    return release


def validate_release(release):
    prepare = preparer()
    manifest = read_json(release / "installation.json")
    runtime = release / "runtime"
    record = read_json(runtime / "runtime.json")
    if Path(manifest["data_dir"]).resolve() != release.parent.parent or record.get("root") != str(runtime):
        raise RuntimeError("Release was moved; reinstall at its final path")
    for name, expected in read_json(release / "files.json").items():
        if prepare.digest(release / name).hex() != expected:
            raise RuntimeError("Installed file checksum mismatch: " + name)
    return record


def check_requirements():
    if os.uname().machine != "aarch64" or not Path("/data/data/com.termux/files/usr").is_dir():
        raise RuntimeError("This adapter supports ARM64 Termux only")
    api = subprocess.check_output(["/system/bin/getprop", "ro.build.version.sdk"], text=True).strip()
    if not api.isdecimal() or int(api) < 29:
        raise RuntimeError("Native Android DNS requires Android 10 / API 29 or later")
    required = ("python3", "clang", "clang++", "git", "bash", "node", "curl", "grep", "find")
    missing = [name for name in required if not shutil.which(name)]
    if missing:
        raise RuntimeError("Missing build/test tools: " + ", ".join(missing))
    prefix = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
    for name in ("lib/libtermux-exec-ld-preload.so", "etc/tls/cert.pem", "include/openssl/x509.h", "lib/libcrypto.so"):
        if not (prefix / name).is_file():
            raise RuntimeError("Missing Termux runtime dependency: " + str(prefix / name))
    fixture_runner().check_capability()


def fixture_runner():
    spec = importlib.util.spec_from_file_location("fixture_runtime", APP / "tests/fixture_runtime.py")
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    return fixture


def wrapper_value(data):
    path = str(data / "current/bin/claude-process-wrapper")
    return json.dumps([path]) if any(c.isspace() for c in path) else path


def parse_settings(content, data, native):
    settings = json.loads(content) if content is not None else {}
    if not isinstance(settings, dict) or not isinstance(settings.get("env", {}), dict):
        raise RuntimeError("Claude settings.json must be an object with an object env block")
    expected = wrapper_value(data)
    for existing in (settings.get("env", {}).get("CLAUDE_CODE_PROCESS_WRAPPER"), settings.get("processWrapper"), os.environ.get("CLAUDE_CODE_PROCESS_WRAPPER")):
        if not native and existing and existing != expected:
            raise RuntimeError("An existing Claude process wrapper is configured; reconcile it before installing this adapter")
    return settings


def check_settings(config, data, native=True):
    return parse_settings(optional_bytes(config / "settings.json"), data, native)


def execution_settings(settings, data, native):
    """Migrate only values owned by this installation; retain all privacy flags."""
    settings = json.loads(json.dumps(settings))
    expected = wrapper_value(data)
    if native:
        if settings.get("env", {}).get("CLAUDE_CODE_PROCESS_WRAPPER") == expected:
            del settings["env"]["CLAUDE_CODE_PROCESS_WRAPPER"]
        if settings.get("processWrapper") == expected:
            del settings["processWrapper"]
    else:
        settings.setdefault("env", {})["CLAUDE_CODE_PROCESS_WRAPPER"] = expected
    return settings


def write_execution_settings(config, data, native, *, create_missing=False):
    path = (config / "settings.json").resolve()
    previous = optional_bytes(path)
    settings = parse_settings(previous, data, native)
    desired = execution_settings(settings, data, native)
    if desired == settings and (previous is not None or not create_missing):
        return None
    content = json_bytes(desired)
    if not atomic_write(path, content, expected=previous):
        raise RuntimeError("Claude settings changed during migration; retry with the current settings")
    return path, previous, content


def migrate_legacy_settings(config, data):
    """Finish migration after a 1.1 manager rolls forward to a native release.

    New installers migrate before promotion. This path only repairs the exact
    owned legacy value, and never waits for an update holding the install lock.
    """
    settings = check_settings(config, data)
    if execution_settings(settings, data, True) == settings:
        return
    with (data / "install.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        write_execution_settings(config, data, native=True)


def command_links(data, bin_dir):
    return {bin_dir / "claude": data / "current/bin/claude-termux",
            bin_dir / "claude-termux-manage": data / "current/bin/claude-termux-manage"}


def existing_command_link(path, target):
    if not os.path.lexists(path):
        return None
    if path.is_symlink():
        previous = path.readlink()
        if previous == target or path.resolve() == APP / "bin/claude-termux":
            return previous
    raise RuntimeError("Existing command belongs to another installation: " + str(path))


def check_links(data, bin_dir):
    for path, target in command_links(data, bin_dir).items():
        existing_command_link(path, target)


@contextmanager
def prepare_command_links(data, bin_dir):
    changes = []
    try:
        for path, target in command_links(data, bin_dir).items():
            previous = existing_command_link(path, target)
            if previous == target:
                continue
            if previous is None:
                path.symlink_to(target)
            else:
                atomic_link(path, target)
            changes.append((path, target, previous))
        yield
    except BaseException:
        for path, target, previous in reversed(changes):
            if path.is_symlink() and path.readlink() == target:
                if previous is None:
                    path.unlink()
                else:
                    atomic_link(path, previous)
        raise


def source_files():
    # Explicit source list: never copy a checkout's runtime, Git directory,
    # credentials, downloaded binaries, or arbitrary untracked files.
    files = ["README.md", "LICENSE", "adapter.json"]
    files += [str(path.relative_to(APP)) for path in sorted((APP / "docs").glob("*.md"))]
    files += ["docs/audits/2.1.296-dataflow.json", "docs/audits/2.1.296-project-privacy.json", "docs/audits/2.1.296-collector-privacy.json", "docs/audits/2.1.296-request-privacy.json"]
    files += ["docs/audits/2.1.296-tool-timing.json"]
    files += ["docs/audits/2.1.296-artifact-privacy.json"]
    files += ["docs/audits/2.1.301-privacy-update.json"]
    files += ["docs/audits/2.1.303-privacy-update.json"]
    files += ["docs/audits/2.1.303-settings-reload.json"]
    files += ["docs/audits/2.1.310-privacy-update.json"]
    files += ["docs/audits/2.1.316-privacy-update.json"]
    files += ["docs/audits/2.1.317-privacy-update.json"]
    files += ["docs/audits/2.1.321-privacy-update.json"]
    files += ["docs/audits/2.1.326-privacy-update.json"]
    files += ["docs/audits/2.1.330-privacy-update.json"]
    files += ["docs/audits/2.1.335-privacy-update.json", "docs/audits/2.1.346-privacy-update.json"]
    files += ["docs/audits/2.1.354-privacy-update.json"]
    files += ["docs/audits/2.1.358-privacy-update.json"]
    files += ["bin/" + name for name in BINARIES]
    files += ["libexec/" + name for name in ("termux-exec.c", "termux-http-proxy.c", "termux-musl-dns.c", "termux-musl-resolver.c", "termux_launch.py", "termux_manage.py", "termux_monitor.py", "termux_update.py", "termux_proxy.py", "termux_storage.py")]
    files += ["libexec/" + name for name in ("termux-privacy.c", "termux_aot.py", "termux_request_settings.py", "termux_route.py", "termux-privacy.mjs", "termux-privacy-network.cjs", "privacy-profile.json", "termux_privacy.py")]
    files += ["libexec/" + name for name in ("termux_trust.py", "release-signature.cjs", "release-keys.json")]
    files += ["libexec/termux-privacy-profile.mjs", "libexec/termux-privacy-project.mjs", "libexec/termux-privacy-requests.mjs"]
    files += [str(path.relative_to(APP)) for path in sorted((APP / "libexec/privacy-profiles").glob("*.json"))]
    files += ["tools/" + name for name in ("prepare-runtime.py", "patch-runtime.py", "build-bridges.py", "install-user.py")]
    files += ["tests/" + name for name in ("native-exec-smoke.py", "native-exec-probe.mjs", "native-exec-driver.c", "device-smoke.py", "proxy-smoke.py", "process-wrapper-smoke.py", "dns-smoke.py", "dns-probe.mjs", "dns-worker.mjs", "network-smoke.py", "network-probe.mjs", "tls-cert.c")]
    files += ["tests/" + name for name in ("privacy-smoke.py", "privacy-probe.mjs", "privacy-plugin.mjs", "privacy-project.mjs", "privacy-collectors.mjs", "privacy-requests.mjs", "privacy-artifacts.mjs", "privacy-query-probe.mjs", "privacy-receiver.cjs", "privacy-worker.mjs", "privacy-child.mjs")]
    files += ["tests/release-lease-smoke.py", "tests/privacy-settings-probe.mjs", "tests/aot_observe.py", "tests/aot_control.py", "tests/aot-smoke.py"]
    files += ["tests/fixture_runtime.py", "tests/fixture-guard.c"]
    files += ["tests/privacy-dataflow.py", "tests/privacy-caller-probe.mjs", "tests/privacy-dataflow-profile.json"]
    files += ["tests/privacy-gateway-reference.json"]
    return files


def snapshot(release, installation):
    files = source_files()
    for name in files:
        destination = release / name
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(APP / name, destination)
    atomic_json(release / "installation.json", installation)


def accept(release):
    """Exercise the real candidate before any live release pointer changes."""
    runtime = release / "runtime"
    record = read_json(runtime / "runtime.json")
    installation = read_json(release / "installation.json")
    data = Path(installation["data_dir"])
    mode = privacy.read_mode(data)
    if not (release / "files.json").exists():
        mode = installation.get("privacy_mode", mode)
    privacy.require_support(release, mode, record)
    preparer().check_runtime(runtime / "claude", runtime, record["version"])
    if record.get("privacy") == "aot-arm64-v1":
        spec = importlib.util.spec_from_file_location("aot_control", APP / "tests/aot_control.py")
        control = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(control)
        with control.reference(runtime, record) as images:
            return accept_aot(release, record, images)
    native_execution = record.get("execution") == "native-v1"
    native = native_execution or (runtime / "libtermux-musl-dns.so").is_file()
    proxy_options = [] if native else ["--with-proxy"]
    checks = [("tools", "device-smoke.py", proxy_options),
              ("self_spawn_tools", "device-smoke.py", [*proxy_options, "--process-wrapper"]),
              ("background_tools", "device-smoke.py", [*proxy_options, "--background"]),
              ("process_wrapper", "process-wrapper-smoke.py", [])]
    if native:
        checks.insert(0, ("network", "network-smoke.py", []))
        checks.insert(0, ("dns", "dns-smoke.py", []))
    if native_execution:
        checks.insert(0, ("native_execution", "native-exec-smoke.py", []))
    if record.get("release_lease") == 1:
        checks.insert(0, ("release_lease", "release-lease-smoke.py", []))
    if privacy.supported(release, record):
        checks += [("privacy", "privacy-smoke.py", []),
                   ("privacy_project", "privacy-dataflow.py", ["--project-check"]),
                   ("privacy_collectors", "privacy-dataflow.py", ["--collector-check"]),
                   ("privacy_requests", "privacy-dataflow.py", ["--request-check"]),
                   ("privacy_settings", "privacy-dataflow.py", ["--settings-check"]),
                   ("privacy_raw_body_control", "device-smoke.py", ["--raw-body-test"]),
                   ("privacy_tools", "device-smoke.py", ["--privacy", "optional-off"]),
                   ("privacy_background", "device-smoke.py", ["--privacy", "optional-off", "--background"])]
    return run_checks(release, record, [(name, script, options, runtime) for name, script, options in checks])


def accept_aot(release, record, images):
    runtime = release / "runtime"
    standard, protected = images["standard"], images["optional-off"]
    alternate = protected if runtime == standard else standard
    private = ["--privacy", "optional-off"]
    checks = [
        ("release_lease", "aot-smoke.py", ["--check", "lease"], runtime),
        ("native_execution", "aot-smoke.py", ["--check", "native"], runtime),
        ("network", "network-smoke.py", [], runtime),
        ("tools", "device-smoke.py", [], standard),
        ("self_spawn_tools", "device-smoke.py", [*private, "--process-wrapper"], protected),
        ("background_tools", "device-smoke.py", ["--background"], standard),
        ("process_wrapper", "aot-smoke.py", ["--check", "wrapper"], runtime),
        ("privacy", "aot-smoke.py", ["--check", "image"], runtime),
        ("privacy_raw_body_control", "device-smoke.py", ["--raw-body-test"], standard),
        ("privacy_tools", "device-smoke.py", private, protected),
        ("privacy_background", "device-smoke.py", [*private, "--background"], protected),
    ]
    for name, flag in (("project", "project-check"), ("collectors", "collector-check"),
                       ("requests", "request-check"), ("settings", "settings-check"),
                       ("exporters", "exporter-check"), ("gateway", "custom-gateway")):
        checks.append(("privacy_" + name, "privacy-dataflow.py", ["--control-root", str(alternate), "--" + flag], runtime))
    run_checks(release, record, checks)


def run_checks(release, record, checks):
    reports = {}
    fixture = fixture_runner()
    for name, script, options, runtime in checks:
        # Never read a stale result or publish a partial recheck. Older
        # rollback targets also support --report, with no extra arguments.
        with tempfile.TemporaryDirectory(prefix="claude-check-") as directory:
            report = Path(directory) / (name + ".json")
            command = [sys.executable, str(release / "tests" / script), "--root", str(runtime),
                       "--report", str(report), *options]
            timeout = 240 if script == "privacy-dataflow.py" else 120
            result = fixture.run(command, capture_output=True, text=True, timeout=timeout)
            if result.returncode:
                raise RuntimeError("Candidate rejected by " + name + ":\n" + result.stdout[-6000:] + result.stderr[-2000:])
            if not result.fixture.get("ready") or not result.fixture.get("all_descendants_reaped"):
                raise RuntimeError("Candidate test lacks a completed fixture boundary: " + name)
            reports[name] = read_json(report)
            reports[name]["fixture"] = result.fixture
        print("Passed:", name, flush=True)
    atomic_json(release / "acceptance.json", {"version": record["version"], "tested_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "real_model": False, "checks": reports})


def seal(release):
    prepare = preparer()
    files = {}
    for path in sorted(release.rglob("*")):
        relative = path.relative_to(release)
        if not path.is_file() or "__pycache__" in relative.parts:
            continue
        if relative.parts[0] == "runtime" and str(relative) not in (
            "runtime/claude", "runtime/claude-dispatch", "runtime/termux-shell", "runtime/termux-http-proxy", "runtime/libtermux-musl-dns.so", "runtime/libtermux-musl-compat.so", "runtime/libtermux-bionic-exec.so", "runtime/lib/ld-musl-aarch64.so.1", "runtime/runtime.json"):
            continue
        if str(relative) not in ("files.json", "acceptance.json"):
            files[str(relative)] = prepare.digest(path).hex()
    atomic_json(release / "files.json", files)


def promote(data, release, validator=accept):
    validator(release)
    old = release_at(data, "current", required=False)
    prior = (data / "previous").readlink() if (data / "previous").is_symlink() else None
    rotated = old and old != release
    try:
        if rotated:
            atomic_link(data / "previous", old.relative_to(data))
        atomic_link(data / "current", release.relative_to(data))
    except Exception:
        if rotated:
            if prior is None:
                (data / "previous").unlink(missing_ok=True)
            else:
                atomic_link(data / "previous", prior)
        raise


def promote_with_settings(data, release, config, *, native):
    validate_release(release)
    # Hashing the runtime can take seconds. Read the user's settings afterwards.
    change = write_execution_settings(config, data, native, create_missing=True)
    try:
        promote(data, release, validator=lambda _: None)
    except Exception:
        if change is not None:
            path, previous, written = change
            if previous is None:
                if optional_bytes(path) == written:
                    path.unlink(missing_ok=True)
            else:
                atomic_write(path, previous, expected=written)
        raise


@contextmanager
def install_preference(data, before, selected):
    """Change the preference only for a validated, explicit reinstall."""
    if privacy.read_mode(data) != before:
        raise RuntimeError("Reporting preference changed during the install; keeping the current release")
    if before == selected:
        yield
        return
    path = data / "privacy-mode"
    original, updated = optional_bytes(path), (selected + "\n").encode()
    if not atomic_write(path, updated, expected=original):
        raise RuntimeError("Reporting preference changed during the install")
    try:
        yield
    except BaseException:
        if original is None:
            if optional_bytes(path) == updated:
                path.unlink(missing_ok=True)
        else:
            atomic_write(path, original, expected=updated)
        raise


def install(data, config, bin_dir, version, *, requested_mode=None):
    check_requirements()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise RuntimeError("Specify an exact numeric Claude Code version")
    previous_mode = privacy.read_mode(data)
    mode = requested_mode if requested_mode is not None else previous_mode
    profile = privacy.profiles(APP).get(version, {})
    if requested_mode is not None and (mode not in privacy.MODES or profile.get("runtime") != "aot-arm64-v1"):
        raise RuntimeError("--privacy is for an installation with a reviewed AOT reporting profile")
    if mode == "optional-off" and not profile:
        raise RuntimeError("Requested Claude version has no verified optional-off profile; no download or build started")
    check_links(data, bin_dir)
    check_settings(config, data)
    current = release_at(data, "current", required=False)
    if current:
        stored = read_json(current / "installation.json")
        if stored["config_dir"] != str(config) or stored["bin_dir"] != str(bin_dir):
            raise RuntimeError("Keep this installation's existing config and bin directories when updating")
    if (data / "releases").is_dir():
        from termux_storage import collect
        atomic_json(data / "gc-status.json", collect(data, apply=True))
    required = 800 if profile.get("runtime") == "aot-arm64-v1" else 512
    if shutil.disk_usage(data).free < required * 1024 * 1024:
        raise RuntimeError(f"At least {required} MiB of free space is required to stage an update; the current version was kept")
    release = data / "releases" / (version + "-" + uuid.uuid4().hex[:10])
    release.mkdir(parents=True, mode=0o700)
    installed = False
    try:
        installation = {"schema": 1, "data_dir": str(data), "config_dir": str(config), "bin_dir": str(bin_dir)}
        if profile.get("runtime") == "aot-arm64-v1":
            installation["privacy_mode"] = mode
        snapshot(release, installation)
        privacy.select_profile(release, version)
        runtime = release / "runtime"
        runtime.mkdir(mode=0o700)
        preparer().prepare(runtime, version, shared=data / "cache")
        accept(release)
        seal(release)
        config.mkdir(parents=True, exist_ok=True, mode=0o700)
        bin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with prepare_command_links(data, bin_dir), install_preference(data, previous_mode, mode):
            promote_with_settings(data, release, config, native=True)
            installed = True
        from termux_storage import collect
        # A pre-1.7.5 parent updater has no Python lease and still needs its
        # own preparer to validate our result. Keep it until the lock handoff
        # completes; a separate collection after the command removes it.
        try:
            atomic_json(data / "gc-status.json", collect(data, apply=True, protected=[current] if current else []))
        except (OSError, ValueError, RuntimeError) as error:
            print("Old-release cleanup deferred:", error, file=sys.stderr)
        print("Installed Claude Code", version, "at", release)
        print("Configuration:", config)
        print("Command:", bin_dir / "claude")
        if bin_dir not in [Path(p).absolute() for p in os.get_exec_path() if p]:
            print("This bin directory is not in PATH. Use the absolute command path or add the directory to your shell PATH.")
    finally:
        if not installed:
            shutil.rmtree(release)


def rollback(data):
    current = release_at(data, "current")
    previous = release_at(data, "previous")
    validate_release(previous)
    # Recheck tools: a changed Termux environment may also affect older builds.
    accept(previous)
    manifest = read_json(previous / "installation.json")
    config = Path(manifest["config_dir"])
    native = read_json(previous / "runtime/runtime.json").get("execution") == "native-v1"
    promote_with_settings(data, previous, config, native=native)
    print("Rolled back to", read_json(previous / "runtime/runtime.json")["version"])


def doctor(data):
    import termux_update as updates
    release = release_at(data, "current")
    record = validate_release(release)
    installation = read_json(release / "installation.json")
    config = Path(installation["config_dir"])
    bin_dir = Path(installation["bin_dir"])
    native = record.get("execution") == "native-v1"
    settings = check_settings(config, data, native=native)
    if not native and settings.get("env", {}).get("CLAUDE_CODE_PROCESS_WRAPPER") != wrapper_value(data):
        raise RuntimeError("The persistent process-wrapper setting is missing")
    for path, target in command_links(data, bin_dir).items():
        if not path.is_symlink() or path.readlink() != target:
            raise RuntimeError("Command link needs repair: " + str(path))
    preparer().check_runtime(release / "runtime/claude", release / "runtime", record["version"])
    report = {"version": record["version"], "release": str(release), "config_dir": str(config),
              "default_dns": "native Android resolver" if native or (release / "runtime/libtermux-musl-dns.so").is_file() else "HTTP CONNECT helper",
              "execution": "native ELF dependency" if native else "legacy wrappers",
              "file_integrity": "passed", "startup": "passed", "command_links": "passed", "process_wrapper_setting": "not required" if native else "passed",
              "previous": str(release_at(data, "previous", required=False) or "none"),
              "real_account_tested": False, "updates": updates.status(data), "privacy": privacy.status(data, release)}
    print(json.dumps(report, indent=2))


def main():
    import termux_update as updates
    values = defaults()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("install", "update", "rollback", "doctor", "test", "updates", "auto-update", "_auto-update", "privacy", "gc", "_gc"))
    parser.add_argument("mode", nargs="?", choices=("on", "off", "standard", "optional-off", "status"))
    parser.add_argument("--data-dir", type=Path, default=values["data_dir"])
    parser.add_argument("--config-dir", type=Path, default=values["config_dir"])
    parser.add_argument("--bin-dir", type=Path, default=values["bin_dir"])
    parser.add_argument("--version")
    parser.add_argument("--privacy", choices=privacy.MODES, help="Choose a reporting mode at AOT installation time")
    parser.add_argument("--channel", choices=("latest", "stable"))
    parser.add_argument("--check", action="store_true", help="Check available updates without installing")
    parser.add_argument("--apply", action="store_true", help="Remove eligible inactive releases (gc only)")
    parser.add_argument("--with-proxy", action="store_true", help="Also build and test the diagnostic proxy (test only)")
    parser.add_argument("--interval", type=int, help="Seconds between automatic checks (60..86400)")
    parser.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    cleanup_after = args.command in ("install", "update", "_auto-update", "rollback") and not args.check and args.lock_fd is None
    if args.privacy and args.command != "install":
        parser.error("--privacy is only valid for install")
    if args.apply and args.command != "gc":
        parser.error("--apply is only valid for gc")
    if args.with_proxy and args.command != "test":
        parser.error("--with-proxy is only valid for test")
    data, bin_dir = [p.expanduser().resolve() for p in (args.data_dir, args.bin_dir)]
    if args.command == "auto-update" and args.mode not in ("on", "off"):
        parser.error("auto-update requires on or off")
    if args.command == "privacy" and args.mode not in (None, "status", "standard", "optional-off"):
        parser.error("privacy accepts status, standard or optional-off")
    if args.mode and args.command not in ("auto-update", "privacy"):
        parser.error("mode is only valid for auto-update or privacy")
    if args.version and args.channel:
        parser.error("choose --version or --channel")
    if args.interval is not None and (args.command != "auto-update" or not 60 <= args.interval <= 86400):
        parser.error("--interval is only valid for auto-update and must be 60..86400")
    if args.check and args.command != "update":
        parser.error("--check is only valid for update")
    if (args.version or args.channel) and args.command not in ("install", "update"):
        parser.error("--version/--channel is only valid for install or update")
    if args.command in ("install", "update"):
        data.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not data.is_dir():
        parser.error("No managed installation exists at " + str(data))
    if args.command == "updates":
        print(json.dumps(updates.status(data), indent=2))
        return
    if args.lock_fd is not None:
        if not os.path.samestat(os.fstat(args.lock_fd), (data / "install.lock").stat()):
            parser.error("Inherited lock does not belong to this installation")
        lock = os.fdopen(os.dup(args.lock_fd), "a")
    else:
        lock = (data / "install.lock").open("a")
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if args.command in ("_auto-update", "_gc") else 0))
        except BlockingIOError:
            return
        # A waiting command may have started from a release replaced by another
        # updater. Re-enter the current manager while retaining the same lock.
        current = release_at(data, "current", required=False)
        if args.command != "install" and current and current != APP:
            command = [sys.executable, str(current / "bin/claude-termux-manage"), *sys.argv[1:]]
            if args.lock_fd is None:
                command += ["--lock-fd", str(lock.fileno())]
            result = subprocess.run(command, pass_fds=(args.lock_fd if args.lock_fd is not None else lock.fileno(),))
            if result.returncode:
                raise RuntimeError("Current manager exited with code " + str(result.returncode))
            return data if cleanup_after else None
        if args.command in ("install", "update", "_auto-update"):
            config = config_directory(args.config_dir, current)
        if args.command == "install":
            install(data, config, bin_dir, updates.resolve_version(args.version or args.channel or "latest"),
                    requested_mode=args.privacy)
            if not (data / "update-settings.json").exists():
                settings = updates.settings(data)
                settings["channel"] = args.channel or "latest"
                atomic_json(data / "update-settings.json", settings)
        elif args.command in ("update", "_auto-update"):
            updates.run(sys.modules[__name__], data, config, bin_dir, lock.fileno(),
                        requested=args.version, channel=args.channel, check=args.check,
                        background=args.command == "_auto-update")
        elif args.command == "rollback":
            rollback(data)
            settings = updates.settings(data)
            settings["paused"] = True
            atomic_json(data / "update-settings.json", settings)
            print("Automatic updates paused after rollback. Run claude update to resume.")
        elif args.command == "auto-update":
            settings = updates.settings(data)
            settings["automatic"] = args.mode == "on"
            if settings["automatic"]:
                settings["paused"] = False
            if args.interval is not None:
                settings["interval_seconds"] = args.interval
            atomic_json(data / "update-settings.json", settings)
            print(json.dumps(settings, indent=2))
        elif args.command == "doctor":
            doctor(data)
        elif args.command in ("gc", "_gc"):
            from termux_storage import collect
            result = collect(data, args.apply or args.command == "_gc")
            if result["applied"]:
                atomic_json(data / "gc-status.json", result)
            if args.command == "gc":
                print(json.dumps(result, indent=2))
        elif args.command == "privacy":
            release = release_at(data, "current")
            validate_release(release)
            result = privacy.status(data, release) if args.mode in (None, "status") else privacy.set_mode(data, release, args.mode)
            print(json.dumps(result, indent=2))
        else:
            release = release_at(data, "current")
            validate_release(release)
            accept(release)
            if args.with_proxy:
                subprocess.run([sys.executable, str(release / "tests/proxy-smoke.py"), "--root", str(release / "runtime")], check=True)
    return data if cleanup_after else None


def entry():
    try:
        from termux_storage import hold_release
        with hold_release(APP):
            cleanup = main()
        if cleanup is not None:
            # The command and its file lease have ended. Use the current code
            # under a fresh, nonblocking install lock so it can reclaim ours.
            try:
                result = subprocess.run([sys.executable, str(cleanup / "current/bin/claude-termux-manage"),
                                         "_gc", "--data-dir", str(cleanup)], timeout=60)
                if result.returncode:
                    print("Old-release cleanup deferred; see claude-termux-manage gc.", file=sys.stderr)
            except (OSError, subprocess.SubprocessError):
                print("Old-release cleanup deferred; see claude-termux-manage gc.", file=sys.stderr)
    except (OSError, ValueError, RuntimeError, UpdateTrustError, subprocess.SubprocessError, tarfile.TarError) as error:
        sys.exit("claude-termux-manage: " + str(error))
