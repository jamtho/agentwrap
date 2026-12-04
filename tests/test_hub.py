"""Exercise the phone-facing app-server with native turns and disposable worker grants."""

import asyncio
import base64
from datetime import datetime, timezone
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from agentwrap import hub
from test_codex_session import FixtureProvider, answer


@unittest.skipUnless(os.environ.get("AGENTWRAP_CODEX_TESTS") == "1", "requires standalone Codex CLI")
class HubTests(unittest.IsolatedAsyncioTestCase):
    async def test_pairing_uses_private_login_and_stable_installation(self):
        class PairingBackend(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                shared = {"environment_id": "test-environment", "server_id": "test-server",
                          "expires_at": "2099-01-01T00:00:00Z"}
                if self.path.endswith("/server/enroll"):
                    response = dict(shared, remote_control_token="fixture-token")
                elif self.path.endswith("/server/pair") and body == {"manual_code": True}:
                    response = dict(shared, pairing_code="fixture-internal", manual_pairing_code="TEST-CODE")
                else:
                    self.send_error(404)
                    return
                raw = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), PairingBackend) as server:
            root = Path(temp, "state")
            base = hub.setup(root)
            url = f"http://127.0.0.1:{server.server_port}/backend-api/"
            (base / "home/.codex/config.toml").write_text(f'chatgpt_base_url = "{url}"\n')
            def encode(value):
                return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
            claims = {"https://api.openai.com/auth": {"chatgpt_account_id": "fixture"}}
            token = f"{encode({'alg': 'none'})}.{encode(claims)}.ZmFrZQ"
            auth = Path(temp, "fixture.json")
            auth.write_text(json.dumps({"auth_mode": "chatgpt", "last_refresh": datetime.now(timezone.utc).isoformat(),
                            "tokens": {"id_token": token, "access_token": "fixture", "refresh_token": "fixture",
                                       "account_id": "fixture"}}))
            backend = threading.Thread(target=server.serve_forever)
            backend.start()
            try:
                ids = []
                for attempt in range(2):
                    if attempt:
                        # Simulate the original stdio hub's persisted enrollment.
                        with sqlite3.connect(base / "home/.codex/state_5.sqlite") as db:
                            db.execute("UPDATE remote_control_enrollments SET app_server_client_name='agentwrap'")
                    ports = {str(server.server_port): server.server_port}
                    async with hub.running(root, auth, network="offline", ports=ports) as (p, _):
                        state = await p.rpc.call("remoteControl/status/read", {})
                        self.assertEqual(state["serverName"], "agentwrap")
                        ids.append(state["installationId"])
                        self.assertEqual(await p.request({"action": "pair"}), "TEST-CODE")
                self.assertEqual(ids[0], ids[1])
                self.assertEqual((base / "home/.codex/auth.json").read_bytes(), b"")
            finally:
                await asyncio.to_thread(server.shutdown)
                backend.join()

    async def test_project_routing_and_cold_resume(self):
        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), FixtureProvider) as provider:
            root = Path(temp, "state")
            dirs = {n: Path(temp, n) for n in ("amber", "blue")}
            for path in dirs.values():
                path.mkdir()
                (path / "project.txt").write_text(path.name)
            base = hub.setup(root)
            (base / "home/.codex/config.toml").write_text(
                'model = "gpt-5.5"\nmodel_provider = "fixture"\n[model_providers.fixture]\n'
                'name = "Fixture"\nwire_api = "responses"\n'
                f'base_url = "http://localhost:{provider.server_port}/v1"\n')
            provider.script = []
            provider.requests_served = 0
            server = threading.Thread(target=provider.serve_forever)
            server.start()
            self.addAsyncCleanup(asyncio.to_thread, server.join)
            self.addAsyncCleanup(asyncio.to_thread, provider.shutdown)
            ports = {str(provider.server_port): provider.server_port}

            async def client(*args, cwd=None):
                child = await asyncio.create_subprocess_exec(sys.executable, "-m", "agentwrap", "hub", *args,
                    cwd=cwd or temp, env=dict(os.environ, AGENTWRAP_STATE_DIR=str(root),
                    PYTHONPATH=str(Path(__file__).resolve().parents[1])), stdout=-1, stderr=-1)
                out, err = await child.communicate()
                self.assertEqual(child.returncode, 0, err.decode())
                return out.decode().strip() if args[0] != "list" else json.loads(out)

            async def turn(p, tid, items):
                end = asyncio.get_running_loop().create_future()
                notify = p.rpc.notify
                def observe(method, params):
                    notify(method, params)
                    if method == "turn/completed" and params["threadId"] == tid and not end.done():
                        end.set_result(params["turn"])
                p.rpc.notify = observe
                provider.script.extend([*items, answer("msg_answer", "Done.")])
                try:
                    await p.rpc.call("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "Test."}]})
                    completed = await asyncio.wait_for(end, 30)
                    self.assertEqual(completed["status"], "completed", completed.get("error"))
                    self.assertEqual(provider.requests_served, len(provider.script))
                finally:
                    p.rpc.notify = notify

            def shell(cmd):
                return {"type": "function_call", "name": "exec_command", "id": "fc_shell",
                        "call_id": "call_shell", "arguments": json.dumps({"cmd": cmd})}

            def patch(path):
                return {"type": "custom_tool_call", "name": "apply_patch", "id": "fc_patch",
                        "call_id": "call_patch", "input": f"*** Begin Patch\n*** Add File: {path}\n+ok\n*** End Patch"}

            async def check(p, name, tid, suffix):
                other = dirs["blue" if name == "amber" else "amber"]
                cmd = (f'test ! -e "{other}/project.txt" && test ! -e /home/agent/.codex/auth.json '
                       f'&& cat project.txt > {suffix}.txt')
                await turn(p, tid, [shell(cmd), patch(f"patch-{suffix}.txt")])
                self.assertEqual((dirs[name] / f"{suffix}.txt").read_text(), name)
                self.assertEqual((dirs[name] / f"patch-{suffix}.txt").read_text().strip(), "ok")
                self.assertFalse((base / "work" / f"patch-{suffix}.txt").exists())
                self.assertFalse((other / f"{suffix}.txt").exists())

            async with hub.running(root, network="offline", ports=ports) as (p, _):
                ids = {}
                greetings = set()
                greeted = asyncio.Event()
                notify = p.rpc.notify
                def intro(method, params):
                    notify(method, params)
                    if method == "turn/completed":
                        greetings.add(params["threadId"])
                        if len(greetings) == 2:
                            greeted.set()
                p.rpc.notify = intro
                provider.script.extend(answer(f"msg_{n}", "Ready.") for n in dirs)
                for name, path in dirs.items():
                    ids[name] = await client("open", name, "--rw", ".", cwd=path)
                again = await client("open", "amber", "--rw", ".", "--prompt", "Do not repeat", cwd=dirs["amber"])
                self.assertEqual(again, ids["amber"])
                self.assertNotEqual(ids["amber"], ids["blue"])
                await asyncio.wait_for(greeted.wait(), 20)
                p.rpc.notify = notify
                self.assertEqual(greetings, set(ids.values()))
                listed = await p.rpc.call("thread/list", {})
                self.assertEqual({row["name"]: row["id"] for row in listed["data"]}, ids)
                self.assertEqual(provider.requests_served, 2)
                cmd = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "agentwrap", "shell", "amber", "--", "/bin/sh", "-c",
                    'pwd; test ! -e "$1/project.txt" && echo joined > /tmp/worker-check; exit 23', "sh", str(dirs["blue"]),
                    env=dict(os.environ, AGENTWRAP_STATE_DIR=str(root)), stdin=-3, stdout=-1, stderr=-1)
                out, err = await cmd.communicate()
                self.assertEqual((cmd.returncode, out.decode().strip(), err), (23, str(dirs["amber"]), b""))
                await turn(p, ids["amber"], [shell("cat /tmp/worker-check > attached-shell.txt")])
                self.assertEqual((dirs["amber"] / "attached-shell.txt").read_text().strip(), "joined")
                for name in dirs:
                    await check(p, name, ids[name], "first-" + name)

                await client("stop", "amber")
                self.assertEqual((await client("list", "--json"))[0]["status"], "stopped")
                credential = Path(temp, "project-token")
                credential.write_text("updated")
                edit = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "agentwrap", "grant", "amber", "--secret-file", "project", str(credential),
                    env=dict(os.environ, AGENTWRAP_STATE_DIR=str(root)))
                self.assertEqual(await edit.wait(), 0)
                await check(p, "blue", ids["blue"], "other-stopped")
                self.assertEqual(await client("resume", "amber"), ids["amber"])
                await turn(p, ids["amber"], [shell("cat /run/secrets/project > credential-check")])
                self.assertEqual((dirs["amber"] / "credential-check").read_text(), "updated")

                # Drop the supervisor's native subscription on purpose and let
                # Codex perform its real idle unload before using the thread again.
                closed = asyncio.Event()
                restored = asyncio.Event()
                notify = p.rpc.notify
                def lifecycle(method, params):
                    notify(method, params)
                    if params.get("threadId") == ids["amber"]:
                        if method == "thread/closed":
                            closed.set()
                        if closed.is_set() and method == "thread/settings/updated":
                            restored.set()
                p.rpc.notify = lifecycle
                await p.rpc.call("thread/unsubscribe", {"threadId": ids["amber"]})
                await asyncio.wait_for(restored.wait(), 95)
                async with p.lock:
                    self.assertIn(ids["amber"], p.verified)
                p.rpc.notify = notify
                await check(p, "amber", ids["amber"], "idle")

            async with hub.running(root, network="offline", ports=ports) as (p, _):
                rows = await client("list", "--json")
                self.assertEqual({row["name"]: row["thread"] for row in rows if row["status"] == "ready"}, ids)
                for name in dirs:
                    await check(p, name, ids[name], "restart-" + name)

            # A replaced grant must leave Amber without tools even when the phone
            # resumes its original thread, while Blue remains usable.
            dirs["amber"].rename(Path(temp, "old-amber"))
            dirs["amber"].mkdir()
            async with hub.running(root, network="offline", ports=ports) as (p, _):
                rows = await client("list", "--json")
                self.assertEqual([r["status"] for r in rows], ["unavailable", "ready"], rows)
                await p.rpc.call("thread/resume", {"threadId": ids["amber"], "excludeTurns": True})
                await turn(p, ids["amber"], [shell("touch misplaced"), patch("misplaced-patch")])
                for path in [base / "work", root / "amber/work", root / "blue/work", *dirs.values(), Path(temp, "old-amber")]:
                    self.assertFalse((path / "misplaced").exists(), path)
                    self.assertFalse((path / "misplaced-patch").exists(), path)
                await check(p, "blue", ids["blue"], "healthy")
