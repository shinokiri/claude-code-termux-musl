"""Resolve workspace and gateway settings before Claude can open its first connection.

Project files are read only for conflict detection. Never promote their values
to user, shell or CLI settings. Authentication stays with the original source.
"""
from pathlib import Path
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

BASE = "ANTHROPIC_BASE_URL"
DISABLE_FLAGS = "CLAUDE_CODE_DISABLE_FEATURE_FLAGS"
OFFICIAL = "https://api.anthropic.com"
MAX_SETTINGS = 2 * 1024 * 1024


def endpoint(value):
    error = RuntimeError("Ambiguous ANTHROPIC_BASE_URL. Use an explicit HTTP(S) origin and optional path "
                         "without credentials, query or fragment. No Claude session started.")
    if not isinstance(value, str) or not value or any(
            c.isspace() or ord(c) < 32 or c in "\\?#\x7f${}" for c in value):
        raise error
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        raise error from None
    if (url.scheme not in ("https", "http") or not host or url.username is not None or
            not url.netloc.isascii() or port == 0 or
            not re.fullmatch(r"(?:[A-Za-z0-9._-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]+)?", url.netloc)):
        raise error
    # Compare origins conservatively. Keep the original URL (including any
    # path) for the CLI. A different port/path is a different routing choice.
    if host == "api.anthropic.com" and url.scheme == "https" and port in (None, 443) and url.path in ("", "/"):
        return OFFICIAL
    return value


def settings_roots(cwd, env):
    """Resolve project settings at the physical checkout and its main worktree."""
    cwd = cwd.resolve()
    checkout = next((p for p in (cwd, *cwd.parents) if os.path.lexists(p / ".git")), None)
    if checkout is None:
        return [cwd]

    # A redirected Git view must not hide gateway settings in the checkout.
    # Remote names and URLs have no bearing on the feature-fetch policy.
    git_env = dict(env, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CONFIG",
                "GIT_CEILING_DIRECTORIES", "GIT_PREFIX"):
        git_env.pop(key, None)
    git = str(Path(sys.prefix) / "bin/git")
    try:
        info = subprocess.run([git, "--no-pager", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                              cwd=checkout, env=git_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=4)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Cannot inspect Git settings safely. Check the Termux git installation and repository.") from None
    paths = info.stdout.splitlines()
    if info.returncode or len(paths) != 1 or not os.path.isabs(paths[0]):
        raise RuntimeError("Cannot resolve the Git checkout. Check the repository before starting Claude.")
    common = Path(os.fsdecode(paths[0]))
    roots = [cwd, checkout]
    if common.name == ".git":
        roots.append(common.parent)
    return list(dict.fromkeys(roots))


def project_files(workspace, sources, user_path):
    """Check both settings files at startup and at checkout roots.

    From a subdirectory Claude can ignore the shared root settings and
    send the first *and* subsequent requests to the default destination.
    Treat a different project URL as a conflict even in that case.
    """
    for directory in workspace:
        for key, name in (("project", "settings.json"), ("local", "settings.local.json")):
            path = directory / ".claude" / name
            if path == user_path and (sources is None or "user" in sources):
                continue
            if sources is None or key in sources:
                yield path


def gateway_policy(env, trusted, projects):
    """Pin an explicit gateway at startup and again at CLI precedence."""
    def endpoints(items):
        return {endpoint(source[BASE]) for source in items
                if isinstance(source, dict) and BASE in source}

    early = endpoints([env, *trusted])
    late = endpoints(projects)
    if len(early) > 1:
        raise RuntimeError("Conflicting ANTHROPIC_BASE_URL values in shell, user settings or --settings. "
                           "Use one trusted endpoint before starting Claude.")
    target = next(iter(early), OFFICIAL)
    if late - {target}:
        raise RuntimeError("Project gateway is missing from or conflicts with startup settings. "
                           "Set the same ANTHROPIC_BASE_URL in the shell, user settings or --settings. "
                           "Keep credentials out of the project. No Claude session started.")
    if target == OFFICIAL:
        return {}
    return {BASE: target, DISABLE_FLAGS: "1"}
