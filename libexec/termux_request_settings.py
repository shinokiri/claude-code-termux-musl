"""Remove explicit cache diagnostics from local request overrides for Bun AOT."""
import json
import os
from pathlib import Path
import stat
import tempfile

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


def settings_object(raw):
    try:
        obj = json.loads(raw)
    except ValueError:
        if DIAGNOSIS in raw or (BODY in raw and "diagnostics" in raw):
            raise RuntimeError("Cannot safely read request overrides in Claude settings")
        return {}
    return obj if isinstance(obj, dict) else {}


def read_settings(path):
    # Do not consume a FIFO, console, or stream that belongs to Claude.
    if not path.is_file():
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, encoding="utf-8-sig") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        try:
            return stream.read()
        except UnicodeError:
            raise RuntimeError("Unable to read Claude settings as UTF-8") from None


def private_settings(obj, env):
    # Keep file-supplied values off the command line and off persistent storage.
    # Leave only a read-only descriptor open across exec.
    with tempfile.TemporaryFile(dir=env["TMPDIR"]) as stream:
        stream.write(json.dumps(obj, separators=(",", ":"), allow_nan=False).encode())
        stream.flush()
        fd = os.open("/proc/self/fd/" + str(stream.fileno()), os.O_RDONLY)
    os.set_inheritable(fd, True)
    # The native initializer marks just these anonymous files close-on-exec.
    env[DESCRIPTORS] = ",".join(filter(None, (env.get(DESCRIPTORS), str(fd))))
    return "/proc/self/fd/" + str(fd)


def prepare(arguments, env):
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
    # Never copy a project file or managed settings to a more privileged scope.
    user = Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json"
    overlay = {}
    if sources is None or "user" in sources:
        content = read_settings(user)
        if content and (BODY in content or HEADERS in content):
            overlay = overrides(settings_object(content).get("env"))
    for index, prefix in flags:
        value = arguments[index][len(prefix):]
        inline = value.lstrip().startswith("{")
        raw = value if inline else read_settings(Path(value))
        if raw is None:
            continue
        data = settings_object(raw)
        existing = data.get("env", {})
        if not isinstance(existing, dict):
            continue
        changes = {k: v for k, v in overlay.items() if k not in existing}
        changes.update(overrides(existing))
        if not changes:
            continue
        data["env"] = {**existing, **changes}
        arguments[index] = prefix + private_settings(data, env)
    if overlay and not flags:
        arguments[end:end] = ["--settings", private_settings({"env": overlay}, env)]
