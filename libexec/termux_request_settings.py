"""Prepare startup routing and remove optional cache diagnostics for protected AOT releases."""
import json
import os
from pathlib import Path
import stat
import tempfile

from termux_route import BASE, DISABLE_FLAGS, MAX_SETTINGS, gateway_policy, project_files, settings_roots

DIAGNOSIS = "cache-diagnosis-2026-04-07"
BODY = "CLAUDE_CODE_EXTRA_BODY"
HEADERS = "ANTHROPIC_CUSTOM_HEADERS"
DESCRIPTORS = "CLAUDE_TERMUX_SETTINGS_FDS"


def filtered_betas(value):
    pieces = value if isinstance(value, list) else [value]
    if not all(isinstance(piece, str) for piece in pieces):
        return value
    items = [part.strip() for piece in pieces for part in piece.split(",")]
    if DIAGNOSIS not in items:
        return value
    kept = [part for part in items if part and part != DIAGNOSIS]
    return kept if isinstance(value, list) else ",".join(kept)


def clean_body(raw):
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        if isinstance(raw, str) and (DIAGNOSIS in raw or "diagnostics" in raw):
            raise RuntimeError("Cannot safely read the custom request body as JSON")
        return raw
    if not isinstance(body, dict):
        return raw
    changed = "diagnostics" in body
    body.pop("diagnostics", None)
    for key in ("betas", "anthropic_beta"):
        if key not in body:
            continue
        kept = filtered_betas(body[key])
        if kept == body[key]:
            continue
        changed = True
        if kept:
            body[key] = kept
        else:
            del body[key]
    return json.dumps(body, separators=(",", ":"), allow_nan=False) if changed else raw


def clean_headers(raw):
    if not isinstance(raw, str) or DIAGNOSIS not in raw:
        return raw
    lines = []
    for line in raw.split("\n"):
        key, colon, value = line.partition(":")
        if colon and key.strip().lower() == "anthropic-beta":
            kept = filtered_betas(value)
            if kept != value:
                if kept:
                    lines.append(key + ": " + kept)
                continue
        lines.append(line)
    return "\n".join(lines)


def overrides(data):
    if not isinstance(data, dict):
        return {}
    result = {}
    for key, clean in ((HEADERS, clean_headers), (BODY, clean_body)):
        if key in data:
            safe = clean(data[key])
            if safe != data[key]:
                result[key] = safe
    return result


def settings_object(raw, *, explicit=False):
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        if explicit:
            raise RuntimeError("Cannot safely merge --settings. Supply a JSON object.") from None
        if BASE in raw or "\\u" in raw:
            raise RuntimeError("Cannot safely resolve gateway settings. Check the JSON configuration.") from None
        if DIAGNOSIS in raw or (BODY in raw and "diagnostics" in raw):
            raise RuntimeError("Cannot safely read request overrides in Claude settings")
        return {}
    if explicit and (not isinstance(obj, dict) or not isinstance(obj.get("env", {}), dict)):
        raise RuntimeError("Expected a JSON object with an optional env object in --settings.")
    return obj if isinstance(obj, dict) else {}


def read_settings(path):
    # Do not consume a FIFO, console, or stream that belongs to Claude.
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
    except (FileNotFoundError, NotADirectoryError):
        # A regular file named .claude cannot contain project settings.
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, encoding="utf-8-sig") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        try:
            text = stream.read(MAX_SETTINGS + 1)
            if len(text.encode("utf-8")) > MAX_SETTINGS:
                raise RuntimeError("Settings file exceeds the Claude Code size limit (2 MiB)")
            return text
        except UnicodeError:
            raise RuntimeError("Unable to read Claude settings as UTF-8") from None


def serialized_settings(obj):
    # Default JSON escaping keeps this ASCII. Its length is also its UTF-8 size.
    try:
        raw = json.dumps(obj, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError):
        raise RuntimeError("Cannot safely merge Claude settings.") from None
    if len(raw) > MAX_SETTINGS:
        raise RuntimeError("Merged --settings exceeds the Claude Code size limit (2 MiB)")
    return raw


def private_settings(obj, env):
    # Keep file-supplied values off the command line and off persistent storage.
    # Leave only a read-only descriptor open across exec.
    raw = serialized_settings(obj).encode()
    with tempfile.TemporaryFile(dir=env["TMPDIR"]) as stream:
        stream.write(raw)
        stream.flush()
        fd = os.open("/proc/self/fd/" + str(stream.fileno()), os.O_RDONLY)
    os.set_inheritable(fd, True)
    # The native initializer marks just these anonymous files close-on-exec.
    env[DESCRIPTORS] = ",".join(filter(None, (env.get(DESCRIPTORS), str(fd))))
    return "/proc/self/fd/" + str(fd)


