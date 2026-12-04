import asyncio
from contextlib import ExitStack
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agentwrap import cli, github, session


class GrantTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = self.temp / "agents"
        stack.enter_context(patch.object(github, "store", return_value=self.temp / "keys"))
        self.parser = cli.parser()

    def create(self, *flags):
        args = self.parser.parse_args(["run", "codex", "--name", "project", *map(str, flags)])
        return session.create(self.root, cli.new_policy(self.root, args), reuse=True)

    def grant(self, *flags):
        args = self.parser.parse_args(["grant", "project", *map(str, flags)])
        cli.update_grants(self.root, args)

    def test_edit_preserves_identity_and_legacy_credentials(self):
        import json
        checkout = self.temp / "checkout"
        checkout.mkdir()
        token = self.temp / "credential"
        token.write_text("test-only")
        base = self.create("--ro", checkout)
        directory = self.root / "project"
        (directory / "provider.json").write_text(json.dumps({
            "policy": session.fingerprint(base), "session": "existing", "env_files": {"TOKEN": str(token)}}))
        with session.directory_lock(directory), self.assertRaisesRegex(ValueError, "running"):
            self.grant("--rw", checkout)
        self.grant("--rw", checkout, "--secret-file", "deploy", token, "--no-peer-read", "--host-port", "8080")
        state = (directory / "access.json").read_text()
        self.grant("--rw", checkout, "--host-port", "8080")
        self.assertEqual((directory / "access.json").read_text(), state)
        self.assertNotIn("test-only", state)
        self.assertEqual(session.read(self.root, "project"), base)
        self.assertEqual(self.create("--rw", checkout, "--secret-file", "deploy", token, "--env-file", "TOKEN", token,
                                     "--host-port", "8080", "--no-peer-read"), base)
        with self.assertRaisesRegex(ValueError, "different"):
            self.create("--rw", checkout)

    def test_registration_retries_with_same_key(self):
        repo = "example/project"
        requests = []
        def register(name, token, *, page=1, payload=None):
            self.assertEqual(name, repo)
            if payload:
                requests.append(payload)
                raise OSError("lost response")
            return [{"id": 123, "key": requests[0]["key"], "read_only": False}] if requests else []
        with patch.dict(os.environ, GH_TOKEN="test"), patch.object(github, "api", side_effect=register):
            with self.assertRaisesRegex(OSError, "lost response"):
                self.create("--github", repo)
            self.assertFalse((self.root / "project").exists())
            base = self.create("--github", repo)
        self.assertEqual(base["github"], [repo])
        self.assertIs(requests[0]["read_only"], False)
        with patch.dict(os.environ, clear=True):
            github.ensure(repo)
        with self.assertRaisesRegex(ValueError, "protected"):
            session.grant(github.store(), "/mnt/keys", True, self.root)

    @unittest.skipUnless(importlib.util.find_spec("asyncssh"), "install asyncssh to run the Git-over-SSH fixture")
    def test_worker_push_over_ssh(self):
        import asyncssh
        repo = "example/project"
        key = asyncssh.generate_private_key("ssh-ed25519")
        server_key = asyncssh.generate_private_key("ssh-ed25519")
        base = github.directory(repo)
        base.mkdir(mode=0o700, parents=True)
        key.write_private_key(base / "id_ed25519")
        (base / "registered").write_text("1")
        policy = self.create("--github", repo)
        target = self.temp / "upstream.git"
        subprocess.run(["git", "init", "--quiet", "--bare", target], check=True)

        class Server(asyncssh.SSHServer):
            def begin_auth(self, username):
                return True

            def public_key_auth_supported(self):
                return True

            def validate_public_key(self, username, offered):
                return username == "git" and offered == key.convert_to_public()

        async def receive(request):
            if request.command != "git-receive-pack '/example/project.git'":
                request.exit(1)
                return
            child = await asyncio.create_subprocess_exec("git-receive-pack", target,
                      stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            await request.redirect(stdin=child.stdin, stdout=child.stdout, stderr=child.stderr)
            request.exit(await child.wait())
            await request.wait_closed()

        async def push():
            async with await asyncssh.create_server(Server, "127.0.0.1", 0, server_host_keys=[server_key],
                                                    encoding=None, process_factory=receive) as server:
                async def connect(host, port, denied):
                    self.assertEqual((host, port), ("ssh.github.com", 443))
                    return await asyncio.open_connection("127.0.0.1", server.get_port())
                known = "github.com " + server_key.export_public_key().decode().strip()
                with patch("agentwrap.proxy.connect_public", connect), patch.object(github, "HOST_KEY", known):
                    script = ('test -z "${GH_TOKEN-}${SSH_AUTH_SOCK-}"; git init -q -b main; '
                              'git -c user.name=Fixture -c user.email=fixture@example.org commit -qm hello --allow-empty; '
                              'git remote add origin https://github.com/example/project.git; git push origin main')
                    async with cli.process(self.root, policy, {}, {}, ["sh", "-ec", script], None,
                                           interactive=False, stderr=asyncio.subprocess.PIPE) as child:
                        _, error = await asyncio.wait_for(child.communicate(), 25)
                        self.assertEqual(child.returncode, 0, error.decode())
        asyncio.run(push())
        self.assertEqual(subprocess.check_output(["git", "-C", target, "log", "-1", "--format=%s", "main"],
                                                  text=True).strip(), "hello")
