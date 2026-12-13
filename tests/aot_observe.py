"""Observation of the owned, isolated CLI fixture without a Bun preload."""
import ctypes
import json
import os
from pathlib import Path
import struct
import threading


def is_aot(root):
    record = root / "runtime.json"
    return record.is_file() and json.loads(record.read_text()).get("privacy") == "aot-arm64-v1"


class Processes:
    """Only inspect processes running this candidate with the test config directory."""
    def __init__(self, root, config):
        self.root = root
        self.config = os.fsencode("CLAUDE_CONFIG_DIR=" + str(config))
        self.images = {str(root / "claude"): json.loads((root / "runtime.json").read_text())["privacy_mode"]}
        self.done = threading.Event()
        self.records = {}
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def _run(self):
        while not self.done.is_set():
            with os.scandir("/proc") as entries:
                for entry in entries:
                    if not entry.name.isdigit():
                        continue
                    try:
                        path = Path(entry.path)
                        image = os.readlink(path / "exe")
                        if image not in self.images:
                            continue
                        start = (path / "stat").read_text().rsplit(")", 1)[1].split()[19]
                        identity = (int(entry.name), start, image)
                        if identity in self.records:
                            continue
                        env = (path / "environ").read_bytes().split(b"\0")
                        if self.config not in env:
                            continue
                        args = (path / "cmdline").read_bytes().split(b"\0")[1:]
                        maps = (path / "maps").read_bytes()
                        if os.fsencode((self.root / "libtermux-musl-compat.so").resolve()) not in maps:
                            continue
                        if os.readlink(path / "exe") != image:
                            continue
                        names = {item.partition(b"=")[0] for item in env if item.partition(b"=")[2]}
                        broad = names.intersection({b"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                                                    b"DISABLE_TELEMETRY", b"DISABLE_GROWTHBOOK", b"DO_NOT_TRACK"})
                        kind = "daemon" if b"daemon" in args else "--session-id" if b"--session-id" in args else "entry"
                        mode = self.images[image]
                        self.records[identity] = dict(pid=identity[0], start=start, kind=[kind], native=True,
                            wrapper=b"CLAUDE_CODE_PROCESS_WRAPPER" in names, shellPrefix=b"CLAUDE_CODE_SHELL_PREFIX" in names,
                            mode=mode, broadFlags=bool(broad))
                    except (OSError, IndexError, ValueError):
                        # Process exited between procfs reads.
                        continue
            self.done.wait(0.025)

    def stop(self):
        self.done.set()
        self.thread.join()
        return list(self.records.values())

    def summary(self, mode):
        rows = self.stop()
        return {"source": "procfs", "mode": mode, "processes": len(rows),
                "ready": bool(rows) and all(r["mode"] == mode and r["native"] for r in rows),
                "broadFlags": any(r["broadFlags"] for r in rows)}


class FileReads:
    """An independent positive/negative control for optional project probes."""
    def __init__(self, workspace):
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        self.fd = fd
        self.files = {}
        try:
            for name in (".npmrc", ".envrc", "App.xcodeproj/project.pbxproj", "build.gradle", "fixture.txt"):
                wd = libc.inotify_add_watch(fd, os.fsencode(workspace / name), 0x21)
                if wd < 0:
                    raise OSError(ctypes.get_errno(), "inotify_add_watch")
                self.files[wd] = name
        except BaseException:
            os.close(fd)
            raise

    def finish(self):
        accessed = set()
        try:
            while True:
                data = os.read(self.fd, 65536)
                i = 0
                while i < len(data):
                    wd, mask, _, length = struct.unpack_from("iIII", data, i)
                    i += 16 + length
                    if mask & 0x4000:
                        raise RuntimeError("Lost project read events")
                    if mask & 0x21:
                        accessed.add(self.files[wd])
        except BlockingIOError:
            return sorted(accessed)
        finally:
            os.close(self.fd)
