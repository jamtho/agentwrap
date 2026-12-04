"""Host-side shared Codex supervisor. Only the coordinator can reach the worker bridge."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, closing
import hmac
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import stat
import sys
import tempfile

from . import attachments, cli, exports, session
from .codex_rpc import CodexRPC

PORT = 17846  # Inside the coordinator's private network namespace.
LIMIT = 16 * 1024 * 1024
PIPE = asyncio.subprocess.PIPE
GREETING = "Reply briefly that this project chat is ready. Do not use any tools."
NO_LOCAL = 'include_local = false\ndefault = "none"\n'


class RoutingError(ValueError):
    """Stop the coordinator after an inconsistent or ambiguous routing acknowledgement."""


def setup(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    session.private_dir(root)
    base = root / ".hub"
    with session.directory_lock(root):
        for path in (base, base / "home", base / "artifacts", base / "work"):
            path.mkdir(mode=0o700, exist_ok=True)
            session.private_dir(path)
        if not (base / "home/.codex").exists():
            session.seed_home(base / "home", "codex")
    return base


def native_socket_dir():
    return f"/tmp/codex-daemon-{os.getuid()}"


def migrate_pairing(base):
    # Codex 0.172 keys stdio enrollments by client name. Multi-client servers
    # use the empty key. Retain the old row and any newer enrollment.
    path = base / "home/.codex/state_5.sqlite"
    if not path.is_file():
        return
    with closing(sqlite3.connect(path)) as db, db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='remote_control_enrollments'").fetchone():
            db.execute("""
                INSERT OR IGNORE INTO remote_control_enrollments
                    (websocket_url, account_id, app_server_client_name, server_id, environment_id,
                     server_name, updated_at, remote_control_enabled)
                SELECT websocket_url, account_id, '', server_id, environment_id, server_name,
                       updated_at, remote_control_enabled
                  FROM remote_control_enrollments WHERE app_server_client_name='agentwrap'
            """)


def coordinator_policy(network="public", ports=None):
    return {"id": ".hub", "version": 2, "family": "codex", "network": network, "ports": ports or {},
            "private": True, "grants": [], "deny": [], "services": {}, "home": "/home/agent", "cwd": "/workspace"}


class Projects:
    def __init__(self, root, db, uploads=None):
        self.uploads = uploads
        self.root = root
        self.db = db
        db.execute("CREATE TABLE IF NOT EXISTS projects "
                   "(name TEXT PRIMARY KEY, policy_hash TEXT NOT NULL, thread TEXT UNIQUE, opened INTEGER NOT NULL DEFAULT 0)")
        db.execute("CREATE TABLE IF NOT EXISTS stopped (name TEXT PRIMARY KEY)")
        if uploads:
            exports.setup(db)
        self.stopped = {name for name, in db.execute("SELECT name FROM stopped")}
        self.connections = {}
        self.environments = {}
        self.workers = {}
        self.settings = {}
        self.verified = {}
        self.errors = {}
        self.closed = asyncio.Queue()
        self.lock = asyncio.Lock()

    def notify(self, method, params):
        thread = params.get("threadId")
        if self.uploads and method == "item/completed":
            exports.record(self.db, thread, params["item"])
        if method == "thread/settings/updated":
            selected = params["threadSettings"].get("environments")
            if thread in self.settings:
                future = self.settings[thread]
                if not future.done():
                    future.set_result(selected)
            elif thread in self.verified:
                actual = [(e["environmentId"], e["cwd"]) for e in selected or []]
                if actual and actual != [self.verified[thread]]:
                    raise RoutingError("Codex changed a managed chat to an unexpected executor")
                if not actual:
                    del self.verified[thread]
                    self.closed.put_nowait(thread)
        if method == "thread/closed" and thread in self.verified:
            del self.verified[thread]
            self.closed.put_nowait(thread)

    async def restore_closed(self):
        while True:
            thread = await self.closed.get()
            async with self.lock:
                row = self.db.execute("SELECT name FROM projects WHERE thread=?", (thread,)).fetchone()
                if row:
                    await self.restore(row[0])

    async def restore(self, name):
        try:
            if name not in self.stopped:
                await self.attach(name)
        except RoutingError:
            raise
        except (ValueError, OSError) as exc:
            self.errors[name] = str(exc) or type(exc).__name__
            print(f"agentwrap: {name}: {self.errors[name]}", file=sys.stderr, flush=True)

    async def relay_worker(self, ws):
        from websockets.exceptions import ConnectionClosed
        route = ws.request.path
        worker = self.workers.get(route)
        if not worker or worker[0]["id"] in self.stopped or not hmac.compare_digest(ws.request.headers.get("Authorization", ""),
                                                  "Bearer " + worker[1]):
            await ws.close(1008, "unknown worker")
            return
        policy = worker[0]
        task = asyncio.current_task()
        connections = self.connections.setdefault(policy["id"], {})
        connections[task] = ws
        try:
            async with cli.process(self.root, policy, {}, {},
                                   ["/opt/agentwrap-bin/codex-exec-server", "--listen", "stdio://"], None,
                                   interactive=False, stdin=PIPE, stdout=PIPE, limit=LIMIT,
                                   internal_mounts=[self.uploads.project_mount(policy["id"])] if self.uploads else []) as proc:
                async def inbound():
                    async for frame in ws:
                        if not isinstance(frame, str) or "\n" in frame or "\r" in frame:
                            raise ValueError("invalid executor frame")
                        proc.stdin.write(frame.encode() + b"\n")
                        await proc.stdin.drain()

                async def outbound():
                    while line := await proc.stdout.readline():
                        await ws.send(line.decode().rstrip("\r\n"))

                tasks = [asyncio.create_task(f()) for f in (inbound, outbound)]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except ConnectionClosed:
            pass
        except (OSError, ValueError) as exc:
            print(f"agentwrap: executor {policy['id']}: {exc}", file=sys.stderr, flush=True)
            await ws.close(1011, "executor unavailable")
        finally:
            connections.pop(task, None)

    async def attach(self, name, *, create=False):
        expected, thread = self.db.execute(
            "SELECT policy_hash, thread FROM projects WHERE name=?", (name,)).fetchone()
        policy = session.read(self.root, name)
        if policy.get("family") != "codex" or session.fingerprint(policy) != expected:
            raise ValueError(f"{name}: saved project policy changed")
        for grant in session.effective(self.root, policy)["grants"]:
            # Report a replaced grant before advertising an executor. Mount setup
            # independently checks and pins the same identity for the worker.
            with session.pinned_grant(grant):
                pass
        # The ID fits Codex's restricted alphabet even for dotted or 64-character session names.
        eid = self.environments.setdefault(name, expected)
        route = "/" + eid
        if route not in self.workers:
            token = secrets.token_urlsafe(32)
            self.workers[route] = (policy, token)
            try:
                await self.rpc.call("environment/add", {"environmentId": eid,
                                    "execServerUrl": f"ws://127.0.0.1:{PORT}{route}",
                                    "authBearerToken": token, "connectTimeoutMs": 5000})
            except BaseException:
                del self.workers[route]
                raise
        info = await self.rpc.call("environment/info", {"environmentId": eid})
        if info.get("cwd") != Path(policy["cwd"]).as_uri():
            raise RoutingError(f"{name}: executor did not confirm the project working directory")
        if thread in self.verified:
            return thread
        selection = [{"environmentId": eid, "cwd": policy["cwd"]}]
        if thread is None:
            if not create:
                raise ValueError("creation interrupted; run hub open again")
            result = await self.rpc.call("thread/start", {"cwd": "/workspace", "environments": [],
                                         "approvalPolicy": "never", "sandbox": "danger-full-access"})
            thread = result["thread"]["id"]
            # Naming materializes an empty chat in Codex before we commit its ID.
            await self.rpc.call("thread/name/set", {"threadId": thread, "name": name})
            with self.db:
                self.db.execute("UPDATE projects SET thread=? WHERE name=?", (thread, name))
        else:
            result = await self.rpc.call("thread/resume", {"threadId": thread, "excludeTurns": True})
            if result["thread"]["id"] != thread:
                raise RoutingError(f"{name}: Codex resumed a different thread")
        future = asyncio.get_running_loop().create_future()
        self.settings[thread] = future
        try:
            await self.rpc.call("thread/settings/update", {"threadId": thread, "environments": selection,
                                "approvalPolicy": "never", "sandboxPolicy": {"type": "dangerFullAccess"}})
            confirmed = await asyncio.wait_for(future, 10)
            if not confirmed or [(e["environmentId"], e["cwd"]) for e in confirmed] != [(eid, policy["cwd"])]:
                raise RoutingError(f"{name}: Codex did not confirm the assigned executor")
        except (ValueError, OSError) as exc:
            # An ambiguous update may have taken effect. Stop the paired server
            # before serving more turns with an unconfirmed assignment.
            raise RoutingError(f"{name}: could not verify thread settings: {exc}") from exc
        finally:
            self.settings.pop(thread, None)
        self.verified[thread] = (eid, policy["cwd"])
        self.errors.pop(name, None)
        return thread

    async def request(self, req):
        async with self.lock:
            action = req["action"]
            if action == "list":
                rows = []
                for name, thread, eid in self.db.execute("SELECT name, thread, policy_hash FROM projects ORDER BY name"):
                    status = "unavailable"
                    error = self.errors.get(name)
                    if name in self.stopped:
                        status, error = "stopped", None
                    elif thread in self.verified:
                        info = await self.rpc.call("environment/status", {"environmentId": self.verified[thread][0]})
                        status, error = info["status"], info.get("error")
                    rows.append({"name": name, "thread": thread, "status": status, "error": error})
                return rows
            if action == "pair":
                await self.rpc.call("remoteControl/enable", {})
                pair = await self.rpc.call("remoteControl/pairing/start", {"manualCode": True})
                if not pair.get("manualPairingCode"):
                    raise ValueError("Codex did not issue a manual pairing code")
                return pair["manualPairingCode"]
            if action == "route":
                name = session.validate_id(req["name"])
                assigned = self.verified.get(req["thread"])
                if name in self.stopped or not assigned or assigned[0] != self.environments.get(name):
                    raise ValueError(f"{name} has no active executor")
                return self.environments[name]
            if action == "stop":
                name = session.validate_id(req["name"])
                row = self.db.execute("SELECT thread FROM projects WHERE name=?", (name,)).fetchone()
                if not row:
                    raise ValueError(f"{name} has no managed Codex worker")
                with self.db:
                    self.db.execute("INSERT OR IGNORE INTO stopped VALUES (?)", (name,))
                if name in self.stopped:
                    return None
                self.stopped.add(name)
                self.verified.pop(row[0], None)
                previous = self.environments.get(name)
                if previous:
                    self.workers.pop("/" + previous, None)
                # A new exec-server process cannot resume the previous native transport session.
                self.environments[name] = secrets.token_hex(32)
                connections = self.connections.get(name, {}).copy()
                await asyncio.gather(*(ws.close(1001, "project stopped") for ws in connections.values()))
                await asyncio.gather(*connections, return_exceptions=True)
                return None
            if action not in ("open", "resume"):
                raise ValueError("unknown hub request")
            name = session.validate_id(req["name"])
            policy = session.read(self.root, name)
            if policy.get("family") != "codex":
                raise ValueError("expected a Codex session")
            if action == "resume" and not self.db.execute("SELECT 1 FROM projects WHERE name=?", (name,)).fetchone():
                raise ValueError(f"{name} has no managed Codex worker")
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO projects (name, policy_hash) VALUES (?,?)",
                                (name, session.fingerprint(policy)))
                self.db.execute("DELETE FROM stopped WHERE name=?", (name,))
            self.stopped.discard(name)
            thread = await self.attach(name, create=True)
            opened, = self.db.execute("SELECT opened FROM projects WHERE name=?", (name,)).fetchone()
            if not opened:
                # A brand-new empty thread is invisible in Codex's chat list.
                # If the previous open was interrupted after submission, the
                # native turn history tells us whether it already started.
                history = await self.rpc.call("thread/turns/list", {"threadId": thread, "limit": 1})
                if not history["data"]:
                    text = req.get("prompt") or GREETING
                    await self.rpc.call("turn/start", {"threadId": thread, "input": [{"type": "text", "text": text}]})
                with self.db:
                    self.db.execute("UPDATE projects SET opened=1 WHERE name=?", (name,))
            return thread

    async def operator(self, reader, writer):
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 10))
            result = {"result": await self.request(request)}
        except RoutingError as exc:
            if self.rpc.process.returncode is None:
                self.rpc.process.kill()
            result = {"error": str(exc)}
        except (OSError, ValueError, sqlite3.Error, KeyError) as exc:
            result = {"error": str(exc) or type(exc).__name__}
        try:
            writer.write((json.dumps(result) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()


def auth_contents(path):
    fd = session.open_path(path.expanduser().absolute())
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("--auth-file must be a regular file")
        return Path(f"/proc/self/fd/{fd}").read_text()
    finally:
        os.close(fd)


@asynccontextmanager
async def running(root, auth=None, *, network="public", ports=None):
    try:
        from websockets.asyncio.server import unix_serve
        from websockets.exceptions import InvalidMessage
    except ImportError:
        raise ValueError("the hub needs websockets; install agentwrap with its package dependencies") from None
    base = setup(root)
    async with AsyncExitStack() as stack:
        # The sandbox holds the lock on .hub itself. Take a separate supervisor
        # lease before touching the operator socket or opening the routing store.
        lease = base / "supervisor"
        lease.mkdir(mode=0o700, exist_ok=True)
        try:
            stack.enter_context(session.directory_lock(lease, wait=False))
        except BlockingIOError:
            raise ValueError("hub is already running") from None
        db = stack.enter_context(closing(sqlite3.connect(base / "projects.sqlite")))
        binary = attachments.server_binary()
        uploads = attachments.Store(base) if binary else None
        projects = Projects(root, db, uploads)
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="agentwrap-hub-", dir="/tmp")))
        bridge = temp / f"port-{PORT}.sock"
        server = await unix_serve(projects.relay_worker, str(bridge), max_size=LIMIT, compression=None)

        async def close_bridge():
            server.close()
            await server.wait_closed()

        stack.push_async_callback(close_bridge)
        files = {".codex/environments.toml": NO_LOCAL}
        if auth:
            files[".codex/auth.json"] = auth_contents(auth)
        # Codex places the real Unix socket in its reserved, executor-local
        # directory. Only the coordinator and disposable terminal clients see it.
        transport = base / "transport"
        transport.mkdir(mode=0o700, exist_ok=True)
        session.private_dir(transport)
        inside = native_socket_dir()
        migrate_pairing(base)
        command = ["codex", "app-server"]
        coordinator_env = {"CODEX_EXEC_SERVER_URL": "none"}
        sockets = [bridge]
        mounts = [(transport, inside, True)]
        if uploads:
            upload_socket = temp / "attachments.sock"
            upload_server = await asyncio.start_unix_server(uploads.client, path=upload_socket)
            await stack.enter_async_context(upload_server)
            sockets.append(upload_socket)
            # Codex resolves code-mode-host and other helpers relative to its executable.
            program = str(cli.CODEX_PACKAGE_BIN / "codex-app-server")
            mounts.extend([(binary, program, False), (uploads.published, attachments.MOUNT, False),
                           (session.PACKAGE / "export_reader.py", cli.INSIDE + "/export_reader.py", False)])
            coordinator_env["AGENTWRAP_NATIVE_ATTACHMENTS"] = "1"
            command = [program]
        proc = await stack.enter_async_context(cli.process(
            root, coordinator_policy(network, ports), coordinator_env, {},
            [*command, "--listen", f"unix://{inside}/app.sock"], None,
            interactive=False, peer_view=False, extra_sockets=sockets, home_files=files,
            internal_mounts=mounts, stdin=asyncio.subprocess.DEVNULL))
        async with asyncio.timeout(25):
            while proc.returncode is None:
                try:
                    socket = await native_connection(base)
                    break
                except (FileNotFoundError, ConnectionRefusedError, InvalidMessage):
                    await asyncio.sleep(.05)
            else:
                raise ValueError(f"Codex app server exited with status {proc.returncode}")
        stack.push_async_callback(socket.close)
        projects.rpc = CodexRPC(proc, socket, projects.notify)
        reader = asyncio.create_task(projects.rpc.read())

        async def cancel(task):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        stack.push_async_callback(cancel, reader)
        await projects.rpc.initialize()
        for (name,) in db.execute("SELECT name FROM projects ORDER BY name").fetchall():
            await projects.restore(name)
        if uploads:
            for (thread,) in db.execute("SELECT thread FROM projects WHERE thread IS NOT NULL").fetchall():
                try:
                    await exports.recover(db, projects.rpc, thread)
                except (ValueError, OSError) as exc:
                    print(f"agentwrap: could not index saved artifact links for {thread}: {exc}", file=sys.stderr)
        watcher = asyncio.create_task(projects.restore_closed())
        supervisor = asyncio.gather(reader, watcher)
        stack.push_async_callback(cancel, supervisor)
        stack.push_async_callback(cancel, watcher)
        sock = base / "control.sock"
        sock.unlink(missing_ok=True)
        # Unix socket addresses are short even when the state root is deeply nested.
        fd = stack.enter_context(session.directory_fd(base))
        operator = await asyncio.start_unix_server(projects.operator, path=f"/proc/self/fd/{fd}/control.sock",
                                                   limit=LIMIT)
        stack.callback(sock.unlink, missing_ok=True)
        await stack.enter_async_context(operator)
        yield projects, supervisor


async def command(root, args):
    from . import provider, service
    if args.hub_action == "stop":
        family = "codex"
        if args.id:
            policy = session.read(root, args.id)
            if policy.get("family") == "codex":
                await request(root, {"action": "stop", "name": args.id})
                return 0
            provider.configuration(root, policy)
            family = policy["family"]
        await asyncio.to_thread(service.systemctl, "disable", "--now", service.unit_name(root, family, args.id))
        return 0
    if args.hub_action == "resume":
        policy = session.read(root, args.id)
        if policy.get("family") == "codex":
            thread = await request(root, {"action": "resume", "name": args.id})
        elif policy.get("family") in ("opencode", "claude"):
            provider.configuration(root, policy)
            thread = await provider.open_project(root, policy)
        else:
            raise ValueError("expected a named agent project")
        print(thread)
        return 0
    if args.hub_action == "worker":
        return await provider.serve(root, args.id)
    if args.hub_action == "list" and args.family != "codex":
        return await provider.list_projects(root, args.family, args.json)
    if args.hub_action == "pair" and args.id:
        return await provider.pair_project(root, args.id, args.remote)
    if args.hub_action == "pair" and args.remote:
        raise ValueError("--remote requires an OpenCode project name")
    if args.hub_action == "login":
        setup(root)
        return await cli.run(root, coordinator_policy(), {}, {}, ["codex", "login", "--device-auth"], None,
                             peer_view=False, home_files={".codex/environments.toml": NO_LOCAL})
    if args.hub_action == "serve":
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        async with AsyncExitStack() as stack:
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                loop.add_signal_handler(sig, stop.set)
                stack.callback(loop.remove_signal_handler, sig)
            _, supervisor = await stack.enter_async_context(running(root, args.auth_file))
            print("agentwrap hub ready", flush=True)
            waiter = asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait([supervisor, waiter], return_when=asyncio.FIRST_COMPLETED)
                if supervisor in done:
                    supervisor.result()
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
        return 0
    req = {"action": args.hub_action}
    if args.hub_action == "open":
        policy = cli.new_policy(root, args)
        policy = session.create(root, policy, reuse=True)
        if policy["family"] != "codex":
            if args.prompt:
                raise ValueError("--prompt is supported by hub open for Codex")
            print(await provider.open_project(root, policy))
            return 0
        req.update(name=args.id, prompt=args.prompt)
    result = await request(root, req)
    if args.hub_action == "pair":
        print(f"Enter this code on your phone: {result}")
    elif args.hub_action == "open":
        print(result)
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result:
            fields = [row["name"], row["status"], row["thread"] or "-"]
            if row["error"]:
                fields.append(row["error"])
            print("\t".join(fields))
    return 0



async def request(root, req):
    from . import service

    async def streams():
        with session.directory_fd(root / ".hub") as fd:
            return await asyncio.open_unix_connection(f"/proc/self/fd/{fd}/control.sock", limit=LIMIT)

    try:
        r, w = await streams()
    except (FileNotFoundError, ConnectionRefusedError):
        await asyncio.to_thread(service.ensure, root, "codex")
        try:
            async with asyncio.timeout(60):
                while True:
                    try:
                        r, w = await streams()
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        await asyncio.sleep(.1)
        except TimeoutError:
            name = service.unit_name(root, "codex")
            raise ValueError(f"Codex hub startup timed out. Inspect journalctl --user -u {name}") from None
    try:
        w.write((json.dumps(req) + "\n").encode())
        await w.drain()
        line = await r.readline()
        if not line:
            raise ValueError("hub disconnected")
        reply = json.loads(line)
    finally:
        w.close()
        await w.wait_closed()
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply["result"]


async def native_connection(base):
    from websockets.asyncio.client import unix_connect
    target = Path(os.readlink(base / "transport/app.sock"))
    if str(target.parent) != native_socket_dir():
        raise ValueError("unexpected native Codex socket location")
    fd = session.open_path(base / "transport" / target.name)
    try:
        return await unix_connect(f"/proc/self/fd/{fd}", max_size=LIMIT)
    finally:
        os.close(fd)


async def terminal_bridge(client, base, thread, policy):
    from websockets.exceptions import ConnectionClosed
    try:
        async with await native_connection(base) as server:
            async def requests():
                async for frame in client:
                    message = json.loads(frame)
                    method = message.get("method")
                    params = message.get("params") or {}
                    if (method in ("thread/start", "thread/fork") or
                            ("threadId" in params and params["threadId"] != thread)):
                        await client.send(json.dumps({"id": message["id"], "error": {"code": -32602,
                                              "message": "Open another session with agentwrap run"}}))
                        continue
                    if method in ("turn/start", "thread/settings/update", "thread/resume"):
                        if params.get("threadId") != thread:
                            raise ValueError("missing managed thread ID")
                        # Native TUIs can send a cwd on every turn, which selects
                        # the default (disabled) executor unless made explicit.
                        params.pop("cwd", None)
                        if method != "thread/resume":
                            eid = await request(base.parent, {"action": "route", "name": policy["id"], "thread": thread})
                            params["environments"] = [{"environmentId": eid, "cwd": policy["cwd"]}]
                        frame = json.dumps(message)
                    await server.send(frame)

            async def responses():
                async for frame in server:
                    await client.send(frame)

            tasks = [asyncio.create_task(requests()), asyncio.create_task(responses())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except ConnectionClosed:
        pass


async def terminal(root, policy):
    thread = await request(root, {"action": "open", "name": policy["id"]})
    # The TUI can issue privileged operator RPCs, so do not mount its endpoint
    # or store its configuration in any project-controlled sandbox.
    with tempfile.TemporaryDirectory(prefix="agentwrap-terminal-") as temp:
        path = Path(temp)
        for directory in ("work", "home", "artifacts"):
            (path / directory).mkdir(mode=0o700)
        (path / "home/.codex").mkdir(mode=0o700)
        client = coordinator_policy("offline")
        client["id"] = path.name
        from websockets.asyncio.server import unix_serve
        gateway = path / "port-17847.sock"
        async def bridge(socket):
            await terminal_bridge(socket, root / ".hub", thread, policy)
        async with unix_serve(bridge, str(gateway), max_size=LIMIT):
            return await cli.run(path.parent, client, {}, {},
                                 ["codex", "--remote", "ws://127.0.0.1:17847", "resume", thread], None,
                                 peer_view=False, extra_sockets=[gateway])
