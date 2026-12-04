import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import stat
import sys
import tempfile
import uuid

from . import github, peers, proxy, session
from .family import FAMILIES

BWRAP = "/usr/bin/bwrap"
INSIDE = "/run/agentwrap"
CODEX_PACKAGE_BIN = Path("/opt/agentwrap-bin/codex-package/bin")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def parser():
    cli = argparse.ArgumentParser(prog="agentwrap", description="Run coding agents in persistent Bubblewrap sandboxes.")
    commands = cli.add_subparsers(dest="action", required=True)
    new = commands.add_parser("new", help="create a session and run a command")
    named = commands.add_parser("run", help="create or reopen an agent with matching grants",
                                epilog="Pass native agent arguments after --. Example: "
                                       "agentwrap run codex --name audit --rw . --network public")
    named.add_argument("family", choices=FAMILIES)
    named.add_argument("--name", dest="id", metavar="NAME", help="durable session name (default: FAMILY- plus 12 random hex digits, printed on stderr)")
    edit = commands.add_parser("grant", help="update the grants of a stopped named agent")
    edit.add_argument("id", metavar="NAME")
    hub = commands.add_parser("hub", help="manage sandboxed agent services and phone connections")
    actions = hub.add_subparsers(dest="hub_action", required=True)
    actions.add_parser("login", help="sign in to ChatGPT in the hub’s private home")
    serve = actions.add_parser("serve", help="run the shared Codex host in the foreground")
    serve.add_argument("--auth-file", type=Path, help="grant a ChatGPT Codex auth.json to the coordinator")
    project = actions.add_parser("open", help="create or reopen a project chat with matching grants")
    project.add_argument("id", metavar="NAME")
    project.add_argument("--family", choices=FAMILIES, default="codex")
    restart = actions.add_parser("resume", help="start a saved managed chat by name and print its native ID")
    restart.add_argument("id", metavar="NAME")
    stop = actions.add_parser("stop", help="stop and disable the Codex hub or a named project service")
    stop.add_argument("id", nargs="?", metavar="NAME")
    worker = actions.add_parser("worker", help="run a managed project service in the foreground")
    worker.add_argument("id", metavar="NAME")
    for cmd in (named, project, edit):
        cmd.add_argument("--env-file", nargs=2, action="append", default=[], metavar=("NAME", "FILE"),
                         help="load an environment variable from a host file at each worker launch")
        cmd.add_argument("--secret-file", nargs=2, action="append", default=[], metavar=("NAME", "FILE"),
                         help="mount a host file at /run/secrets/NAME on each launch")
        cmd.add_argument("--github", action="append", default=[], metavar="OWNER/REPO",
                         help="grant direct Git access using a repository-specific deploy key")
        cmd.add_argument("--no-peer-read", action="store_true", help="omit other sessions' homes from this sandbox")
    project.add_argument("--prompt", help="opening message for a new chat (default: a brief greeting)")
    listing = actions.add_parser("list", help="show project chats and their routing status")
    listing.add_argument("--family", choices=FAMILIES, default="codex")
    listing.add_argument("--json", action="store_true", help="print machine-readable project status")
    pair = actions.add_parser("pair", help="request a native device pairing code or link")
    pair.add_argument("id", nargs="?", metavar="NAME", help="named OpenCode or Claude session")
    pair.add_argument("--remote", action="store_true", help="ask OpenCode to enable its remote tunnel")
    for flag in ("--ro", "--rw"):
        for cmd in (named, project, edit):
            cmd.add_argument(flag, action="append", default=[], metavar="PATH",
                             help="grant this path at its host location (repeatable)")
    workspace = new.add_mutually_exclusive_group()
    workspace.add_argument("--rw", metavar="DIR", help="writable /workspace")
    workspace.add_argument("--ro", metavar="DIR", help="read-only /workspace")
    new.add_argument("--tool-dir", metavar="DIR", help="read-only tools on PATH at /opt/tools")
    for cmd in (named, new, project, edit):
        cmd.add_argument("--mount-ro", action="append", nargs=2, default=[], metavar=("SOURCE", "NAME"))
        cmd.add_argument("--mount-rw", action="append", nargs=2, default=[], metavar=("SOURCE", "NAME"))
        cmd.add_argument("--network", choices=("public", "offline"), default=None if cmd is edit else "offline",
                         help="public proxy access (default: offline)")
        if cmd is not edit:
            cmd.add_argument("--private", action="store_true", help="exclude this home from other sessions' views")
        cmd.add_argument("--deny-net", action="append", default=[], metavar="CIDR")
        cmd.add_argument("--service", nargs=3, action="append", default=[], metavar=("DNS.NAME", "IP", "PORT"),
                         help="grant an exact internal TCP endpoint via a proxy alias")
        cmd.add_argument("--host-port", action="append", default=[], metavar="PORT[:HOST_PORT]",
                         help="forward sandbox loopback to host loopback (repeatable)")
    resume = commands.add_parser("resume", help="reopen a saved session with its existing grants")
    shell = commands.add_parser("shell", help="open a shell with a session's grants")
    for cmd in (new, resume, shell):
        cmd.add_argument("id", metavar="NAME")
    for cmd in (resume, named):
        cmd.add_argument("--foreground", action="store_true", help="use a directly launched native agent")
    for cmd in (new, resume, named, shell):
        cmd.add_argument("--env", action="append", default=[], metavar="NAME",
                         help="grant a host environment variable for this invocation")
        cmd.add_argument("--secret", nargs=2, action="append", default=[], metavar=("NAME", "FILE"),
                         help="supply a read-only /run/secrets/NAME for this invocation")
    commands.add_parser("list", help="list saved sessions")
    commands.add_parser("show", help="inspect the saved policy").add_argument("id", metavar="NAME")
    return cli


