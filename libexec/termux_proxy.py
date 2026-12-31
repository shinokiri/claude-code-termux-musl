"""Build and run the explicitly requested diagnostic proxy."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess

APP = Path(__file__).resolve().parents[1]


def ensure_proxy(root):
    legacy = root / "termux-http-proxy"
    if legacy.is_file():
        return legacy
    source = APP / "libexec/termux-http-proxy.c"
    manifest = root.parent / "installation.json"
    cache = (Path(json.loads(manifest.read_text())["data_dir"]) / "cache"
             if manifest.is_file() else root) / "optional-proxy"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    compiler = subprocess.check_output(["clang", "--version"], text=True)
    identity = hashlib.sha256(source.read_bytes() + compiler.encode()).hexdigest()
    binary = cache / identity
    receipt = cache / (identity + ".json")
    with (cache / "build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if binary.is_file() and receipt.is_file():
            expected = json.loads(receipt.read_text())
            if expected.get("sha256") == hashlib.sha256(binary.read_bytes()).hexdigest():
                return binary
        temporary = cache / (identity + ".new")
        try:
            subprocess.run(["clang", "-O2", "-Wall", "-Wextra", str(source), "-o", str(temporary)], check=True)
            temporary.chmod(0o700)
            record = {"sha256": hashlib.sha256(temporary.read_bytes()).hexdigest(), "source_and_compiler": identity}
            temporary.replace(binary)
            receipt.write_text(json.dumps(record) + "\n")
            os.chmod(receipt, 0o600)
        finally:
            temporary.unlink(missing_ok=True)
    return binary


@contextmanager
def diagnostic_proxy(root, env, *, process_wrapper):
    """Keep the diagnostic proxy alive across exec. Reap it if startup fails."""
    token_path = root / "proxy-token"
    command = [str(ensure_proxy(root)), "--auth-file", str(token_path)]
    if env.get("CLAUDE_TERMUX_PROXY_LOG"):
        command += ["--log", env["CLAUDE_TERMUX_PROXY_LOG"]]
    proxy = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        if not select.select([proxy.stdout], [], [], 2 if process_wrapper else 15)[0]:
            raise RuntimeError("DNS proxy startup timed out")
        port = proxy.stdout.readline().strip()
        if not port.isdigit() or not 1 <= int(port) <= 65535:
            raise RuntimeError("DNS proxy did not report a valid port")
        url = "http://claude:" + token_path.read_text().strip() + "@127.0.0.1:" + port
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = url
        env["CLAUDE_TERMUX_MANAGED_PROXY"] = url
        env["CLAUDE_CODE_PROXY_RESOLVES_HOSTS"] = "1"
        env.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")
        env.setdefault("no_proxy", env["NO_PROXY"])
        os.set_inheritable(proxy.stdin.fileno(), True)
        yield
    finally:
        proxy.stdin.close()
        proxy.stdout.close()
        try:
            proxy.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proxy.kill()
            proxy.wait()
