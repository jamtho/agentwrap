"""Per-launch host proxy. The filesystem socket is its only listener."""

import asyncio
import ipaddress
import re
from urllib.parse import urlsplit

from .network import connect_public
from .relay import relay


def authority(value, default=None):
    if not value.isascii() or any(c in value for c in "/?#@\\") or any(ord(c) <= 32 for c in value):
        raise ValueError("invalid authority")
    parsed = urlsplit("//" + value)
    port = parsed.port if parsed.port is not None else default
    if not parsed.hostname or not port:
        raise ValueError("missing destination")
    return parsed.hostname, port


async def http_target(reader, first):
    raw = first + await reader.readuntil(b"\r\n\r\n")
    head, *headers = raw[:-4].split(b"\r\n")
    method, target, version = head.decode("ascii").split(" ")
    if version not in ("HTTP/1.0", "HTTP/1.1") or not re.fullmatch(r"[A-Z]+", method):
        raise ValueError("invalid request")
    if method == "CONNECT":
        return authority(target), b"", b"HTTP/1.1 200 Connection Established\r\n\r\n"
    url = urlsplit(target)
    if url.scheme != "http" or url.fragment:
        raise ValueError("expected absolute HTTP URL")
    addr = authority(url.netloc, 80)
    path = (url.path or "/") + ("?" + url.query if url.query else "")
    kept = []
    for line in headers:
        key, sep, _ = line.partition(b":")
        if not sep or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
            raise ValueError("invalid HTTP header")
        if key.lower() not in (b"proxy-authorization", b"proxy-connection", b"connection", b"host"):
            kept.append(line)
    request = [f"{method} {path} {version}".encode("ascii"),
               b"Host: " + url.netloc.encode("ascii"), b"Connection: close", *kept]
    return addr, b"\r\n".join(request) + b"\r\n\r\n", b""


async def socks_target(reader, writer):
    count = (await reader.readexactly(1))[0]
    if 0 not in await reader.readexactly(count):
        writer.write(b"\x05\xff")
        raise ValueError("no compatible SOCKS authentication")
    writer.write(b"\x05\x00")
    version, command, reserved, family = await reader.readexactly(4)
    if (version, command, reserved) != (5, 1, 0):
        raise ValueError("only SOCKS5 CONNECT is supported")
    if family == 3:
        length = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(length)).decode("ascii")
    elif family in (1, 4):
        host = str(ipaddress.ip_address(await reader.readexactly(4 if family == 1 else 16)))
    else:
        raise ValueError("invalid address family")
    port = int.from_bytes(await reader.readexactly(2), "big")
    return (host, port), b"", b"\x05\x00\x00\x01" + bytes(6)


async def listen(path, excluded, services, public=True):
    capacity = asyncio.Semaphore(64)

    async def client(reader, writer):
        remote = None
        socks = False
        connected = False
        try:
            if capacity.locked():
                return
            async with capacity:
                async with asyncio.timeout(20):
                    first = await reader.readexactly(1)
                    socks = first == b"\x05"
                    if socks:
                        addr, preamble, reply = await socks_target(reader, writer)
                    else:
                        addr, preamble, reply = await http_target(reader, first)
                    host, port = addr
                    alias = host.lower().rstrip(".")
                    if alias in services:
                        address, granted_port = services[alias]
                        if port != granted_port:
                            raise ValueError("port outside service grant")
                        remote = await asyncio.open_connection(address, granted_port)
                    elif public:
                        remote = await connect_public(host, port, excluded)
                    else:
                        raise ValueError("destination outside service grants")
                    remote[1].write(preamble)
                    writer.write(reply)
                    connected = True
                await relay((reader, writer), remote)
        except (OSError, ValueError, EOFError, ExceptionGroup):
            if not connected:
                writer.write((b"\x05\x02\x00\x01" + bytes(6)) if socks else
                             b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        finally:
            writer.close()
            if remote:
                remote[1].close()

    return await asyncio.start_unix_server(client, path=path, limit=16384)


async def forward_port(path, port):
    async def client(reader, writer):
        remote = None
        try:
            try:
                remote = await asyncio.open_connection("127.0.0.1", port)
            except ConnectionRefusedError:
                remote = await asyncio.open_connection("::1", port)
            await relay((reader, writer), remote)
        except (OSError, EOFError, ExceptionGroup):
            pass
        finally:
            writer.close()
            if remote:
                remote[1].close()

    return await asyncio.start_unix_server(client, path=path)


async def github_ssh(path, excluded):
    """Transport for repository keys, including sessions with general egress off."""
    async def client(reader, writer):
        remote = None
        try:
            async with asyncio.timeout(20):
                remote = await connect_public("ssh.github.com", 443, excluded)
            await relay((reader, writer), remote)
        except (OSError, EOFError, ExceptionGroup):
            pass
        finally:
            writer.close()
            if remote:
                remote[1].close()

    return await asyncio.start_unix_server(client, path=path)
