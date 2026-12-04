"""Opt-in integration with a real systemd user manager and native agent binaries."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from agentwrap import service


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(request)
        payload = {"id": "test", "object": "chat.completion.chunk", "model": "fixture",
                   "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Fixture reply."},
                                "finish_reason": None}]}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
        payload["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
        self.wfile.write(f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode())


@unittest.skipUnless(os.environ.get("AGENTWRAP_PROVIDER_TESTS") == "1", "requires native CLIs and user systemd")
class ManagedServices(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.state = self.base / "state"
        self.repo = Path(__file__).resolve().parents[1]
        self.env = dict(os.environ, AGENTWRAP_STATE_DIR=str(self.state), PYTHONPATH=str(self.repo))
        self.units = []
        self.addCleanup(self.clean_units)
        self.cli = [sys.executable, "-m", "agentwrap"]

    def clean_units(self):
        if not self.units:
            return
        subprocess.run(["systemctl", "--user", "disable", "--now", *self.units], capture_output=True)
        config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        for unit in self.units:
            (config / "systemd/user" / unit).unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)

    def invoke(self, *args, cwd=None):
        result = subprocess.run([*self.cli, *args], env=self.env, cwd=cwd or self.base, timeout=70,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def open(self, family, name, *options):
        cwd = self.base / name
        cwd.mkdir(exist_ok=True)
        unit = service.unit_name(self.state, family, name)
        self.units.append(unit)
        return self.invoke("hub", "open", name, "--family", family, "--rw", ".", *options, cwd=cwd)

    def check_terminal(self, project, expected):
        tmux = ["tmux", "-S", str(self.base / "outer.sock"), "-f", "/dev/null"]
        script = shlex.join([*self.cli, "resume", project]) + "; echo agentwrap-exited; sleep 40"
        subprocess.run([*tmux, "new-session", "-d", "-x", "110", "-y", "32", script],
                       env=self.env, check=True)
        try:
            until = time.monotonic() + 22
            while time.monotonic() < until:
                pane = subprocess.check_output([*tmux, "capture-pane", "-p"], text=True)
                if expected.lower() in pane.lower():
                    return
                if "agentwrap-exited" in pane:
                    break
                time.sleep(.2)
            self.fail(f"terminal did not display {expected!r}: {pane.strip()}")
        finally:
            subprocess.run([*tmux, "kill-server"], capture_output=True)

    @contextmanager
    def model(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
            server.requests = []
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join()

    def test_codex_autostarts_once_and_recovers(self):
        unit = service.unit_name(self.state, "codex")
        self.units.append(unit)
        def pid():
            result = subprocess.check_output(["systemctl", "--user", "show", "-p", "MainPID", "--value", unit])
            return int(result)
        children = [subprocess.Popen([*self.cli, "hub", "list", "--json"], cwd=self.base, env=self.env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for child in children:
            output, error = child.communicate(timeout=70)
            self.assertEqual((child.returncode, output.strip()), (0, b"[]"), error)
        original = pid()
        self.assertGreater(original, 1)
        os.kill(original, signal.SIGKILL)
        until = time.monotonic() + 15
        while time.monotonic() < until:
            if pid() not in (0, original):
                break
            time.sleep(.1)
        self.assertNotIn(pid(), (0, original))
        self.assertEqual(self.invoke("hub", "list", "--json"), "[]")
        self.invoke("hub", "stop")
        self.assertEqual(pid(), 0)

    def test_opencode_projects(self):
        with self.model() as server:
            port = str(server.server_port)
            key = self.base / "key"
            key.write_text("test-key-one\n")
            options = ["--host-port", port, "--env-file", "OPENROUTER_API_KEY", str(key)]
            amber = self.base / "amber"
            amber.mkdir()
            config = {"model": "test/fixture", "providers": {"test": {
                "package": "@opencode/ai/providers/openai-compatible", "env": ["OPENROUTER_API_KEY"],
                "settings": {"baseURL": f"http://127.0.0.1:{port}/v1"}, "models": {"fixture": {}}}}}
            (amber / "opencode.json").write_text(json.dumps(config))
            sid = self.open("opencode", "amber", *options)
            other = self.open("opencode", "blue", *options)
            self.assertNotEqual(sid, other)
            self.invoke("shell", "amber", "--", "test", "!", "-e", str(self.base / "blue"))
            self.assertEqual(self.invoke("shell", "amber", "--", "printenv", "OPENROUTER_API_KEY"), "test-key-one")
            rows = json.loads(self.invoke("hub", "list", "--family", "opencode", "--json"))
            self.assertEqual([r["status"] for r in rows], ["active", "active"])
            def prompt(message):
                return self.invoke("shell", "amber", "--", "opencode", "run", "--auto", "--model", "test/fixture",
                                   "--session", sid, message)
            self.assertIn("Fixture reply.", prompt("Reply to the first message."))
            blocked = subprocess.run([*self.cli, "grant", "amber", "--no-peer-read"], env=self.env,
                                     capture_output=True, text=True)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("is running", blocked.stderr)
            key.write_text("test-key-two")
            self.invoke("hub", "stop", "amber")
            self.invoke("grant", "amber", "--no-peer-read", "--env-file", "EXTRA", str(key))
            self.assertEqual(self.invoke("hub", "resume", "amber"), sid)
            self.invoke("shell", "amber", "--", "test", "!", "-e", "/agents")
            self.assertEqual(self.invoke("shell", "amber", "--", "printenv", "EXTRA"), "test-key-two")
            self.assertEqual(self.invoke("shell", "amber", "--", "printenv", "OPENROUTER_API_KEY"), "test-key-two")
            self.assertIn("Fixture reply.", prompt("Reply again."))
            self.assertIn("Reply to the first message.", json.dumps(server.requests[-1]["messages"]))
            info = json.loads(self.invoke("shell", "amber", "--", "opencode", "api", "GET", "/api/session/" + sid))
            self.assertEqual(info["data"]["location"]["directory"], str(amber))
            self.check_terminal("amber", "Fixture reply.")
            self.assertIn("/auth/connect/", self.invoke("hub", "pair", "amber"))

    def test_claude_screen(self):
        sid = self.open("claude", "sample", "--private", "--network", "public")
        self.assertEqual(len(sid), 36)
        self.check_terminal("sample", "Welcome to Claude Code")
        self.invoke("shell", "sample", "--", "sh", "-ec",
                    'test -f "$CLAUDE_CONFIG_DIR/CLAUDE.md"; test -d "$CLAUDE_CONFIG_DIR/projects"')
