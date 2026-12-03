"""Install and start a per-user service for a specific agentwrap state root."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from . import session


def quote(text):
    if any(ord(c) < 32 for c in text):
        raise ValueError("unsupported control character in service path")
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def ensure(root, family):
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:20]
    name = f"agentwrap-{family}-{key}.service"
    binary = shutil.which(family)
    if not binary:
        raise ValueError(f"{family} executable missing from PATH")
    root.mkdir(exist_ok=True, mode=0o700, parents=True)
    session.private_dir(root)
    config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    location = config / "systemd/user" / name
    # -P excludes the caller's working directory. Only the trusted installation
    # and the executable directory are carried into the user manager.
    env = {"AGENTWRAP_STATE_DIR": str(root), "PYTHONPATH": str(session.PACKAGE.parent),
           "PATH": f"{Path(binary).absolute().parent}:/usr/local/bin:/usr/bin:/bin"}
    content = (f"[Unit]\nDescription=agentwrap {family} hub\n\n[Service]\nType=exec\n" +
               "".join("Environment=" + quote(k + "=" + v) + "\n" for k, v in env.items()) +
               "WorkingDirectory=/\nExecStart=" + quote(sys.executable.replace("$", "$$")) +
               " -P -m agentwrap hub serve\nRestart=on-failure\nRestartSec=2\nUMask=0077\n"
               "\n[Install]\nWantedBy=default.target\n")
    with session.directory_lock(root):
        location.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not location.exists() or location.read_text() != content:
            with tempfile.NamedTemporaryFile(mode="w", dir=location.parent, delete=False) as unit:
                unit.write(content)
            os.replace(unit.name, location)
            systemctl("daemon-reload")
        systemctl("enable", "--now", name)


def systemctl(*args):
    result = subprocess.run(["/usr/bin/systemctl", "--user", *args], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "systemd user manager unavailable")
