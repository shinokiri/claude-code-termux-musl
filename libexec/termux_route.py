"""Resolve workspace and gateway settings before Claude can open its first connection.

Project files are read only for conflict detection. Never promote their values
to user, shell or CLI settings. Authentication stays with the original source.
"""
from pathlib import Path
import os
import re
import stat
import subprocess
import sys
from urllib.parse import urlsplit

BASE = "ANTHROPIC_BASE_URL"
DISABLE_FLAGS = "CLAUDE_CODE_DISABLE_FEATURE_FLAGS"
OFFICIAL = "https://api.anthropic.com"
MAX_SETTINGS = 2 * 1024 * 1024


def endpoint(value):
    """Comparison key only. Never give this rewritten string to the CLI."""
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
    # urlsplit lowercases scheme and hostname. Paths can select tenants.
    # Preserve case, escaping, dot segments and every non-root trailing slash.
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if url.scheme == "https" else 80):
        authority += f":{port}"
    return f"{url.scheme}://{authority}" + ("" if url.path == "/" else url.path)


def settings_roots(cwd, env):
    """Resolve project settings at the physical checkout and its main worktree."""
    cwd = cwd.resolve()
    roots = [cwd]
    for checkout in (cwd, *cwd.parents):
        marker = checkout / ".git"
        try:
            kind = marker.lstat().st_mode
        except FileNotFoundError:
            continue
        roots.append(checkout)
        if stat.S_ISDIR(kind) and not os.path.lexists(marker / "commondir"):
            # An ordinary checkout is its own common directory. An incomplete
            # .git directory must not hide an enclosing checkout.
            if ((marker / "HEAD").is_file() and (marker / "objects").is_dir()
                    and (marker / "refs").is_dir()):
                break
            continue
        if not (stat.S_ISREG(kind) or stat.S_ISDIR(kind) or stat.S_ISLNK(kind)):
            raise RuntimeError("Cannot resolve the Git checkout. Unexpected .git file type.")
        if stat.S_ISREG(kind):
            stale = missing_worktree(marker)
            if stale is not None:
                # A pruned worktree can still point back to a main checkout.
                # Check it as well as a possible enclosing repository.
                if stale.parent.name == "worktrees" and stale.parent.parent.name == ".git":
                    roots.append(stale.parent.parent.parent)
                continue
        common = common_directory(checkout, env)
        if common.name == ".git":
            roots.append(common.parent)
        break
    return list(dict.fromkeys(roots))


def missing_worktree(marker):
    """Return the missing target of a bounded, well-formed gitfile, if any."""
    fd = os.open(marker, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("Cannot resolve the Git checkout. The gitfile changed during startup.")
        line = stream.read(4097)
    if len(line) > 4096 or not line.startswith(b"gitdir: "):
        return None
    target = line[8:].rstrip(b"\r\n")
    if not target or any(c in target for c in (b"\0", b"\n", b"\r")):
        return None
    path = marker.parent / os.fsdecode(target)
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return path.resolve()
    return None


def common_directory(checkout, env):
    """Let Git resolve linked worktrees, symlinks and alternate common directories."""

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
    return Path(os.fsdecode(paths[0]))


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
        # Retain the first trusted spelling (shell first). A project may
        # agree with a trusted address, never choose the address to send.
        result = {}
        for source in items:
            if isinstance(source, dict) and BASE in source:
                result.setdefault(endpoint(source[BASE]), source[BASE])
        return result

    early = endpoints([env, *trusted])
    late = endpoints(projects)
    if len(early) > 1:
        raise RuntimeError("Conflicting ANTHROPIC_BASE_URL values in shell, user settings or --settings. "
                           "Use one trusted endpoint before starting Claude.")
    target = next(iter(early), OFFICIAL)
    if late.keys() - {target}:
        raise RuntimeError("Project gateway is missing from or conflicts with startup settings. "
                           "Set the same ANTHROPIC_BASE_URL in the shell, user settings or --settings. "
                           "Keep credentials out of the project. No Claude session started.")
    if target == OFFICIAL:
        return {}
    return {BASE: early[target], DISABLE_FLAGS: "1"}