def new_policy(root, args):
    grants = []
    family = getattr(args, "family", None)
    home, cwd = "/home/agent", "/workspace"
    if family:
        home = str(Path.home().resolve())
        for writable, paths in ((False, args.ro), (True, args.rw)):
            for source in paths:
                target = str(Path(source).expanduser().resolve(strict=True))
                grants.append(session.grant(target, target, writable, root))
                if Path.cwd().is_relative_to(target):
                    cwd = str(Path.cwd())
    else:
        if args.rw or args.ro:
            grants.append(session.grant(args.rw or args.ro, "/workspace", bool(args.rw), root))
        if args.tool_dir:
            grants.append(session.grant(args.tool_dir, "/opt/tools", False, root))
    for writable, mounts in ((False, args.mount_ro), (True, args.mount_rw)):
        for path, name in mounts:
            session.validate_id(name)
            grants.append(session.grant(path, "/mnt/" + name, writable, root))
    grants.sort(key=lambda g: g["target"])
    ports = {}
    for value in args.host_port:
        local, _, dest = value.partition(":")
        if local in ports:
            raise ValueError(f"duplicate sandbox port: {local}")
        ports[local] = int(dest if ":" in value else local)
    services = {}
    for alias, address, port in args.service:
        alias = alias.lower().rstrip(".")
        if alias in services:
            raise ValueError(f"duplicate service alias: {alias}")
        services[alias] = [str(ipaddress.ip_address(address)), int(port)]
    extra = {}
    if getattr(args, "no_peer_read", False):
        extra["no_peer_read"] = True
    if getattr(args, "github", []):
        extra["github"] = sorted({github.repository(repo) for repo in args.github})
    from . import provider
    for field in ("env_file", "secret_file"):
        pairs = getattr(args, field, [])
        if pairs:
            pattern = ENV_NAME if field == "env_file" else session.NAME
            extra[field + "s"] = provider.file_references(pairs, pattern)
    return {**extra, "version": 2, "id": args.id, "network": args.network, "services": services,
            "ports": ports, "private": getattr(args, "private", False), "family": family, "home": home, "cwd": cwd,
            "deny": sorted({str(ipaddress.ip_network(x)) for x in args.deny_net}), "grants": grants}


def update_grants(root, args):
    base = session.read(root, args.id)
    if not base.get("family"):
        raise ValueError("grant requires a named agent session")
    args.family = base["family"]
    requested = new_policy(root, args)
    with ExitStack() as stack:
        try:
            stack.enter_context(session.directory_lock(root / args.id, wait=False))
        except BlockingIOError:
            raise ValueError(f"{args.id} is running; stop the worker before changing grants") from None
        current = session.effective(root, base)
        updated = dict(current)
        mounts = {g["target"]: g for g in current["grants"]}
        targets = set()
        for g in requested["grants"]:
            if g["target"] in targets:
                raise ValueError(f"duplicate grant target: {g['target']}")
            targets.add(g["target"])
            mounts[g["target"]] = g
        updated["grants"] = sorted(mounts.values(), key=lambda g: g["target"])
        for field in ("env_files", "secret_files", "services", "ports"):
            if requested.get(field):
                updated[field] = current.get(field, {}) | requested[field]
        for field in ("github", "deny"):
            if requested.get(field):
                updated[field] = sorted(set(current.get(field, [])) | set(requested[field]))
        if args.network:
            updated["network"] = args.network
        if args.no_peer_read:
            updated["no_peer_read"] = True
        session.validate(updated, args.id, root)
        for repo in requested.get("github", []):
            github.ensure(repo)
        if updated != current:
            session.save_access(root, base, updated)


