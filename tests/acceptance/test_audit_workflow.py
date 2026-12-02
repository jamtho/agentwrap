"""Black-box checks for the agreed CLI and peer-home design."""

import json
import os
from pathlib import Path
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import unittest


class AuditWorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.home = root / "host-home"
        self.checkout = self.home / "src" / "project"
        self.checkout.mkdir(parents=True)
        self.state = root / "agent-state"
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "AGENTWRAP_STATE_DIR": str(self.state),
        }
        self.cli = [sys.executable, "-m", "agentwrap"]

    def launch(self, argv):
        return subprocess.run(argv, env=self.env, cwd=self.home, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=15)

    def checked(self, *args):
        result = self.launch([*self.cli, *args])
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_default_grants_and_filtered_host_preferences(self):
        tool = self.bin / "codex"
        tool.write_text("#!/bin/sh\npwd\n")
        tool.chmod(0o700)
        config = self.home / ".codex"
        config.mkdir()
        (config / "config.toml").write_text('model = "test-model"\nmodel_reasoning_effort = "high"\n'
                                             '[mcp_servers.sensitive]\ncommand = "host-only"\n')
        (config / "auth.json").write_text("private fixture")
        self.assertEqual(self.checked("run", "codex", "--name", "empty").strip(), "/workspace")
        self.checked("shell", "empty", "--", "sh", "-ec",
                     'test "$HOME" = "$1"; test ! -e "$2"; test ! -e "$HOME/.codex/auth.json"; '
                     'test -z "${ALL_PROXY+x}"; test -f "$CODEX_HOME/AGENTS.md"; '
                     'if grep -q mcp_servers "$CODEX_HOME/config.toml"; then exit 1; fi; '
                     'grep -q high "$CODEX_HOME/config.toml"',
                     "sh", self.home, self.checkout)
        (config / "config.toml").write_text('model = "later"')
        self.checked("resume", "empty")
        self.assertIn('test-model', (self.state / "empty/home/.codex/config.toml").read_text())

    def test_codex_package_and_remote_command_after_first_thread(self):
        release = self.home / "release"
        binary = release / "bin/codex"
        binary.parent.mkdir(parents=True)
        binary.write_text('#!/bin/sh\nreadlink -f "$0"\nprintf "%s\\n" "$@"\n')
        binary.chmod(0o700)
        (self.bin / "codex").symlink_to(binary)
        (release / "codex-package.json").write_text("{}")
        for folder in ("codex-resources", "codex-path"):
            (release / folder).mkdir()
        (release / "unrelated").touch()
        exe = self.checked("run", "codex", "--name", "phone").splitlines()[0]
        self.checked("shell", "phone", "--", "sh", "-ec",
                     'cd "$(dirname "$1")/.."; test -f codex-package.json; test -d codex-path; '
                     'test -d codex-resources; test ! -e unrelated; '
                     'mkdir -p "$CODEX_HOME/sessions/2026/12/02"; touch "$CODEX_HOME/sessions/2026/12/02/rollout-1.jsonl"',
                     "sh", exe)
        args = self.checked("resume", "phone", "--", "remote-control", "pair").splitlines()
        self.assertEqual(args[1:], ["--yolo", "remote-control", "pair"])

    def test_same_path_grants_and_named_resume(self):
        tool = self.bin / "claude"
        tool.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        tool.chmod(0o700)
        ref = self.home / "reference"
        ref.write_text("fixture")
        args = ["run", "claude", "--name", "review", "--rw", self.checkout, "--ro", ref]
        self.assertIn("--dangerously-skip-permissions", self.checked(*args))
        self.checked("shell", "review", "--", "sh", "-ec",
                     'test "$(cat "$1")" = fixture; if touch "$1"; then exit 1; fi; touch "$2/edit"; '
                     'mkdir -p "$HOME/.claude/projects/project"; touch "$HOME/.claude/projects/project/turn.jsonl"',
                     "sh", ref, self.checkout)
        self.assertTrue((self.checkout / "edit").is_file())
        self.assertIn("--continue", self.checked("resume", "review"))

    def test_private_and_previous_version_homes(self):
        self.checked("new", "hidden", "--private", "--", "touch", "/home/agent/note")
        self.checked("new", "old", "--", "touch", "/home/agent/old-note")
        path = self.state / "old/session.json"
        current = json.loads(path.read_text())
        legacy = {key: current[key] for key in ("id", "grants", "deny", "network", "services")}
        path.write_text(json.dumps({**legacy, "version": 1}))
        self.checked("resume", "old", "--", "test", "-f", "/home/agent/old-note")
        self.checked("new", "reader", "--", "sh", "-ec", "test ! -e /agents/old; test ! -e /agents/hidden")

    def test_service_grant_works_without_public_egress(self):
        with socket.socket() as host:
            host.bind(("127.0.0.1", 0))
            host.listen()
            host.settimeout(4)
            host_port = str(host.getsockname()[1])

            def reply():
                with host.accept()[0] as client:
                    client.recv(4096)
                    client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

            worker = threading.Thread(target=reply, daemon=True)
            worker.start()
            try:
                body = self.checked("new", "local", "--service", "fixture.internal", "127.0.0.1", host_port,
                                    "--", "curl", "--max-time", "3", "-fsS", f"http://fixture.internal:{host_port}")
            finally:
                worker.join(5)
            self.assertEqual(body, "ok")
        status = self.checked("resume", "local", "--", "curl", "--max-time", "3", "-sS", "-o", "/dev/null",
                              "-w", "%{http_code}", "http://example.org/")
        self.assertEqual(status, "403")

    def test_opencode_local_and_standalone_modes(self):
        tool = self.bin / "opencode"
        for help_text, field, expected in (("local CLI", "permission", False),
                                            ("local CLI --standalone", "permissions", True)):
            with self.subTest(help_text=help_text):
                tool.write_text("#!/usr/bin/python3\nimport os, sys, json\n"
                                f"if sys.argv[1:] == ['--help']: print({help_text!r})\n"
                                "else: print(json.dumps([sys.argv[1:], json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])]))\n")
                tool.chmod(0o700)
                args, config = json.loads(self.checked("run", "opencode", "--name", "open", "--", "debug", "paths"))
                self.assertEqual("--standalone" in args, expected)
                self.assertIn(field, config)

    def test_host_port_only_and_remapping(self):
        with socket.socket() as host, socket.socket() as other:
            host.bind(("127.0.0.1", 0))
            host.listen(3)
            host.settimeout(3)
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = host.getsockname()[1]
            alt = other.getsockname()[1]
            probe = ("import os,socket,sys; assert 'http_proxy' not in os.environ; "
                     "s=socket.create_connection(('127.0.0.1',int(sys.argv[1])),2); "
                     "s.sendall(b'fixture'); s.shutdown(socket.SHUT_WR); s.recv(1); s.close()")
            received = []
            def receive():
                with host.accept()[0] as client:
                    received.append(client.recv(64))
                    client.sendall(b'!')
            for name, flag, local in (("normal", str(port), port), ("remap", f"{alt}:{port}", alt)):
                worker = threading.Thread(target=receive, daemon=True)
                worker.start()
                try:
                    self.checked("new", name, "--host-port", flag, "--", "python3", "-c", probe, str(local))
                finally:
                    worker.join(4)
            self.assertEqual(received, [b"fixture", b"fixture"])
            self.checked("resume", "normal", "--", "python3", "-c",
                         "import socket,sys; s=socket.socket(); assert s.connect_ex(('127.0.0.1',int(sys.argv[1])))",
                         str(alt))
            other.setblocking(False)
            with self.assertRaises(BlockingIOError):
                other.accept()

    def test_run_audit_twice_then_remove_grant(self):
        # A harmless local executable records exactly what the adapter launched.
        codex = self.bin / "codex"
        codex.write_text("""#!/usr/bin/python3
import json
import os
import sys
from pathlib import Path
if "--version" in sys.argv:
    print("codex-cli 0.172.0")
    sys.exit(0)
with (Path.home() / "launches.jsonl").open("a") as log:
    print(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:]}), file=log)
""")
        codex.chmod(0o700)
        script = self.bin / "run-audit"
        lines = ["#!/bin/sh", "set -eu", "cd " + shlex.quote(str(self.checkout))]
        command = shlex.join([*self.cli, "run", "codex", "--name", "audit"])
        script.write_text("\n".join([*lines, "exec " + command + " --rw .", ""]))
        script.chmod(0o700)
        for _ in range(2):
            result = self.launch([script])
            self.assertEqual(result.returncode, 0, result.stderr)
        log = self.state / "audit/home/launches.jsonl"
        before = log.read_text()
        launches = [json.loads(line) for line in before.splitlines()]
        self.assertEqual(len(launches), 2)
        for launch in launches:
            self.assertEqual(launch["cwd"], str(self.checkout))
            self.assertTrue({"--yolo", "--dangerously-bypass-approvals-and-sandbox"}
                            .intersection(launch["argv"]), launch)

        script.write_text("\n".join([*lines, "exec " + command, ""]))
        result = self.launch([script])
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(term in result.stderr for term in (str(self.checkout), "--rw", "workspace")),
                        result.stderr)
        self.assertEqual(log.read_text(), before, "agent started despite the removed grant")

    def test_read_peer_note_but_exclude_sockets_created_before_and_after_launch(self):
        result = self.launch([*self.cli, "new", "writer", "--network", "offline", "--",
                              "sh", "-ec", 'echo fixture > "$HOME/note"'])
        self.assertEqual(result.returncode, 0, result.stderr)
        home = self.state / "writer/home"
        with socket.socket(socket.AF_UNIX) as early, socket.socket(socket.AF_UNIX) as late:
            os.mkfifo(home / "pipe")
            (home / "shortcut").symlink_to(home / "note")
            early.bind(str(home / "early.sock"))
            early.listen()
            reader = subprocess.Popen(
                [*self.cli, "new", "reader", "--network", "offline", "--", "python3", "-u", "-c", READ_PEER],
                env=self.env, cwd=self.home, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertTrue(select.select([reader.stdout], [], [], 10)[0], "reader startup timed out")
                self.assertEqual(reader.stdout.readline(), "ready\n")
                late.bind(str(home / "late.sock"))
                late.listen()
                _, errors = reader.communicate("check\n", timeout=10)
                self.assertEqual(reader.returncode, 0, errors)
            finally:
                if reader.poll() is None:
                    reader.kill()
                reader.communicate()
        self.assertEqual((home / "note").read_text(), "fixture\n")


READ_PEER = """
import errno
from pathlib import Path
peer = Path("/agents/writer/home")
print("ready", flush=True)
assert input() == "check"
note = peer / "note"
assert note.read_text() == "fixture\\n", "expected a readable peer note"
try:
    note.write_text("changed")
except OSError as exc:
    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM), exc
else:
    raise AssertionError("peer note was writable")
for name in ("early.sock", "late.sock"):
    assert not (peer / name).is_socket(), f"peer socket exposed: {name}"
assert not (peer / "pipe").exists()
assert not (peer / "shortcut").is_symlink()
"""
