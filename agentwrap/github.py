"""Host provisioning and per-repository SSH configuration for GitHub pushes."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from . import session


def repository(value):
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9._-]{1,100}", value)
            or value.split("/")[1] in (".", "..") or value.lower().endswith(".git")):
        raise ValueError(f"expected a GitHub OWNER/REPO: {value!r}")
    return value.lower()


def store():
    return Path.home() / ".config/agentwrap/github"


def directory(repo):
    return store() / repository(repo)


def api(repo, token, *, page=1, payload=None):
    connection = http.client.HTTPSConnection("api.github.com", timeout=15)
    try:
        path = f"/repos/{repo}/keys"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "User-Agent": "agentwrap", "Content-Type": "application/json"}
        if payload is None:
            connection.request("GET", f"{path}?per_page=100&page={page}", headers=headers)
        else:
            connection.request("POST", path, json.dumps(payload), headers)
        response = connection.getresponse()
        if response.status not in (200, 201):
            raise ValueError(f"GitHub deploy keys for {repo}: HTTP {response.status} (check repository Administration permission and deploy-key policy)")
        return json.load(response)
    finally:
        connection.close()


def ensure(repo):
    repo = repository(repo)
    base = directory(repo)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    session.private_dir(base)
    with session.directory_lock(base):
        identity = base / "id_ed25519"
        marker = base / "registered"
        if marker.is_file() and identity.is_file():
            return
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token:
            raise ValueError(f"first grant for {repo} needs a host GH_TOKEN with repository Administration write permission")
        if not identity.exists():
            with tempfile.TemporaryDirectory(dir=base) as tmp:
                key = Path(tmp) / "key"
                subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
                                f"agentwrap {repo}", "-f", key], check=True)
                key.rename(identity)
        public = subprocess.check_output(["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", identity], text=True)
        public = " ".join(public.split()[:2])
        page = 1
        while True:
            keys = api(repo, token, page=page)
            match = next((k for k in keys if k["key"].split()[:2] == public.split()), None)
            if match:
                break
            if len(keys) < 100:
                match = api(repo, token, payload={"title": f"agentwrap {repo}", "key": public, "read_only": False})
                break
            page += 1
        if match.get("read_only") is not False or match.get("enabled") is False:
            raise ValueError(f"deploy key for {repo} is disabled or read-only")
        marker.write_text(str(match["id"]) + "\n")


# https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
HOST_KEY = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"


def mount(repos, data):
    prefix = "/run/agentwrap/github"
    git = [f"[core]\n\tsshCommand = /usr/bin/ssh -F {prefix}/config"]
    ssh = []
    for repo in repos:
        alias = "github-" + hashlib.sha256(repo.encode()).hexdigest()[:20]
        identity = directory(repo) / "id_ed25519"
        data(f"{prefix}/{alias}", identity.read_text())
        ssh.append(f"Host {alias}\n  HostName ssh.github.com\n  Port 443\n  User git\n"
                   f"  IdentityFile {prefix}/{alias}\n  IdentitiesOnly yes\n  BatchMode yes\n"
                   f"  HostKeyAlias github.com\n  StrictHostKeyChecking yes\n  UserKnownHostsFile {prefix}/hosts\n"
                   "  ProxyCommand /usr/bin/nc.openbsd -U /run/agentwrap/github.sock")
        git.append(f'[url "ssh://git@{alias}/{repo}"]')
        for origin in ("git@github.com:", "https://github.com/", "ssh://git@github.com/"):
            git.append(f"\tinsteadOf = {origin}{repo}")
    data(f"{prefix}/hosts", HOST_KEY + "\n")
    data(f"{prefix}/config", "\n".join(ssh) + "\n")
    data("/etc/gitconfig", "\n".join(git) + "\n")
