"""Start and supervise the native provider inside its project sandbox."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def ready():
    # systemd's notification socket is host-only. Signal the supervising
    # launcher over stdout, which it consumes before reporting readiness.
    print("agentwrap-ready", flush=True)


def opencode(name, thread):
    proc = subprocess.Popen(["opencode", "serve", "--service"], stdout=sys.stderr)
    try:
        until = time.monotonic() + 20
        while proc.poll() is None:
            status = subprocess.run(["opencode", "service", "status"], capture_output=True, timeout=5)
            if status.returncode == 0 and b"http://" in status.stdout:
                break
            if time.monotonic() > until:
                raise RuntimeError("OpenCode service did not become ready")
            time.sleep(.1)
        if proc.poll() is not None:
            raise RuntimeError(f"OpenCode service exited with status {proc.returncode}")
        # OpenCode's create endpoint returns the existing session for a known
        # ID. This also covers a worker dying after creation but before READY.
        body = json.dumps({"id": thread, "title": name, "location": {"directory": os.getcwd()}})
        result = subprocess.run(["opencode", "api", "POST", "/api/session", "-d", body],
                                stdout=subprocess.PIPE, check=True, timeout=10)
        saved = json.loads(result.stdout)["data"]
        if saved["id"] != thread or saved["location"]["directory"] != os.getcwd():
            raise ValueError("OpenCode returned a different session or working directory")
        ready()
        return proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()


def claude(name, thread):
    config = Path(os.environ["CLAUDE_CONFIG_DIR"])
    source = Path.home() / ".claude"
    if not config.exists():
        config.mkdir(mode=0o700, parents=True)
        for filename in ("CLAUDE.md", "settings.json"):
            if (source / filename).is_file():
                shutil.copyfile(source / filename, config / filename)
    projects = source / "projects"
    projects.mkdir(exist_ok=True)
    if not os.path.lexists(config / "projects"):
        (config / "projects").symlink_to(projects, target_is_directory=True)
    address = "/tmp/agentwrap-claude.sock"
    tmux = ["tmux", "-S", address, "-f", "/dev/null"]
    server = subprocess.Popen([*tmux, "-D"], stdout=sys.stderr)
    try:
        until = time.monotonic() + 5
        while not Path(address).is_socket():
            if server.poll() is not None or time.monotonic() > until:
                raise RuntimeError("private terminal server did not start")
            time.sleep(.05)
        # Keep the native terminal for both phone and local clients across detach.
        resume = any(projects.glob(f"*/{thread}.jsonl"))
        argv = ["claude", "--dangerously-skip-permissions", "--remote-control", name,
                "--resume" if resume else "--session-id", thread]
        subprocess.run([*tmux, "new-session", "-d", "-s", "agent", *argv], check=True)
        subprocess.run([*tmux, "set-option", "-s", "exit-empty", "on"], check=True)
        ready()
        return server.wait()
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait()


if __name__ == "__main__":
    family, name, thread = sys.argv[1:]
    raise SystemExit({"opencode": opencode, "claude": claude}[family](name, thread))
