"""Verified optional reporting controls for reviewed ARM64 Bun AOT builds.

Only the signed adapter's reviewed profile is accepted. No runtime script loader,
third-party executable, dynamic pattern matching or generic patch input.
"""
import hashlib
import json
import os
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

RUNTIME = "aot-arm64-v1"


class Image(NamedTuple):
    profile_sha256: str
    code_offset: int
    code_size: int
    site_count: int


# Offsets refer to the ELF after the interpreter and compatibility library
# have been installed. Never infer an unreviewed build's layout from its size.
IMAGES = MappingProxyType({
    "2.1.346": Image("e9a2494c10027fb0103705b8bdaf03ee7c66066fea3f089ef1502aebef2776a3",
                     133103616, 168350744, 39),
    "2.1.354": Image("cc7b0928d8a882a89789371f6c86b217136393b90a995e267ee2cf71cc428403",
                     137101312, 180900784, 41),
    "2.1.358": Image("c29c5cb816786f3915b47f38c9f290b031bcba72a623fb823146e62ababdc9dd",
                     137166848, 180959928, 41),
})


def profile_for(version):
    if not isinstance(version, str) or version not in IMAGES:
        return None
    raw = (Path(__file__).parent / "privacy-profiles" / (version + ".json")).read_bytes()
    if hashlib.sha256(raw).hexdigest() != IMAGES[version].profile_sha256:
        raise RuntimeError(f"Unrecognized Claude {version} reporting profile")
    profile = json.loads(raw)
    if profile["claude"] != version or profile["runtime"] != RUNTIME:
        raise RuntimeError("AOT profile mismatch")
    return profile


def image_for(profile):
    version = profile.get("claude") if isinstance(profile, dict) else None
    if not version or profile != profile_for(version):
        raise RuntimeError("AOT profile mismatch")
    return IMAGES[version]


def sites(profile):
    image = image_for(profile)
    entries = sorted((site["offset"], bytes.fromhex(site["before"]), bytes.fromhex(site["after"]))
                     for group in profile["sites"].values() for site in group)
    if len(entries) != image.site_count:
        raise RuntimeError("Incomplete AOT reporting profile")
    end = 0
    for offset, original, private in entries:
        if (offset < end or offset % 4 or not original or len(original) % 4 or
                len(original) != len(private) or offset + len(original) > image.code_size):
            raise RuntimeError("Invalid AOT reporting site")
        end = offset + len(original)
        yield image.code_offset + offset, original, private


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


def code_digest(path, image):
    with path.open("rb") as f:
        f.seek(image.code_offset)
        result = hashlib.sha256()
        left = image.code_size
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
    image = image_for(profile)
    expected = profile["optional_code_sha256" if mode == "optional-off" else "code_sha256"]
    if path.is_symlink() or not path.is_file() or code_digest(path, image) != expected:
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
    record.update(privacy=RUNTIME, privacy_mode=mode, privacy_profile_sha256=IMAGES[record["version"]].profile_sha256,
                  standard_sha256=standard, patched_sha256=digest(candidate))


def verify(root, record):
    profile = profile_for(record["version"])
    mode = record.get("privacy_mode")
    if (profile is None or record.get("privacy") != RUNTIME
            or record.get("privacy_profile_sha256") != IMAGES[record["version"]].profile_sha256
            or mode not in ("standard", "optional-off")
            or record.get("original_sha256") != profile["original_sha256"]
            or (mode == "standard" and record.get("standard_sha256") != record.get("patched_sha256"))
            or digest(root / "claude") != record.get("patched_sha256")):
        raise RuntimeError("Claude AOT reporting policy verification failed")
    inspect_image(root / "claude", profile, mode)
