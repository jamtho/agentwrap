"""Exercise the installed Codex CLI against a scripted, loopback-only provider."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest


class FixtureProvider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        index = self.server.requests_served
        if index >= len(self.server.script):
            self.send_error(409, "Test script exhausted")
            return
        item = self.server.script[index]
        self.server.requests_served += 1
        response = {"id": f"resp_{index}", "object": "response"}
        events = [
            ("response.created", {"response": {**response, "status": "in_progress"}}),
            ("response.output_item.done", {"output_index": 0, "item": item}),
            ("response.completed", {"response": {**response, "status": "completed", "output": [item]}}),
        ]
        body = "".join(
            f"event: {event}\ndata: {json.dumps(dict(type=event, **fields))}\n\n"
            for event, fields in events
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def answer(identifier, text):
    return {"type": "message", "id": identifier, "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


@unittest.skipUnless(os.environ.get("AGENTWRAP_CODEX_TESTS") == "1", "requires standalone Codex CLI")
class CodexSessionTests(unittest.TestCase):
    def test_edit_then_resume_same_thread(self):
        codex = shutil.which("codex")
        self.assertIsNotNone(codex, "put the standalone codex executable on PATH")
        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), FixtureProvider) as server:
            checkout = Path(temp, "checkout")
            checkout.mkdir()
            state = Path(temp, "sessions")
            server.script = [
                {"type": "function_call", "name": "exec_command", "id": "fc_write",
                 "call_id": "call_write", "arguments": json.dumps({"cmd": "printf 'first edit\n' > audit.txt"})},
                answer("msg_1", "First turn complete."),
                answer("msg_2", "Second turn complete."),
            ]
            server.requests_served = 0
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                grants = ["--rw", str(checkout), "--tool-dir", str(Path(codex).resolve().parent),
                          "--deny-net", "0.0.0.0/0", "--deny-net", "::/0",
                          "--service", "model.internal", "127.0.0.1", str(server.server_port)]
                options = ["--json", "--skip-git-repo-check", "--yolo", "-m", "gpt-5.2",
                           "-c", 'model_provider="fixture"', "-c", 'model_providers.fixture.name="Fixture"',
                           "-c", 'model_providers.fixture.wire_api="responses"',
                           "-c", f'model_providers.fixture.base_url="http://model.internal:{server.server_port}/v1"']

                def turn(launch, command, prompt):
                    result = subprocess.run(
                        [sys.executable, "-m", "agentwrap", *launch, "--", "codex", "exec",
                         *command, *options, prompt],
                        env={"PATH": os.defpath, "HOME": temp, "AGENTWRAP_STATE_DIR": str(state)},
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    events = [json.loads(line) for line in result.stdout.splitlines()]
                    self.assertTrue(any(e["type"] == "turn.completed" for e in events), events)
                    threads = [e["thread_id"] for e in events if e["type"] == "thread.started"]
                    self.assertEqual(len(threads), 1, events)
                    return threads[0]

                first = turn(["new", "audit", *grants], [], "Make the fixture edit.")
                self.assertEqual((checkout / "audit.txt").read_text(), "first edit\n")
                second = turn(["resume", "audit"], ["resume", "--last"], "Continue the fixture conversation.")
                self.assertEqual(first, second)
                self.assertEqual(server.requests_served, len(server.script))
            finally:
                server.shutdown()
                worker.join()
