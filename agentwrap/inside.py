"""Trusted startup inside bwrap. Everything the agent can reach is already granted."""

import asyncio
import json
import os
import socket
import sys

# Isolated Python (-I -S) omits this trusted, read-only directory from sys.path.
sys.path.insert(0, "/run/agentwrap")
from relay import relay


async def bridge(listener):
    async def client(reader, writer):
        remote = None
        try:
            remote = await asyncio.open_unix_connection("/run/agentwrap/public.sock")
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


def start_proxy():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    if os.fork() == 0:
        # Keep the helper out of terminal/SDK streams.
        with open("/dev/null", "rb+") as null:
            for fd in (0, 1, 2):
                os.dup2(null.fileno(), fd)
        asyncio.run(bridge(listener))
        os._exit(0)
    listener.close()
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        os.environ[key] = f"http://127.0.0.1:{port}"
    os.environ["ALL_PROXY"] = os.environ["all_proxy"] = f"socks5h://127.0.0.1:{port}"
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "localhost,127.0.0.1,::1"


def main():
    if os.path.exists("/run/agentwrap/public.sock"):
        start_proxy()
    with open("/run/agentwrap/env.json") as source:
        os.environ.update(json.load(source))
    argv = sys.argv[1:]
    try:
        os.execvpe(argv[0], argv, os.environ)
    except FileNotFoundError:
        print(f"agentwrap: command not found: {argv[0]}", file=sys.stderr)
        return 127
    except PermissionError:
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
