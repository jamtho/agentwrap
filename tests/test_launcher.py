import asyncio
import concurrent.futures
import ipaddress
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from agentwrap.network import Denied, connect_public, physical_default, public_address


class PolicyTests(unittest.TestCase):
    def test_dns_answer_with_private_address(self):
        async def check():
            answers = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 443))
                       for ip in ("1.1.1.1", "127.0.0.1")]
            loop = asyncio.get_running_loop()
            with patch.object(loop, "getaddrinfo", AsyncMock(return_value=answers)) as dns:
                with patch("agentwrap.network.uplink", new_callable=AsyncMock) as route:
                    with self.assertRaises(Denied):
                        await connect_public("fixture.example", 443, [])
                route.assert_not_awaited()
                dns.assert_awaited_once_with("fixture.example.", 443, type=socket.SOCK_STREAM)
        asyncio.run(check())

    def test_address_classes(self):
        for addr in ("127.0.0.1", "::1", "10.1.1.1", "100.100.100.100", "169.254.169.254",
                     "224.1.2.3", "172.20.1.1", "192.168.9.9", "192.88.99.5", "fe80::1",
                     "fd7a:115c:a1e0::1", "::ffff:127.0.0.1", "64:ff9b::a00:1",
                     "2002:7f00:1::1", "2001::1", "ff02::1", "8.8.8.8"):
            with self.subTest(addr=addr):
                self.assertFalse(public_address(ipaddress.ip_address(addr),
                                                [ipaddress.ip_network("8.8.8.0/24")]))
        for addr in ("1.1.1.1", "2606:4700:4700::1111"):
            self.assertTrue(public_address(ipaddress.ip_address(addr), []))

    @patch("agentwrap.network.Path.exists", return_value=True)
    def test_routes(self, _):
        addr = ipaddress.ip_address("8.8.8.8")
        default = {"dst": "default", "dev": "eth0", "gateway": "1.1.1.1"}
        self.assertEqual(physical_default(addr, default, [default]), "eth0")
        for entry in ({"dst": "8.8.8.0/24", "dev": "tailscale0", "table": "52"},
                      {"dst": "8.8.8.8", "type": "local"}, {"dst": "8.8.0.0/16", "scope": "link"},
                      {"dst": "default", "gateway": "8.8.8.8"}):
            with self.assertRaises(Denied):
                physical_default(addr, default, [default, entry])
        with self.assertRaises(Denied):
            physical_default(addr, {**default, "table": "52"}, [])


class LauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.root = self.temp / "state"
        self.env = {**os.environ, "AGENTWRAP_STATE_DIR": str(self.root),
                    "AW_PRIVATE_TEST": "agentwrap-fixture-value"}
        self.workspace = self.temp / "checkout"
        self.workspace.mkdir()

    def cli(self, *args, check=True, data=None):
        proc = subprocess.run([sys.executable, "-m", "agentwrap", *map(str, args)],
                              input=data, capture_output=True, text=True, env=self.env, timeout=30)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_resume_grants_stdio_and_exit(self):
        secret = self.temp / "secret-fixture"
        secret.write_text("test-only")
        self.cli("new", "one", "--network", "offline", "--rw", self.workspace,
                 "--env", "AW_PRIVATE_TEST", "--secret", "token", secret, "--", "sh", "-ec",
                 'test "$AW_PRIVATE_TEST" = agentwrap-fixture-value; touch "$HOME/persist"; '
                 'test "$(cat /run/secrets/token)" = test-only; '
                 'touch repo-file /artifacts/product; test ! -e /run/docker.sock; '
                 'test ! -e "$1"; test ! -e "$2"', "sh", Path.home(), self.root)
        self.assertTrue((self.workspace / "repo-file").exists())
        self.assertTrue((self.root / "one/artifacts/product").exists())
        manifest = self.cli("show", "one").stdout
        self.assertNotIn("agentwrap-fixture-value", manifest)
        self.assertNotIn(str(secret), manifest)
        self.assertEqual(json.loads(manifest)["network"], "offline")
        proc = self.cli("resume", "one", "--", "sh", "-ec",
                        'test -f "$HOME/persist"; test ! -e /run/secrets/token; '
                        'test -z "${AW_PRIVATE_TEST+x}"; cat; exit 17',
                        check=False, data="protocol line\n")
        self.assertEqual((proc.stdout, proc.returncode), ("protocol line\n", 17))
        self.cli("new", "two", "--network", "offline", "--ro", self.workspace, "--",
                 "sh", "-ec", 'test -f repo-file; ! touch another-file; test ! -e "$HOME/persist"')
        self.assertEqual(self.cli("list").stdout, "one\ntwo\n")

    def test_racing_creation_and_source_replacement(self):
        def create(_):
            return self.cli("new", "race", "--rw", self.workspace, "--", "true", check=False)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            codes = sorted(p.returncode for p in pool.map(create, range(2)))
        self.assertEqual(codes, [0, 1])
        self.workspace.rename(self.temp / "original")
        self.workspace.symlink_to(self.temp / "original")
        self.assertNotEqual(self.cli("resume", "race", "--", "true", check=False).returncode, 0)
        self.workspace.unlink()
        self.workspace.mkdir()
        self.assertNotEqual(self.cli("resume", "race", "--", "true", check=False).returncode, 0)

    def test_protected_grants(self):
        for source in (self.temp, "/run", "/tmp", Path.home()):
            proc = self.cli("new", "test", "--rw", source, "--", "true", check=False)
            self.assertNotEqual(proc.returncode, 0)
        p = self.cli("new", "test", "--mount-ro", self.workspace, "../bad", "--", "true", check=False)
        self.assertNotEqual(p.returncode, 0)

    def test_background_children_exit_with_session(self):
        self.cli("new", "jobs", "--network", "offline", "--", "sh", "-ec",
                 "(sleep 0.4; touch /workspace/leaked) </dev/null >/dev/null 2>&1 &")
        time.sleep(0.6)
        self.assertFalse((self.root / "jobs/work/leaked").exists())

    def test_private_namespace_and_explicit_service(self):
        with socket.socket() as service:
            service.bind(("127.0.0.1", 0))
            service.listen()
            service.settimeout(8)
            port = service.getsockname()[1]
            def respond():
                with service.accept()[0] as client:
                    client.recv(4096)
                    client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            # Denied attempts must never reach the host listener.
            self.cli("new", "restricted", "--network", "public", "--service", "fixture.internal", "127.0.0.1", port,
                     "--deny-net", "8.8.8.0/24", "--", "python3", "-c", DENIALS, port)
            service.setblocking(False)
            with self.assertRaises(BlockingIOError):
                service.accept()
            service.settimeout(8)
            worker = threading.Thread(target=respond, daemon=True)
            worker.start()
            proc = self.cli("resume", "restricted", "--", "curl", "--max-time", "5", "-fsS",
                            f"http://fixture.internal:{port}/")
            worker.join(6)
            self.assertEqual(proc.stdout, "ok")
            self.assertFalse(worker.is_alive())

    @unittest.skipUnless(shutil.which("tmux"), "requires tmux")
    def test_terminal_resize_and_interrupt(self):
        tmux = ["tmux", "-S", str(self.temp / "tmux.sock")]

        def control(*args):
            return subprocess.check_output([*tmux, *args], env=self.env, text=True, timeout=5)

        def wait_for(text):
            for _ in range(60):
                screen = control("capture-pane", "-p", "-t", "test")
                if text in screen:
                    return
                time.sleep(0.05)
            self.fail(f"missing {text!r} in pane: {screen}")

        command = [sys.executable, "-m", "agentwrap", "new", "term", "--network",
                   "offline", "--", "bash", "--noprofile", "--norc", "-i"]
        control("new-session", "-d", "-x", "90", "-y", "25", "-s", "test", shlex.join(command))
        self.addCleanup(subprocess.run, [*tmux, "kill-server"], capture_output=True)
        wait_for("bash-")
        control("send-keys", "-t", "test", "stty size", "Enter")
        wait_for("25 90")
        control("resize-window", "-t", "test", "-x", "78", "-y", "30")
        control("send-keys", "-t", "test", "stty size", "Enter")
        wait_for("30 78")
        control("send-keys", "-t", "test", "echo working-sleep; sleep 20", "Enter")
        wait_for("\nworking-sleep")
        control("send-keys", "-t", "test", "C-c")
        control("send-keys", "-t", "test", "echo survived-interrupt", "Enter")
        wait_for("\nsurvived-interrupt")

    @unittest.skipUnless(os.environ.get("AGENTWRAP_LIVE_TESTS") == "1", "uses public GitHub and PyPI")
    def test_public_git_and_pip(self):
        self.cli("new", "live", "--network", "public", "--", "git", "clone", "-q", "--depth", "1",
                 "https://github.com/pypa/sampleproject.git", "repo")
        self.cli("resume", "live", "--", "python3", "-m", "pip", "--disable-pip-version-check",
                 "install", "--no-deps", "--target", "deps", "idna==3.10")
        self.cli("resume", "live", "--", "sh", "-ec",
                 "test -d repo/.git; PYTHONPATH=deps python3 -c 'import idna; assert idna.__version__ == \"3.10\"'")

DENIALS = """
import os, socket, sys
from urllib.parse import urlsplit
port = int(sys.argv[1])
assert [name for _, name in socket.if_nameindex()] == ["lo"]
with socket.socket() as direct:
    assert direct.connect_ex(("127.0.0.1", port)) != 0
proxy = urlsplit(os.environ["https_proxy"])
for host, dstport in [("127.0.0.1", port), ("[::1]", port), ("[::ffff:127.0.0.1]", port),
                      ("100.100.100.100", port), ("[fd7a:115c:a1e0::1]", port),
                      ("169.254.169.254", port), ("8.8.8.8", port), ("fixture.internal", port+1)]:
    with socket.create_connection((proxy.hostname, proxy.port), timeout=5) as conn:
        conn.sendall(f"CONNECT {host}:{dstport} HTTP/1.1\\r\\n\\r\\n".encode())
        assert b"403" in conn.recv(512), host
"""


if __name__ == "__main__":
    unittest.main()
