"""Host-side shared Codex supervisor. Only the coordinator can reach the worker bridge."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, closing
import hashlib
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

from . import cli, session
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


def coordinator_policy(network="public", ports=None):
    return {"id": ".hub", "version": 2, "family": "codex", "network": network, "ports": ports or {},
            "private": True, "grants": [], "deny": [], "services": {}, "home": "/home/agent", "cwd": "/workspace"}


def digest(policy):
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


class Projects:
    def __init__(self, root, db):
        self.root = root
        self.db = db
        db.execute("CREATE TABLE IF NOT EXISTS projects "
                   "(name TEXT PRIMARY KEY, policy_hash TEXT NOT NULL, thread TEXT UNIQUE, opened INTEGER NOT NULL DEFAULT 0)")
        self.workers = {}
        self.settings = {}
        self.verified = {}
        self.errors = {}
        self.closed = asyncio.Queue()
        self.lock = asyncio.Lock()

    def notify(self, method, params):
        thread = params.get("threadId")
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
        if not worker or not hmac.compare_digest(ws.request.headers.get("Authorization", ""),
                                                  "Bearer " + worker[1]):
            await ws.close(1008, "unknown worker")
            return
        policy = worker[0]
        try:
            async with cli.process(self.root, policy, {}, {},
                                   ["/opt/agentwrap-bin/codex-exec-server", "--listen", "stdio://"], None,
                                   interactive=False, stdin=PIPE, stdout=PIPE, limit=LIMIT) as proc:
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

    async def attach(self, name, *, create=False):
        expected, thread = self.db.execute(
            "SELECT policy_hash, thread FROM projects WHERE name=?", (name,)).fetchone()
        policy = session.read(self.root, name)
        if policy.get("family") != "codex" or digest(policy) != expected:
            raise ValueError(f"{name}: saved project policy changed")
        for grant in policy["grants"]:
            # Report a replaced grant before advertising an executor. Mount setup
            # independently checks and pins the same identity for the worker.
            with session.pinned_grant(grant):
                pass
        # The ID fits Codex's restricted alphabet even for dotted or 64-character session names.
        eid = expected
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
                    if thread in self.verified:
                        info = await self.rpc.call("environment/status", {"environmentId": eid})
                        status, error = info["status"], info.get("error")
                    rows.append({"name": name, "thread": thread, "status": status, "error": error})
                return rows
            if action == "pair":
                await self.rpc.call("remoteControl/enable", {})
                pair = await self.rpc.call("remoteControl/pairing/start", {"manualCode": True})
                if not pair.get("manualPairingCode"):
                    raise ValueError("Codex did not issue a manual pairing code")
                return pair["manualPairingCode"]
            if action != "open":
                raise ValueError("unknown hub request")
            name = session.validate_id(req["name"])
            policy = session.read(self.root, name)
            if policy.get("family") != "codex":
                raise ValueError("expected a Codex session")
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO projects (name, policy_hash) VALUES (?,?)",
                                (name, digest(policy)))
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
        projects = Projects(root, db)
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
        proc = await stack.enter_async_context(cli.process(root, coordinator_policy(network, ports),
                     {"CODEX_EXEC_SERVER_URL": "none"}, {},
                     ["codex", "app-server", "--listen", "stdio://"], None, interactive=False, peer_view=False,
                     extra_sockets=[bridge], home_files=files, stdin=PIPE, stdout=PIPE, limit=LIMIT))
        projects.rpc = CodexRPC(proc, projects.notify)
        reader = asyncio.create_task(projects.rpc.read())

        async def cancel(task):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        stack.push_async_callback(cancel, reader)
        await projects.rpc.initialize()
        for (name,) in db.execute("SELECT name FROM projects ORDER BY name").fetchall():
            await projects.restore(name)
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
        session.create(root, policy, reuse=True)
        req.update(name=args.id, prompt=args.prompt)
    try:
        with session.directory_fd(root / ".hub") as fd:
            r, w = await asyncio.open_unix_connection(f"/proc/self/fd/{fd}/control.sock", limit=LIMIT)
    except (FileNotFoundError, ConnectionRefusedError):
        raise ValueError("start agentwrap hub serve first") from None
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
    if args.hub_action == "pair":
        print(f"Enter this code on your phone: {reply['result']}")
    elif args.hub_action == "open":
        print(reply["result"])
    elif args.json:
        print(json.dumps(reply["result"], indent=2))
    else:
        for row in reply["result"]:
            fields = [row["name"], row["status"], row["thread"] or "-"]
            if row["error"]:
                fields.append(row["error"])
            print("\t".join(fields))
    return 0
