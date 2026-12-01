"""Public TCP destination policy. Runs on the host, never in the agent."""

import asyncio
import ipaddress
import json
import socket
from pathlib import Path


class Denied(OSError):
    pass


# Translation and transition prefixes can carry a second, protected address.
EXCLUDED = tuple(map(ipaddress.ip_network, (
    "192.0.0.0/24", "192.88.99.0/24", "2001::/23", "2002::/16",
    "3fff::/20", "2001:db8::/32",
)))
V6_UNICAST = ipaddress.ip_network("2000::/3")


async def routes(family, *args):
    proc = await asyncio.create_subprocess_exec(
        "/usr/sbin/ip", "-j", family, "route", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise Denied("route lookup failed")
    return json.loads(out)


def public_address(addr, excluded):
    return (addr.is_global and not addr.is_multicast and
            (addr.version == 4 or addr in V6_UNICAST) and
            not any(addr in net for net in (*EXCLUDED, *excluded)))


def physical_default(addr, route, inventory):
    dev = route.get("dev", "")
    gateway = route.get("gateway")
    if (route.get("dst") != "default" or route.get("type", "unicast") != "unicast"
            or route.get("table", "main") != "main" or not gateway
            or not (Path("/sys/class/net") / dev / "device").exists()):
        raise Denied("destination does not use a physical internet uplink")

    # Inspect all routing tables, including Tailscale's policy routing table.
    # A gateway can itself be publicly numbered on a point-to-point server.
    for entry in inventory:
        dst = entry.get("dst")
        if entry.get("gateway") == str(addr):
            raise Denied("gateway address")
        if dst and dst != "default" and addr in ipaddress.ip_network(dst, strict=False):
            raise Denied("destination has a specific host route")
    return dev


async def uplink(addr):
    family = "-4" if addr.version == 4 else "-6"
    match, inventory = await asyncio.gather(
        routes(family, "get", str(addr), "fibmatch"),
        routes(family, "show", "table", "all"),
    )
    if len(match) != 1:
        raise Denied("ambiguous route")
    return physical_default(addr, match[0], inventory)


async def connect_public(host, port, excluded):
    if not 0 < port < 65536 or not host or "%" in host:
        raise Denied("invalid destination")
    loop = asyncio.get_running_loop()
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        # Absolute DNS names avoid the host's search domains.
        name = host.rstrip(".")
        if "." not in name:
            raise Denied("single-label name")
        answers = await loop.getaddrinfo(name + ".", port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(ipaddress.ip_address(a[4][0]) for a in answers))
    else:
        addresses = [literal]

    if not addresses or any(not public_address(a, excluded) for a in addresses):
        raise Denied("protected address")
    for addr in addresses:
        try:
            dev = await uplink(addr)
        except Denied:
            # One address family can lack a usable uplink.
            continue
        family = socket.AF_INET if addr.version == 4 else socket.AF_INET6
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, dev.encode() + b"\0")
            # Connect to the checked numeric address. Never resolve a name twice.
            await asyncio.wait_for(loop.sock_connect(sock, (str(addr), port)), 5)
            if await uplink(addr) != dev:
                raise Denied("route changed")
            return await asyncio.open_connection(sock=sock)
        except OSError:
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise Denied("no approved reachable address")
