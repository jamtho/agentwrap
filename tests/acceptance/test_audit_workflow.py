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
"""
