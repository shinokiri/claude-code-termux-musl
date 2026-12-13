"""Verified optional reporting controls for the ARM64 Bun AOT build of Claude 2.1.346.

Only the signed adapter's reviewed profile is accepted. No runtime script loader,
third-party executable, dynamic pattern matching or generic patch input.
"""
import hashlib
import json
import os
from pathlib import Path

VERSION = "2.1.346"
RUNTIME = "aot-arm64-v1"
PROFILE = "2d3880dec5fcb6d3402ecc816c1748528a9b56391997c1f12c13c3b472f2b9d1"
CODE = 133103616
SIZE = 168350744
SITE_COUNT = 38


def profile_for(version):
    if version != VERSION:
        return None
    raw = (Path(__file__).parent / "privacy-profiles" / (VERSION + ".json")).read_bytes()
    if hashlib.sha256(raw).hexdigest() != PROFILE:
        raise RuntimeError("Unrecognized Claude 2.1.346 reporting profile")
    return json.loads(raw)


def sites(profile):
    if profile != profile_for(VERSION):
        raise RuntimeError("AOT profile mismatch")
    entries = sorted((site["offset"], bytes.fromhex(site["before"]), bytes.fromhex(site["after"]))
                     for group in profile["sites"].values() for site in group)
    if len(entries) != SITE_COUNT:
        raise RuntimeError("Incomplete AOT reporting profile")
    end = 0
    for offset, original, private in entries:
        if (offset < end or offset % 4 or not original or len(original) % 4 or
                len(original) != len(private) or offset + len(original) > SIZE):
            raise RuntimeError("Invalid AOT reporting site")
        end = offset + len(original)
        yield CODE + offset, original, private


def guard_header(profile):
    # Generated only from the pinned plan, compiled into the private musl bridge.
    rows = []
    for offset, original, private in sites(profile):
        for i in range(0, len(private), 4):
            word = int.from_bytes(private[i:i+4], "little")
            normal = int.from_bytes(original[i:i+4], "little")
            rows.append("{%du, 0x%08xu, 0x%08xu}," % (offset + i, normal, word))
    return "\n".join(rows) + "\n"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def code_digest(path):
    with path.open("rb") as f:
        f.seek(CODE)
        result = hashlib.sha256()
        left = SIZE
        while left:
            block = f.read(min(1024 * 1024, left))
            if not block:
                raise RuntimeError("Truncated Claude AOT image")
            result.update(block)
            left -= len(block)
        return result.hexdigest()


def inspect_image(path, profile, mode):
    if mode not in ("standard", "optional-off"):
        raise RuntimeError("Invalid AOT reporting mode")
    expected = profile["optional_code_sha256" if mode == "optional-off" else "code_sha256"]
    if path.is_symlink() or not path.is_file() or code_digest(path) != expected:
        raise RuntimeError("Unexpected Claude AOT image")
    with path.open("rb") as handle:
        for offset, original, private in sites(profile):
            handle.seek(offset)
            if handle.read(len(original)) != (private if mode == "optional-off" else original):
                raise RuntimeError("Claude reporting site mismatch")


def _prepare_image(path, profile, source_mode, target_mode):
    """Operate only on a fresh installation candidate or its disposable test control."""
    if target_mode not in ("standard", "optional-off"):
        raise RuntimeError("Invalid AOT reporting mode")
    inspect_image(path, profile, source_mode)
    if source_mode == target_mode:
        return
    with path.open("r+b") as handle:
        for offset, original, private in sites(profile):
            handle.seek(offset)
            handle.write(private if target_mode == "optional-off" else original)
        handle.flush()
        os.fsync(handle.fileno())
    inspect_image(path, profile, target_mode)


def prepare(root, candidate, record):
    from termux_privacy import read_mode
    profile = profile_for(record["version"])
    if profile is None or record["original_sha256"] != profile["original_sha256"]:
        raise RuntimeError("Unrecognized original Claude artifact")
    if (root.parent / "files.json").exists() or candidate != root / "claude.candidate":
        raise RuntimeError("AOT preparation requires a fresh installation candidate")
    installation = root.parent / "installation.json"
    metadata = json.loads(installation.read_text()) if installation.is_file() else {}
    mode = metadata.get("privacy_mode") or read_mode(Path(metadata.get("data_dir", root)))
    if mode not in ("optional-off", "standard"):
        raise RuntimeError("Invalid AOT reporting mode")
    standard = record["patched_sha256"]
    if digest(candidate) != standard:
        raise RuntimeError("AOT candidate changed during preparation")
    _prepare_image(candidate, profile, "standard", mode)
    if mode == "optional-off":
        record["patch"] += ", reviewed optional reporting controls"
    record.update(privacy=RUNTIME, privacy_mode=mode, privacy_profile_sha256=PROFILE,
                  standard_sha256=standard, patched_sha256=digest(candidate))


def verify(root, record):
    profile = profile_for(record["version"])
    mode = record.get("privacy_mode")
    if (profile is None or record.get("privacy") != RUNTIME or record.get("privacy_profile_sha256") != PROFILE
            or mode not in ("standard", "optional-off")
            or record.get("original_sha256") != profile["original_sha256"]
            or (mode == "standard" and record.get("standard_sha256") != record.get("patched_sha256"))
            or digest(root / "claude") != record.get("patched_sha256")):
        raise RuntimeError("Claude AOT reporting policy verification failed")
    inspect_image(root / "claude", profile, mode)