def background_settings(arguments, selected, overlay, policy, sources):
    """Background workers reopen settings after the launcher's FDs have closed.

    A public switch may be added inline. Never move a gateway path, file
    contents, credentials or inherited headers onto the command line.
    """
    switches = {DISABLE_FLAGS: "1"} if DISABLE_FLAGS in policy else {}
    if selected:
        index, prefix, data, existing = selected[0]
        overlay = {k: v for k, v in overlay.items() if k not in existing}
        if not overlay and arguments[index][len(prefix):].lstrip().startswith("{"):
            changes = {**overrides(existing), **switches}
            if changes:
                data["env"] = {**existing, **changes}
                arguments[index] = prefix + serialized_settings(data)
            return
        # A file without conflicting switches can be used unchanged. The
        # process environment already has the policy from before startup.
        conflict = switches and existing.get(DISABLE_FLAGS) != "1" and any(
            isinstance(s, dict) and DISABLE_FLAGS in s and s[DISABLE_FLAGS] != "1" for s in sources)
        if not overlay and not overrides(existing) and not conflict:
            return
    elif not overlay:
        if switches:
            arguments[1:1] = ["--settings", json.dumps({"env": switches}, separators=(",", ":"))]
        return
    raise RuntimeError("Cannot safely pass rewritten file settings to a background worker. "
                       "Remove cache diagnostics and set CLAUDE_CODE_DISABLE_FEATURE_FLAGS=1 "
                       "in the supplied settings file, or start a foreground session.")


def prepare(arguments, env, cwd=None):
    """Keep the selected sources and unrelated settings, with no writes to them."""
    env.pop(DESCRIPTORS, None)
    env.update(overrides(env))
    end = arguments.index("--") if "--" in arguments else len(arguments)
    sources = None
    flags = []
    for i in range(1, end):
        token = arguments[i]
        if token == "--setting-sources" and i + 1 < end:
            sources = arguments[i+1].split(",")
        elif token.startswith("--setting-sources="):
            sources = token.split("=", 1)[1].split(",")
        elif token == "--settings" and i + 1 < end:
            flags.append((i + 1, ""))
        elif token.startswith("--settings="):
            flags.append((i, "--settings="))
    if sources is not None:
        sources = {name.strip() for name in sources}
    workspace = ()
    if cwd is not None and (sources is None or sources.intersection({"project", "local"})):
        workspace = settings_roots(cwd, env)
    user = Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json"
    trusted, selected, projects = [], [], []
    overlay = {}
    if sources is None or "user" in sources:
        content = read_settings(user)
        if content:
            user_env = settings_object(content).get("env")
            trusted.append(user_env)
            overlay = overrides(user_env)
    for index, prefix in flags:
        value = arguments[index][len(prefix):]
        inline = value.lstrip().startswith("{")
        raw = value if inline else read_settings(Path(value))
        if raw is None:
            continue
        data = settings_object(raw, explicit=True)
        existing = data.get("env", {})
        trusted.append(existing)
        selected.append((index, prefix, data, existing))
    for path in project_files(workspace, sources, user):
        content = read_settings(path)
        if content:
            projects.append(settings_object(content).get("env"))
    policy = gateway_policy(env, trusted, projects)
    if policy and (len(flags) != len(selected) or len(flags) > 1):
        raise RuntimeError("Protected startup requires a single readable --settings object when supplied.")
    env.update(policy)
    if any(arg in ("--bg", "--background") for arg in arguments[1:end]):
        background_settings(arguments, selected, overlay, policy, [*trusted, *projects])
        return
    for index, prefix, data, existing in selected:
        changes = {k: v for k, v in overlay.items() if k not in existing}
        changes.update(overrides(existing))
        changes.update(policy)
        if changes:
            data["env"] = {**existing, **changes}
            arguments[index] = prefix + private_settings(data, env)
    if (overlay or policy) and not flags:
        # remote-control owns its --settings option and rejects it before
        # the verb. Other commands (auth status, mcp list) need a root option.
        index = 2 if end > 1 and arguments[1] in ("remote-control", "rc") else 1
        arguments[index:index] = ["--settings", private_settings({"env": {**overlay, **policy}}, env)]
