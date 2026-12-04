"""Render the AIS phone listener and shortcuts for this host into a staging directory."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    dest = parser.parse_args().destination
    dest.mkdir(parents=True, exist_ok=True)

    launcher = Path.home() / ".local/bin/agentwrap"
    root = Path.home() / ".local/share/agentwrap/ais"
    env = dict(os.environ, AGENTWRAP_STATE_DIR=str(root))
    projects = json.loads(subprocess.check_output(
        [launcher, "hub", "list", "--family", "opencode", "--json"], env=env,
    ))
    project = next((p for p in projects if p["name"] == "ais-research"), None)
    if not project or project["status"] != "active":
        parser.error("start the managed ais-research worker first")
    unit = project["unit"]
    if not re.fullmatch(r"agentwrap-opencode-[0-9a-f]{20}\.service", unit):
        parser.error("unexpected OpenCode worker unit")
    status = subprocess.check_output(
        [launcher, "shell", "ais-research", "--", "opencode", "service", "status"], env=env, text=True,
    )
    native = re.search(r"http://127\.0\.0\.1:(\d+)\b", status)
    if not native or not 1 <= int(native[1]) <= 65535:
        parser.error("could not identify OpenCode's loopback port")

    tailnet = json.loads(subprocess.check_output(["tailscale", "status", "--json"]))
    if tailnet["BackendState"] != "Running":
        parser.error("connect this host to Tailscale first")
    addresses = [ipaddress.ip_address(a) for a in tailnet["Self"]["TailscaleIPs"]]
    ipv4 = next((a for a in addresses if a in ipaddress.ip_network("100.64.0.0/10")), None)
    if ipv4 is None:
        parser.error("no Tailscale IPv4 address found")
    host = tailnet["Self"]["DNSName"].rstrip(".") or str(ipv4)
    if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        parser.error("invalid tailnet hostname")
    port = 18493

    (dest / "agentwrap-ais-mobile.socket").write_text(f"""[Unit]
Description=OpenCode for AIS research on the Tailscale interface

[Socket]
ListenStream={ipv4}:{port}
BindToDevice=tailscale0
FreeBind=yes
Accept=yes

[Install]
WantedBy=sockets.target
""")
    (dest / "agentwrap-ais-mobile@.service").write_text(f"""[Unit]
Description=Connection to the AIS OpenCode service inside Bubblewrap
Requisite={unit}
After={unit}

[Service]
Environment="AGENTWRAP_STATE_DIR=%h/.local/share/agentwrap/ais"
ExecStart=%h/.local/bin/agentwrap shell ais-research -- /usr/bin/nc.openbsd -N 127.0.0.1 {native[1]}
StandardInput=socket
StandardOutput=socket
StandardError=journal
""")
    prefix = '#!/bin/sh\nset -eu\nexport AGENTWRAP_STATE_DIR="$HOME/.local/share/agentwrap/ais"\n'
    cmd = 'exec "$HOME/.local/bin/agentwrap"'
    (dest / "ais-chat").write_text(f"{prefix}{cmd} resume ais-research\n")
    (dest / "ais-pair").write_text(
        f"{prefix}{cmd} shell ais-research -- opencode pair --url http://{host}:{port}\n"
    )


if __name__ == "__main__":
    main()