def inherited(names):
    result = {}
    for key in names:
        if not ENV_NAME.fullmatch(key) or key not in os.environ:
            raise ValueError(f"missing or invalid environment grant: {key!r}")
        result[key] = os.environ[key]
    return result


def prepare_home_mount(home, relative, directory):
    # The session lock excludes another sandbox writer during mount setup.
    # Check every component of the backing home before bwrap uses it.
    with ExitStack() as stack:
        parent = stack.enter_context(session.directory_fd(home))
        for index, name in enumerate(relative.parts):
            want_dir = directory or index + 1 < len(relative.parts)
            if want_dir:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            else:
                try:
                    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
                except FileExistsError:
                    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            if not want_dir and not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"unsafe mount point in session home: {relative}")
            parent = fd


def mount_agent(stack, args, fds, family):
    executable = shutil.which(family)
    if not executable and family == "opencode":
        executable = shutil.which("opencode", path=str(Path.home() / ".opencode/bin"))
    if not executable:
        raise ValueError(f"standalone {family} executable not found on host PATH")
    binary = Path(executable).resolve(strict=True)
    bindir = Path("/opt/agentwrap-bin")
    release = binary.parent.parent
    packaged = (family == "codex" and binary.parent.name == "bin"
                and (release / "codex-package.json").is_file())
    target = CODEX_PACKAGE_BIN if packaged else bindir
    files = {family: binary}
    if family == "codex":
        for name in ("codex-exec-server", "codex-code-mode-host"):
            path = binary.with_name(name)
            if path.is_file():
                files[name] = path
    mounts = [(path, target / name, False) for name, path in files.items()]
    if packaged:
        # Codex locates its daemon distribution relative to the real executable.
        # Reconstruct the package from its program files inside the sandbox.
        mounts.append((release / "codex-package.json", target.parent / "codex-package.json", False))
        for name in ("codex-path", "codex-resources"):
            if (release / name).is_dir():
                mounts.append((release / name, target.parent / name, True))
    for path, dest, directory in mounts:
        fd = session.open_path(path)
        stack.callback(os.close, fd)
        mode = os.fstat(fd).st_mode
        if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
            raise ValueError(f"invalid agent package entry: {path}")
        fds.append(fd)
        args.extend(["--ro-bind-fd", str(fd), str(dest)])
    if packaged:
        for name in files:
            args.extend(["--symlink", str(target / name), str(bindir / name)])


