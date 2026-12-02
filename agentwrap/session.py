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
import tomllib

from .family import FAMILIES, GUIDANCE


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


@contextlib.contextmanager
def directory_fd(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def directory_lock(path, wait=True):
    with directory_fd(path) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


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
    fields = {"version", "id", "network", "grants", "deny", "services"}
    if type(policy) is dict and policy.get("version") == 2:
        fields.update(("family", "private", "ports", "home", "cwd"))
    if (type(policy) is not dict or set(policy) != fields
            or type(policy["version"]) is not int or policy["version"] not in (1, 2)
            or policy["id"] != name or policy["network"] not in ("public", "offline")
            or type(policy["deny"]) is not list or type(policy["grants"]) is not list
            or type(policy["services"]) is not dict):
        raise ValueError("invalid session manifest")
    if policy["version"] == 2:
        validate_layout(policy)
    validate_network(policy)
    validate_grants(policy, root)


def validate_layout(policy):
    if (policy["family"] not in (None, *FAMILIES) or type(policy["private"]) is not bool
            or type(policy["ports"]) is not dict):
        raise ValueError("invalid agent session")
    for port, host_port in policy["ports"].items():
        if (not port.isascii() or not port.isdecimal() or str(int(port)) != port
                or not 1 <= int(port) <= 65535 or type(host_port) is not int
                or not 1 <= host_port <= 65535):
            raise ValueError("invalid host port")
    for field in ("cwd", "home"):
        value = policy[field]
        if not isinstance(value, str):
            raise ValueError(f"invalid sandbox {field}")
        path = Path(value)
        if not path.is_absolute() or str(path) != value or ".." in path.parts:
            raise ValueError(f"invalid sandbox {field}")
    if policy["family"]:
        if reserved_target(Path(policy["home"])) or policy["home"] == "/tmp":
            raise ValueError("saved home overlaps a reserved sandbox path")
    elif policy["home"] != "/home/agent" or policy["cwd"] != "/workspace":
        raise ValueError("invalid generic session layout")


def validate_network(policy):
    if policy["version"] == 1 and policy["network"] == "offline" and policy["services"]:
        raise ValueError("invalid legacy offline service grant")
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


def validate_grants(policy, root):
    named = bool(policy.get("family"))
    seen = set()
    sources = []
    for g in policy["grants"]:
        if type(g) is not dict or set(g) != {"source", "target", "writable", "device", "inode"}:
            raise ValueError("invalid mount grant")
        target = g["target"]
        if not isinstance(target, str) or target in seen:
            raise ValueError(f"invalid or duplicate mount target: {target!r}")
        if (type(g["writable"]) is not bool or not isinstance(g["source"], str)
                or type(g["device"]) is not int or type(g["inode"]) is not int
                or (target == "/opt/tools" and g["writable"])):
            raise ValueError("invalid mount grant")
        path = Path(g["source"])
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid grant source")
        check_source(path, root)
        alias = re.fullmatch(r"/mnt/[A-Za-z0-9][A-Za-z0-9._-]{0,63}", target)
        if named:
            if Path(policy["home"]).is_relative_to(target) or (not alias and (str(path) != target or reserved_target(path))):
                raise ValueError(f"reserved or invalid mount target: {target}")
            if any(overlaps(Path(target), Path(other)) for other in seen):
                raise ValueError(f"overlapping mount targets: {target}")
        elif target not in ("/workspace", "/opt/tools") and not alias:
            raise ValueError(f"invalid mount target: {target}")
        if any(overlaps(path, other) and g["writable"] != mode for other, mode in sources):
            raise ValueError(f"overlapping read-only and writable grants: {path}")
        sources.append((path, g["writable"]))
        seen.add(target)
    if named and policy["cwd"] != "/workspace" and not any(Path(policy["cwd"]).is_relative_to(t) for t in seen):
        raise ValueError("working directory is outside the saved grants")


def reserved_target(path):
    roots = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/dev", "/sys", "/proc",
             "/run", "/opt/agentwrap-bin", "/agents", "/artifacts", "/workspace")
    return any(overlaps(path, Path(reserved)) for reserved in roots)


def read(root, name):
    private_dir(root)
    directory = root / validate_id(name)
    private_dir(directory)
    fd = os.open(directory / "session.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as src:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected a regular session manifest")
        policy = json.load(src)
    validate(policy, name, root)
    return policy


def sessions(root):
    private_dir(root)
    for entry in sorted(root.iterdir()):
        if not NAME.fullmatch(entry.name) or not stat.S_ISDIR(entry.lstat().st_mode):
            continue
        if not (entry / "session.json").exists():
            continue
        yield read(root, entry.name)


def seed_home(home, family):
    codex = home / ".codex"
    codex.mkdir(mode=0o700)
    (codex / "AGENTS.md").write_text(GUIDANCE)
    claude = home / ".claude"
    claude.mkdir(mode=0o700)
    (claude / "CLAUDE.md").write_text(GUIDANCE)
    if family == "opencode":
        config = home / ".config/opencode"
        config.mkdir(parents=True)
        (config / "AGENTS.md").write_text(GUIDANCE)
        host_config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "opencode/opencode.json"
        seed_json_settings(host_config, config / "opencode.json", ("model", "small_model"))
    if family == "claude":
        host_config = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "settings.json"
        seed_json_settings(host_config, claude / "settings.json", ("model", "effortLevel"))
    if family == "codex":
        host_config = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
        try:
            with host_config.open("rb") as source:
                prefs = tomllib.load(source)
        except FileNotFoundError:
            return
        # Only inert, explicitly supported scalar preferences cross the boundary.
        lines = [f"{key} = {json.dumps(prefs[key], ensure_ascii=False)}\n"
                 for key in ("model", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity")
                 if isinstance(prefs.get(key), str)]
        if lines:
            (codex / "config.toml").write_text("".join(lines))


def seed_json_settings(source, destination, keys):
    try:
        settings = json.loads(source.read_text())
    except FileNotFoundError:
        return
    if not isinstance(settings, dict):
        raise ValueError(f"expected a settings object in {source}")
    selected = {key: settings[key] for key in keys if isinstance(settings.get(key), str)}
    if selected:
        destination.write_text(json.dumps(selected, indent=2) + "\n")


def create(root, policy, reuse=False):
    name = validate_id(policy["id"])
    validate(policy, name, root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_dir(root)
    # Publish only complete sessions. Serialize publishers so an existing
    # name (even an empty directory) is never replaced.
    with directory_lock(root):
        if os.path.lexists(root / name):
            if not reuse:
                raise ValueError(f"session already exists: {name}")
            saved = read(root, name)
            for key, value in policy.items():
                if saved.get(key) != value:
                    raise ValueError(f"session {name} has different {key}: saved {saved.get(key)!r}, requested {value!r}")
            return
        staging = Path(tempfile.mkdtemp(prefix=".creating-", dir=root))
        try:
            for child in ("home", "work", "artifacts"):
                (staging / child).mkdir(mode=0o700)
            seed_home(staging / "home", policy.get("family"))
            (staging / "session.json").write_text(json.dumps(policy, indent=2) + "\n")
            staging.rename(root / name)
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
