import argparse
import asyncio
from contextlib import ExitStack
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import sys
import tempfile

from . import proxy, session

BWRAP = "/usr/bin/bwrap"
INSIDE = "/run/agentwrap"
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def parser():
    cli = argparse.ArgumentParser(prog="agentwrap")
    commands = cli.add_subparsers(dest="action", required=True)
    new = commands.add_parser("new", help="create a session and run a command")
    new.add_argument("--network", choices=("public", "offline"), default="public")
    workspace = new.add_mutually_exclusive_group()
    workspace.add_argument("--rw", metavar="DIR", help="writable /workspace")
    workspace.add_argument("--ro", metavar="DIR", help="read-only /workspace")
    new.add_argument("--mount-ro", action="append", nargs=2, default=[], metavar=("SOURCE", "NAME"))
    new.add_argument("--mount-rw", action="append", nargs=2, default=[], metavar=("SOURCE", "NAME"))
    new.add_argument("--tool-dir", metavar="DIR", help="read-only tools on PATH at /opt/tools")
    new.add_argument("--deny-net", action="append", default=[], metavar="CIDR")
    new.add_argument("--service", nargs=3, action="append", default=[],
                     metavar=("DNS.NAME", "IP", "PORT"),
                     help="grant an exact internal TCP endpoint via a proxy alias")
    resume = commands.add_parser("resume", help="run a fresh command in an existing session")
    for cmd in (new, resume):
        cmd.add_argument("id", metavar="NAME")
        cmd.add_argument("--env", action="append", default=[], metavar="NAME",
                         help="grant a host environment variable for this invocation")
        cmd.add_argument("--secret", nargs=2, action="append", default=[], metavar=("NAME", "FILE"),
                         help="supply a read-only /run/secrets/NAME for this invocation")
    commands.add_parser("list", help="list saved sessions")
    commands.add_parser("show", help="inspect the saved policy").add_argument("id", metavar="NAME")
    return cli


def new_policy(root, args):
    grants = []
    if args.rw or args.ro:
        grants.append(session.grant(args.rw or args.ro, "/workspace", bool(args.rw), root))
    if args.tool_dir:
        grants.append(session.grant(args.tool_dir, "/opt/tools", False, root))
    for writable, mounts in ((False, args.mount_ro), (True, args.mount_rw)):
        for path, name in mounts:
            grants.append(session.grant(path, "/mnt/" + name, writable, root))
    services = {}
    for alias, address, port in args.service:
        alias = alias.lower().rstrip(".")
        if alias in services:
            raise ValueError(f"duplicate service alias: {alias}")
        services[alias] = [str(ipaddress.ip_address(address)), int(port)]
    return {"version": 1, "id": args.id, "network": args.network, "services": services,
            "deny": [str(ipaddress.ip_network(x)) for x in args.deny_net], "grants": grants}


def inherited(names):
    result = {}
    for key in names:
        if not ENV_NAME.fullmatch(key) or key not in os.environ:
            raise ValueError(f"missing or invalid environment grant: {key!r}")
        result[key] = os.environ[key]
    return result


