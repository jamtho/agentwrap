"""Trusted startup inside bwrap. Everything the agent can reach is already granted."""

import asyncio
import errno
import json
import os
import socket
from pathlib import Path
import subprocess
import sys

# Isolated Python (-I -S) omits this trusted, read-only directory from sys.path.
sys.path.insert(0, "/run/agentwrap")
from relay import relay
from family import agent_command


async def bridge(listener, upstream):
    async def client(reader, writer):
        remote = None
        try:
            remote = await asyncio.open_unix_connection(upstream)
            await relay((reader, writer), remote)
        except (OSError, EOFError, ExceptionGroup):
            pass
        finally:
            writer.close()
            if remote:
                remote[1].close()

    server = await asyncio.start_server(client, sock=listener)
    async with server:
        await server.serve_forever()


def bind_loopback(address, port):
    family = socket.AF_INET6 if address == "::1" else socket.AF_INET
    listener = socket.socket(family)
    try:
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind((address, port))
        listener.listen()
        return listener
    except BaseException:
        listener.close()
        raise


def start_listeners():
    directory = Path("/run/agentwrap")
    listeners = []
    for path in directory.glob("port-*.sock"):
        port = int(path.stem.removeprefix("port-"))
        try:
            listeners.append((bind_loopback("127.0.0.1", port), path))
            try:
                listeners.append((bind_loopback("::1", port), path))
            except OSError as exc:
                if exc.errno not in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                    raise
        except OSError as exc:
            raise OSError(f"cannot bind sandbox localhost:{port}: {exc.strerror}. "
                          "use --host-port HIGH_PORT:HOST_PORT if this port is restricted") from exc
    proxy = directory / "public.sock"
    if proxy.exists():
        listener = bind_loopback("127.0.0.1", 0)
        listeners.append((listener, proxy))
        port = listener.getsockname()[1]
        for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            os.environ[key] = f"http://127.0.0.1:{port}"
        os.environ["ALL_PROXY"] = os.environ["all_proxy"] = f"socks5h://127.0.0.1:{port}"
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = "localhost,127.0.0.1,::1"
    if not listeners:
        return

    async def serve():
        await asyncio.gather(*(bridge(listener, path) for listener, path in listeners))

    if os.fork() == 0:
        with open("/dev/null", "rb+") as null:
            for fd in (0, 1, 2):
                os.dup2(null.fileno(), fd)
        asyncio.run(serve())
        os._exit(0)
    for listener, _ in listeners:
        listener.close()


def main():
    try:
        start_listeners()
    except OSError as error:
        print(f"agentwrap: {error}", file=sys.stderr)
        return 1
    with open("/run/agentwrap/env.json") as source:
        os.environ.update(json.load(source))
    with open("/run/agentwrap/launch.json") as source:
        family = json.load(source)
    if Path("/run/agentwrap/live").is_dir():
        from live_shell import serve
        serve()
    argv = sys.argv[1:]
    try:
        if family:
            argv = agent_command(family, argv, Path.home())
        os.execvpe(argv[0], argv, os.environ)
    except FileNotFoundError:
        name = argv[0] if argv else family
        print(f"agentwrap: command not found: {name}", file=sys.stderr)
        return 127
    except subprocess.SubprocessError as error:
        print(f"agentwrap: could not inspect {family} CLI: {error}", file=sys.stderr)
        return 1
    except PermissionError:
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