def sandbox(stack, directory, policy, sockets, env, secrets, command, family, *,
            interactive=None, peer_view=True, home_files=None, internal_mounts=()):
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
    home = policy.get("home", "/home/agent")
    data("/etc/passwd", f"agent:x:{uid}:{gid}:Agent:{home}:/bin/bash\n")
    data("/etc/group", f"agent:x:{gid}:\n")
    data("/etc/hosts", "127.0.0.1 localhost agentwrap\n::1 localhost\n")
    data("/etc/nsswitch.conf", "passwd: files\ngroup: files\nhosts: files\n")
    data(f"{INSIDE}/env.json", json.dumps(env))
    data(f"{INSIDE}/launch.json", json.dumps(family))
    if policy.get("github"):
        github.mount(policy["github"], data)
    for name, fd in secrets.items():
        fds.append(fd)
        args.extend(["--perms", "0400", "--ro-bind-data", str(fd), f"/run/secrets/{name}"])
    certs = "/etc/ssl/certs/ca-certificates.crt"
    args.extend(["--ro-bind", certs, certs])
    for name in ("inside.py", "relay.py", "family.py", "live_shell.py", "native_service.py"):
        args.extend(["--ro-bind", str(session.PACKAGE / name), f"{INSIDE}/{name}"])
    for source, target, writable in internal_mounts:
        args.extend(["--bind" if writable else "--ro-bind", str(source), target])
    for sock in sockets:
        args.extend(["--ro-bind", str(sock), f"{INSIDE}/{sock.name}"])
    if policy.get("family"):
        mount_agent(stack, args, fds, policy["family"])
    if policy["version"] == 2 and peer_view and not policy.get("no_peer_read"):
        view = stack.enter_context(peers.view(directory.parent, directory.name))
        args.extend(["--ro-bind", str(view), "/agents"])
    own = {"home": home, "artifacts": "/artifacts"}
    if not any(g["target"] == "/workspace" for g in policy["grants"]):
        own["work"] = "/workspace"
    for src, dst in own.items():
        fd = session.open_path(directory / src)
        stack.callback(os.close, fd)
        fds.append(fd)
        args.extend(["--bind-fd", str(fd), dst])
    for g in policy["grants"]:
        fd = stack.enter_context(session.pinned_grant(g))
        target = Path(g["target"])
        if target.is_relative_to(home):
            prepare_home_mount(directory / "home", target.relative_to(home), stat.S_ISDIR(os.fstat(fd).st_mode))
        fds.append(fd)
        args.extend(["--bind-fd" if g["writable"] else "--ro-bind-fd", str(fd), g["target"]])
    for relative, content in (home_files or {}).items():
        prepare_home_mount(directory / "home", Path(relative), False)
        data(f"{home}/{relative}", content)
    if interactive is None:
        interactive = all(os.isatty(fd) for fd in (0, 1, 2))
    if not interactive:
        args.append("--new-session")
    args.extend(["--remount-ro", "/", "--chdir", policy.get("cwd", "/workspace"), "--",
                 "/usr/bin/python3", "-IS", f"{INSIDE}/inside.py", *command])
    if interactive:
        # script owns the host terminal and relays to a new controlling PTY.
        # The sandbox can inject input only into this disposable inner PTY.
        args = ["/usr/bin/setpriv", "--pdeathsig", "KILL", "/usr/bin/script",
                "-qefc", "exec " + shlex.join(args), "/dev/null"]
    return args, fds


@asynccontextmanager
async def process(root, policy, env, secrets, command, family, *, extra_sockets=(),
                  interactive=None, peer_view=True, home_files=None, internal_mounts=(), **stdio):
    home = policy.get("home", "/home/agent")
    runtime_env = {"PATH": "/opt/agentwrap-bin:/opt/tools:/usr/bin:/bin", "HOME": home,
                   "USER": "agent", "LOGNAME": "agent", "LANG": "C.UTF-8", "SHELL": "/bin/sh",
                   "TERM": os.environ.get("TERM", "xterm-256color"),
                   "CODEX_HOME": home + "/.codex"}
    with ExitStack() as stack:
        try:
            stack.enter_context(session.directory_lock(root / policy["id"], wait=False))
        except BlockingIOError:
            raise ValueError(f"session {policy['id']} is already running") from None
        if peer_view:
            from . import provider
            policy = session.effective(root, policy)
            env = provider.environment(policy.get("env_files", {})) | env
            secrets = dict(secrets)
            for name, path in policy.get("secret_files", {}).items():
                if name in secrets:
                    raise ValueError(f"duplicate secret: {name}")
                stream = stack.enter_context(provider.credential_file(Path(path)))
                secrets[name] = stream.fileno()
        if peer_view and policy.get("family"):
            live = root / policy["id"] / ".live"
            live.mkdir(mode=0o700, exist_ok=True)
            session.private_dir(live)
            endpoint = live / "shell.sock"
            endpoint.unlink(missing_ok=True)
            stack.callback(endpoint.unlink, missing_ok=True)
            internal_mounts = [*internal_mounts, (live, INSIDE + "/live", True)]
        sockets = list(extra_sockets)
        public = policy["network"] == "public"
        ports = policy.get("ports", {})
        if public or policy["services"] or ports or policy.get("github"):
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="agentwrap-", dir="/tmp")))
            if policy.get("github"):
                sock = temp / "github.sock"
                server = await proxy.github_ssh(sock, tuple(map(ipaddress.ip_network, policy["deny"])))
                stack.callback(server.close)
                sockets.append(sock)
            if public or policy["services"]:
                sock = temp / "public.sock"
                server = await proxy.listen(sock, tuple(map(ipaddress.ip_network, policy["deny"])),
                                            policy["services"], public=public)
                stack.callback(server.close)
                sockets.append(sock)
            for local, port in ports.items():
                sock = temp / f"port-{local}.sock"
                server = await proxy.forward_port(sock, port)
                stack.callback(server.close)
                sockets.append(sock)
        args, fds = sandbox(stack, root / policy["id"], policy, sockets, env, secrets, command, family,
                            interactive=interactive, peer_view=peer_view, home_files=home_files, internal_mounts=internal_mounts)
        child = await asyncio.create_subprocess_exec(*args, env=runtime_env, pass_fds=fds, **stdio)
        try:
            yield child
        finally:
            if child.returncode is None:
                child.terminate()
                try:
                    await asyncio.wait_for(child.wait(), 2)
                except TimeoutError:
                    child.kill()
                    await child.wait()


