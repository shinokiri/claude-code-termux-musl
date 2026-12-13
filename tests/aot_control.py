"""An opposite-mode positive control, scoped to the acceptance run."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import tempfile
import termux_aot


@contextmanager
def reference(root, record):
    termux_aot.verify(root, record)
    profile = termux_aot.profile_for(record["version"])
    selected = record["privacy_mode"]
    other = "optional-off" if selected == "standard" else "standard"
    with tempfile.TemporaryDirectory(dir=root / "tmp", prefix="aot-control-") as temp:
        control = Path(temp)
        binary = control / "claude"
        shutil.copyfile(root / "claude", binary)
        termux_aot._prepare_image(binary, profile, selected, other)
        binary.chmod(0o700)
        # Reversibility proves equality outside the reviewed sites, including
        # all runtime, authentication, tool and feature-fetch code.
        if other == "standard" and termux_aot.digest(binary) != record["standard_sha256"]:
            raise RuntimeError("Claude differs from the original outside reviewed reporting sites")
        for name in ("libtermux-musl-compat.so", "libtermux-bionic-exec.so",
                     "libtermux-musl-dns.so", "release.lease"):
            (control / name).symlink_to(root / name)
        (control / "tmp").mkdir()
        alternate = dict(record, privacy_mode=other, patched_sha256=termux_aot.digest(binary))
        (control / "runtime.json").write_text(json.dumps(alternate))
        yield {selected: root, other: control}