def sandbox(stack, directory, policy, sock, env, secrets, command):
    args = [BWRAP, "--unshare-all", "--unshare-user", "--die-with-parent", "--cap-drop", "ALL",
            "--hostname", "agentwrap", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    fds = []

    def data(path, value):
        stream = stack.enter_context(tempfile.TemporaryFile(dir="/dev/shm"))
        stream.write(value.encode())
        stream.seek(0)
        fd = stream.fileno()
        fds.append(fd)
        args.extend(["--perms", "0400", "--ro-bind-data", str(fd), path])

    for name in ("bin", "sbin", "lib", "lib64", "share"):
        path = Path("/usr") / name
        if path.exists():
            args.extend(["--ro-bind", str(path), str(path)])
        if (Path("/") / name).is_symlink():
            args.extend(["--symlink", f"usr/{name}", f"/{name}"])

    uid, gid = os.getuid(), os.getgid()
    data("/etc/passwd", f"agent:x:{uid}:{gid}:Agent:/home/agent:/bin/bash\n")
    data("/etc/group", f"agent:x:{gid}:\n")
    data("/etc/hosts", "127.0.0.1 localhost agentwrap\n::1 localhost\n")
    data("/etc/nsswitch.conf", "passwd: files\ngroup: files\nhosts: files\n")
    data(f"{INSIDE}/env.json", json.dumps(env))
    for name, fd in secrets.items():
        fds.append(fd)
        args.extend(["--perms", "0400", "--ro-bind-data", str(fd), f"/run/secrets/{name}"])
    certs = "/etc/ssl/certs/ca-certificates.crt"
    args.extend(["--ro-bind", certs, certs])
    for name in ("inside.py", "relay.py"):
        args.extend(["--ro-bind", str(session.PACKAGE / name), f"{INSIDE}/{name}"])
    if sock is not None:
        args.extend(["--ro-bind", str(sock), f"{INSIDE}/public.sock"])

    own = {"home": "/home/agent", "artifacts": "/artifacts"}
    if not any(g["target"] == "/workspace" for g in policy["grants"]):
        own["work"] = "/workspace"
    for src, dst in own.items():
        fd = session.open_path(directory / src)
        stack.callback(os.close, fd)
        fds.append(fd)
        args.extend(["--bind-fd", str(fd), dst])
    for g in policy["grants"]:
        fd = stack.enter_context(session.pinned_grant(g))
        fds.append(fd)
        args.extend(["--bind-fd" if g["writable"] else "--ro-bind-fd", str(fd), g["target"]])
    interactive = all(os.isatty(fd) for fd in (0, 1, 2))
    if not interactive:
        args.append("--new-session")
    args.extend(["--remount-ro", "/", "--chdir", "/workspace", "--",
                 "/usr/bin/python3", "-IS", f"{INSIDE}/inside.py", *command])
    if interactive:
        # script owns the host terminal and relays to a new controlling PTY.
        # The sandbox can inject input only into this disposable inner PTY.
        args = ["/usr/bin/setpriv", "--pdeathsig", "KILL", "/usr/bin/script",
                "-qefc", "exec " + shlex.join(args), "/dev/null"]
    return args, fds


async def run(root, policy, env, secrets, command):
    runtime_env = {"PATH": "/opt/tools:/usr/bin:/bin", "HOME": "/home/agent",
                   "USER": "agent", "LOGNAME": "agent", "LANG": "C.UTF-8", "SHELL": "/bin/sh",
                   "TERM": os.environ.get("TERM", "xterm-256color"),
                   "CODEX_HOME": "/home/agent/.codex"}
    with ExitStack() as stack:
        sock = None
        if policy["network"] == "public":
            temp = stack.enter_context(tempfile.TemporaryDirectory(prefix="agentwrap-", dir="/tmp"))
            sock = Path(temp) / "public.sock"
            server = await proxy.listen(sock, tuple(map(ipaddress.ip_network, policy["deny"])),
                                        policy["services"])
            stack.callback(server.close)
        args, fds = sandbox(stack, root / policy["id"], policy, sock, env, secrets, command)
        child = await asyncio.create_subprocess_exec(*args, env=runtime_env, pass_fds=fds)
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, task.cancel, sig)
            stack.callback(loop.remove_signal_handler, sig)
        try:
            status = await child.wait()
        except asyncio.CancelledError as exc:
            if not exc.args:
                raise
            status = -int(exc.args[0])
        finally:
            if child.returncode is None:
                child.terminate()
                try:
                    await asyncio.wait_for(child.wait(), 2)
                except TimeoutError:
                    child.kill()
                    await child.wait()
        return status if status >= 0 else 128 - status


def main():
    cli = parser()
    raw = sys.argv[1:]
    sep = raw.index("--") if "--" in raw else len(raw)
    args = cli.parse_args(raw[:sep])
    command = raw[sep + 1:]
    if sep != len(raw) and (not command or args.action not in ("new", "resume")):
        cli.error("expected a command after -- for new or resume")
    root = session.state_root()
    try:
        if args.action == "list":
            if root.exists():
                session.private_dir(root)
                for path in sorted(root.iterdir()):
                    if session.NAME.fullmatch(path.name) and path.is_dir():
                        print(session.read(root, path.name)["id"])
            return 0
        if args.action == "show":
            print(json.dumps(session.read(root, args.id), indent=2))
            return 0
        env = inherited(args.env)
        with ExitStack() as stack:
            secrets = {}
            for name, path in args.secret:
                if not session.NAME.fullmatch(name) or name in secrets:
                    raise ValueError(f"invalid or duplicate secret name: {name!r}")
                source = session.open_path(Path(os.path.abspath(os.path.expanduser(path))))
                stack.callback(os.close, source)
                if not stat.S_ISREG(os.fstat(source).st_mode):
                    raise ValueError("secret must be a regular file")
                fd = os.open(f"/proc/self/fd/{source}", os.O_RDONLY)
                stack.callback(os.close, fd)
                secrets[name] = fd
            if args.action == "new":
                policy = new_policy(root, args)
                session.create(root, policy)
            else:
                policy = session.read(root, args.id)
            return asyncio.run(run(root, policy, env, secrets, command or ["/bin/bash"]))
    except (OSError, ValueError, RecursionError) as error:
        print(f"agentwrap: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