async def run(root, policy, env, secrets, command, family, **sandbox_options):
    async with process(root, policy, env, secrets, command, family, **sandbox_options) as child:
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        with ExitStack() as stack:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                loop.add_signal_handler(sig, task.cancel, sig)
                stack.callback(loop.remove_signal_handler, sig)
            try:
                status = await child.wait()
            except asyncio.CancelledError as exc:
                if not exc.args:
                    raise
                status = -int(exc.args[0])
    return status if status >= 0 else 128 - status


def active_shell(root, policy):
    path = root / policy["id"] / ".live/shell.sock"
    try:
        fd = session.open_path(path)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise ValueError("invalid active shell socket")
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            connection.connect(f"/proc/self/fd/{fd}")
        except ConnectionRefusedError:
            connection.close()
            return None
        return connection
    finally:
        os.close(fd)


def main():
    cli = parser()
    raw = sys.argv[1:]
    sep = raw.index("--") if "--" in raw else len(raw)
    args = cli.parse_args(raw[:sep])
    command = raw[sep + 1:]
    if sep != len(raw) and args.action not in ("new", "run", "resume", "shell"):
        cli.error("expected arguments after -- for this launch")
    root = session.state_root()
    try:
        if args.action == "hub":
            from . import hub
            return asyncio.run(hub.command(root, args))
        if args.action == "grant":
            update_grants(root, args)
            return 0
        if args.action == "list":
            if root.exists():
                for saved in session.sessions(root):
                    label = saved["id"]
                    if saved.get("family"):
                        label += f"\t{saved['family']}\t{saved['cwd']}"
                    print(label)
            return 0
        if args.action == "show":
            print(json.dumps(session.effective(root, session.read(root, args.id)), indent=2))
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
            if args.action in ("new", "run"):
                if not args.id:
                    args.id = f"{args.family}-{uuid.uuid4().hex[:12]}"
                    print(f"agentwrap session: {args.id}", file=sys.stderr)
                policy = new_policy(root, args)
                policy = session.create(root, policy, reuse=args.action == "run")
            else:
                policy = session.read(root, args.id)
            if args.action == "shell":
                connection = active_shell(root, policy)
                if connection is not None:
                    if env or secrets:
                        connection.close()
                        raise ValueError("an attached shell already has the running session's grants")
                    from . import live_shell
                    return live_shell.client(connection, command or ["/bin/bash"])
            family = None if args.action == "shell" else policy.get("family")
            managed = (not getattr(args, "foreground", False) and not command and not env and not secrets
                       and all(os.isatty(fd) for fd in (0, 1, 2)))
            if managed and family in ("opencode", "claude"):
                base = root / policy["id"]
                legacy = ".claude/projects" if family == "claude" else ".local/share/opencode"
                if not (base / "provider.json").exists() and (base / "home" / legacy).is_dir():
                    return asyncio.run(run(root, policy, env, secrets, command, family))
                from . import provider
                thread = asyncio.run(provider.open_project(root, policy))
                return provider.attach(root, policy, thread)
            if family == "codex" and managed:
                from . import hub
                # Sessions created by older foreground runs keep their native history.
                history = root / policy["id"] / "home/.codex/sessions"
                if not any(history.glob("*/*/*/rollout-*.jsonl")):
                    return asyncio.run(hub.terminal(root, policy))
            if not family and not command:
                command = ["/bin/bash"]
            return asyncio.run(run(root, policy, env, secrets, command, family))
    except (OSError, ValueError, RecursionError) as error:
        print(f"agentwrap: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
