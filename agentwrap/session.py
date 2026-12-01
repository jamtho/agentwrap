import contextlib
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile


NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PACKAGE = Path(__file__).resolve().parent
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def state_root():
    return Path(os.path.abspath(os.environ.get("AGENTWRAP_STATE_DIR", Path.home() / "agents")))


def validate_id(value):
    if not NAME.fullmatch(value):
        raise ValueError(f"invalid session name: {value!r}")
    return value


def private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"expected a private, user-owned directory: {path}")


def open_path(path):
    """Pin an absolute path without following a symlink in any component."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("expected an absolute path")
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                raise ValueError(f"symlink in grant: {path}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def overlaps(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def check_source(path, root):
    forbidden = [root.resolve(), PACKAGE, Path("/proc"), Path("/dev"), Path("/sys"), Path("/run")]
    if (path == Path("/tmp") or any(overlaps(path, other) for other in forbidden)
            or Path.home().is_relative_to(path)):
        raise ValueError(f"grant overlaps a protected location: {path}")


def grant(source, target, writable, root):
    path = Path(source).expanduser().resolve(strict=True)
    check_source(path, root)
    fd = open_path(path)
    try:
        info = os.fstat(fd)
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError(f"grant must be a regular file or directory: {path}")
        if target in ("/workspace", "/opt/tools") and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"{target} must be a directory")
        return {"source": str(path), "target": target, "writable": writable,
                "device": info.st_dev, "inode": info.st_ino}
    finally:
        os.close(fd)


def validate(policy, name, root):
    if (type(policy) is not dict or set(policy) != {"version", "id", "network", "grants", "deny", "services"}
            or type(policy["version"]) is not int or policy["version"] != 1
            or policy["id"] != name or policy["network"] not in ("public", "offline")
            or type(policy["deny"]) is not list or type(policy["grants"]) is not list
            or type(policy["services"]) is not dict):
        raise ValueError("invalid session manifest")
    if policy["network"] == "offline" and policy["services"]:
        raise ValueError("service grants require public networking")
    for alias, service in policy["services"].items():
        if (len(alias) > 253 or "." not in alias or
                not all(DNS_LABEL.fullmatch(label) for label in alias.split(".")) or
                type(service) is not list or len(service) != 2
                or not isinstance(service[0], str) or "%" in service[0]
                or type(service[1]) is not int or not 1 <= service[1] <= 65535):
            raise ValueError("invalid service grant")
        ipaddress.ip_address(service[0])
    for value in policy["deny"]:
        if not isinstance(value, str):
            raise ValueError("invalid denied network")
        ipaddress.ip_network(value)
    seen = set()
    sources = []
    for g in policy["grants"]:
        if type(g) is not dict or set(g) != {"source", "target", "writable", "device", "inode"}:
            raise ValueError("invalid mount grant")
        target = g["target"]
        if (not isinstance(target, str) or target in seen or
                (target not in ("/workspace", "/opt/tools") and
                 not re.fullmatch(r"/mnt/[A-Za-z0-9][A-Za-z0-9._-]{0,63}", target))):
            raise ValueError(f"invalid or duplicate mount target: {target!r}")
        seen.add(target)
        if (type(g["writable"]) is not bool or not isinstance(g["source"], str)
                or type(g["device"]) is not int or type(g["inode"]) is not int
                or (target == "/opt/tools" and g["writable"])):
            raise ValueError("invalid mount grant")
        path = Path(g["source"])
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid grant source")
        check_source(path, root)
        if any(overlaps(path, other) and g["writable"] != mode for other, mode in sources):
            raise ValueError(f"overlapping read-only and writable grants: {path}")
        sources.append((path, g["writable"]))


def read(root, name):
    private_dir(root)
    directory = root / validate_id(name)
    private_dir(directory)
    with os.fdopen(os.open(directory / "session.json", os.O_RDONLY | os.O_NOFOLLOW)) as src:
        policy = json.load(src)
    validate(policy, name, root)
    return policy


def create(root, policy):
    name = validate_id(policy["id"])
    validate(policy, name, root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_dir(root)
    # Publish only complete sessions. Serialize publishers so an existing
    # name (even an empty directory) is never replaced.
    staging = Path(tempfile.mkdtemp(prefix=".creating-", dir=root))
    try:
        for child in ("home", "work", "artifacts"):
            (staging / child).mkdir(mode=0o700)
        (staging / "home" / ".codex").mkdir(mode=0o700)
        (staging / "session.json").write_text(json.dumps(policy, indent=2) + "\n")
        lock = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if os.path.lexists(root / name):
                raise ValueError(f"session already exists: {name}")
            staging.rename(root / name)
        finally:
            os.close(lock)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


@contextlib.contextmanager
def pinned_grant(g):
    fd = open_path(Path(g["source"]))
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (g["device"], g["inode"]):
            raise ValueError(f"grant source was replaced: {g['source']}")
        yield fd
    finally:
        os.close(fd)
