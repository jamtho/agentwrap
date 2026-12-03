"""Host-side control of a native service in one saved project sandbox."""

import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import uuid

from . import cli, live_shell, service, session


def configuration(root, policy, references=None, *, create=False):
    base = root / policy["id"]
    path = base / "provider.json"
    fingerprint = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
    with session.directory_lock(root):
        if not path.exists():
            if not create:
                raise ValueError(f"{policy['id']} has no managed provider")
            identifier = uuid.uuid4()
            if policy["family"] == "opencode":
                identifier = "ses_" + identifier.hex[:26]
            data = {"policy": fingerprint, "session": str(identifier), "env_files": references or {}}
            with tempfile.NamedTemporaryFile(mode="w", dir=base, delete=False) as tmp:
                json.dump(data, tmp)
            os.replace(tmp.name, path)
        data = json.loads(path.read_text())
        if data["policy"] != fingerprint:
            raise ValueError("the managed project's grants have changed")
        if references is not None and data["env_files"] != references:
            raise ValueError("saved provider credential references differ; use resume or another name")
        return data


def env_references(pairs):
    refs = {}
    for key, path in pairs:
        if not cli.ENV_NAME.fullmatch(key) or key in refs:
            raise ValueError(f"invalid or duplicate variable: {key}")
        location = Path(path).expanduser().absolute()
        with credential_file(location):
            refs[key] = str(location)
    return refs


@contextmanager
def credential_file(path):
    fd = session.open_path(path)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"expected a regular credential file: {path}")
        with open(f"/proc/self/fd/{fd}", encoding="utf-8") as source:
            yield source
    finally:
        os.close(fd)


def environment(data):
    env = {}
    for key, path in data["env_files"].items():
        with credential_file(Path(path)) as source:
            env[key] = source.read().rstrip("\r\n")
    return env


async def serve(root, name):
    policy = session.read(root, name)
    family = policy["family"]
    if family not in ("opencode", "claude"):
        raise ValueError("expected an OpenCode or Claude session")
    data = configuration(root, policy)
    env = environment(data)
    state = root / name / ".provider"
    state.mkdir(mode=0o700, exist_ok=True)
    session.private_dir(state)
    vendor = cli.INSIDE + "/provider"
    if family == "opencode":
        env.update(XDG_DATA_HOME=vendor + "/data", XDG_STATE_HOME=vendor + "/state")
    else:
        env["CLAUDE_CONFIG_DIR"] = vendor + "/claude"
    cmd = ["/usr/bin/python3", "-IS", cli.INSIDE + "/native_service.py", family, name, data["session"]]
    async with cli.process(root, policy, env, {}, cmd, None, interactive=False,
                           internal_mounts=[(state, vendor, True)], stdin=asyncio.subprocess.DEVNULL,
                           stdout=asyncio.subprocess.PIPE) as proc:
        if await asyncio.wait_for(proc.stdout.readline(), 35) != b"agentwrap-ready\n":
            raise ValueError(f"{family} failed to initialize")
        service.notify_ready()
        return await proc.wait()


async def open_project(root, policy, references=None):
    data = configuration(root, policy, references, create=True)
    await asyncio.to_thread(service.ensure, root, policy["family"], policy["id"])
    return data["session"]


def attach(root, policy, thread, command=None):
    connection = cli.active_shell(root, policy)
    if connection is None:
        raise ValueError("the managed project service is unavailable")
    if command is None:
        if policy["family"] == "opencode":
            command = ["opencode", "--session", thread, "--auto", policy["cwd"]]
        else:
            command = ["tmux", "-S", "/tmp/agentwrap-claude.sock", "attach-session", "-t", "agent"]
    return live_shell.client(connection, command)


async def list_projects(root, family, as_json):
    rows = []
    for policy in session.sessions(root) if root.exists() else ():
        name = policy["id"]
        if policy.get("family") != family or not (root / name / "provider.json").exists():
            continue
        info = configuration(root, policy)
        unit = service.unit_name(root, family, name)
        proc = await asyncio.create_subprocess_exec("/usr/bin/systemctl", "--user", "is-active", unit,
                                                    stdout=asyncio.subprocess.PIPE)
        output, _ = await proc.communicate()
        rows.append(dict(name=name, thread=info["session"], status=output.decode().strip(), unit=unit))
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            print(row["name"], row["status"], row["thread"], sep="\t")
    return 0


async def pair_project(root, name, remote):
    policy = session.read(root, name)
    family = policy["family"]
    if family not in ("opencode", "claude"):
        raise ValueError("use hub pair without a project name for Codex")
    if remote and family != "opencode":
        raise ValueError("--remote is an OpenCode pairing option")
    if remote and policy["network"] != "public":
        raise ValueError("OpenCode's remote tunnel requires a project created with --network public")
    data = configuration(root, policy)
    await asyncio.to_thread(service.ensure, root, family, name)
    if family == "claude":
        print(f"Resume {name} to sign in to Claude Code. Open {name} in the same account's Claude app.")
        return 0
    argv = ["opencode", "pair"]
    if remote:
        argv.append("--remote")
    return attach(root, policy, data["session"], argv)
