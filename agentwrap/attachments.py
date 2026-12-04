"""Private staging for native Codex uploads and per-project, read-only delivery."""

import asyncio
import base64
from contextlib import closing
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import tempfile
import time

from . import exports, session

ROOT = PurePosixPath("/home/agent/.codex/attachments")
# Desktop creates a fresh UUID directory for each upload or paste.
SLOT = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.I)
REFERENCE = re.compile(re.escape(str(ROOT)) + "/" + "(" + SLOT.pattern + ")/", re.I)
MOUNT = "/run/agentwrap/attachments"
MAX_FRAME = 128 * 1024 * 1024
NATIVE_VERSION = "0.172.0"


def installation():
    return Path.home() / ".local/lib/agentwrap"


def server_binary():
    binary = installation() / ("codex-" + NATIVE_VERSION) / "codex-app-server"
    if not binary.is_file():
        return None
    codex = shutil.which("codex")
    manifest = Path(codex).resolve().parent.parent / "codex-package.json" if codex else None
    if not manifest or not manifest.is_file() or json.loads(manifest.read_text()).get("version") != NATIVE_VERSION:
        raise ValueError(f"the installed attachment adapter needs Codex {NATIVE_VERSION}; see README")
    return binary


def upload_path(value):
    path = PurePosixPath(value)
    if (not path.is_absolute() or value != str(path) or value.startswith("//") or ".." in path.parts
            or len(value.encode()) > 4096 or any(ord(ch) < 32 for ch in value)
            or any(len(part.encode()) > 255 for part in path.parts[1:])):
        raise ValueError("invalid upload path")
    if not path.is_relative_to(ROOT):
        raise ValueError("outside the composer attachment directory")
    return path


class Store:
    def __init__(self, base):
        self.base = base
        self.published = base / "attachments"
        self.published.mkdir(mode=0o700, exist_ok=True)
        session.private_dir(self.published)
        self.database = base / "uploads.sqlite"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS uploads
                        (path TEXT PRIMARY KEY, parent TEXT NOT NULL, data BLOB, owner TEXT,
                         created INTEGER NOT NULL, modified INTEGER NOT NULL, removed INTEGER NOT NULL DEFAULT 0)""")
            db.execute("CREATE INDEX IF NOT EXISTS upload_parent ON uploads(parent)")

    def project_mount(self, name):
        directory = self.published / session.validate_id(name)
        directory.mkdir(mode=0o700, exist_ok=True)
        session.private_dir(directory)
        return directory, MOUNT + "/" + name, False

    def deliver(self, db, params):
        thread = params["thread"]
        with closing(sqlite3.connect((self.base / "projects.sqlite").as_uri() + "?mode=ro", uri=True)) as routes:
            row = routes.execute("SELECT name FROM projects WHERE thread=?", (thread,)).fetchone()
        if not row:
            raise ValueError("attachments need a registered agentwrap project chat")
        directory, mount, _ = self.project_mount(row[0])
        refs = params["references"]
        slots = {m.group(1) for ref in refs for m in REFERENCE.finditer(ref)}
        matches = {}
        for slot in slots:
            for path, owner in db.execute("SELECT path,owner FROM uploads WHERE parent=? AND data IS NOT NULL",
                                          (str(ROOT / slot),)):
                boundary = re.escape(path) + r"""(?=$|[\s\x22'`>)\]}.,;:])"""
                if not any(re.search(boundary, ref) for ref in refs):
                    continue
                if owner is not None and owner != thread:
                    raise ValueError("attachment belongs to another chat")
                matches[path] = slot
        # Commit ownership before publishing any file. A retry repairs an interrupted copy.
        db.executemany("UPDATE uploads SET owner=? WHERE path=?", ((thread, p) for p in matches))
        db.commit()
        result = {}
        for path, slot in matches.items():
            filename = PurePosixPath(path).name
            destination = directory / slot
            destination.mkdir(mode=0o700, exist_ok=True)
            file = destination / filename
            if not file.exists():
                row = db.execute("SELECT data FROM uploads WHERE path=? AND owner=?", (path, thread)).fetchone()
                if not row:
                    raise ValueError("attachment was removed during delivery")
                with tempfile.NamedTemporaryFile(dir=destination, delete=False) as tmp:
                    try:
                        tmp.write(row[0])
                        tmp.flush()
                        os.replace(tmp.name, file)
                    finally:
                        Path(tmp.name).unlink(missing_ok=True)
            result[path] = f"{mount}/{slot}/{filename}"
        return result

    def handle(self, method, params):
        if method in ("export_stat", "export_read"):
            return exports.handle(self.base, method, params)
        with closing(sqlite3.connect(self.database, timeout=30)) as db, db:
            db.execute("BEGIN IMMEDIATE" if method in ("deliver", "mkdir", "write", "remove") else "BEGIN")
            if method == "deliver":
                return self.deliver(db, params)
            path = upload_path(params["path"])
            key = str(path)
            row = db.execute("SELECT data IS NULL, owner, created, modified, removed FROM uploads WHERE path=?", (key,)).fetchone()
            now = time.time_ns() // 1_000_000
            if method == "mkdir":
                chain = [p for p in reversed(path.parents) if p.is_relative_to(ROOT)] + [path]
                for directory in chain:
                    if directory != path and params.get("recursive") is False:
                        if not db.execute("SELECT 1 FROM uploads WHERE path=?", (str(directory),)).fetchone():
                            raise ValueError("missing parent directory")
                    db.execute("INSERT OR IGNORE INTO uploads(path,parent,created,modified) VALUES(?,?,?,?)",
                               (str(directory), str(directory.parent), now, now))
                    if not db.execute("SELECT data IS NULL FROM uploads WHERE path=?", (str(directory),)).fetchone()[0]:
                        raise ValueError("attachment path is a file")
                return {}
            if method == "write":
                if path == ROOT or (row and row[0]):
                    raise ValueError("attachment path is a directory")
                if not db.execute("SELECT 1 FROM uploads WHERE path=? AND data IS NULL", (str(path.parent),)).fetchone():
                    raise ValueError("missing upload directory")
                data = base64.b64decode(params["dataBase64"], validate=True)
                if row and row[1]:
                    if db.execute("SELECT data=? FROM uploads WHERE path=?", (data, key)).fetchone()[0]:
                        db.execute("UPDATE uploads SET removed=0 WHERE path=?", (key,))
                        return {}
                    raise ValueError("an attachment already delivered to a chat is immutable")
                db.execute("""INSERT INTO uploads(path,parent,data,created,modified) VALUES(?,?,?,?,?)
                           ON CONFLICT(path) DO UPDATE SET data=excluded.data,modified=excluded.modified""",
                           (key, str(path.parent), data, now, now))
                return {}
            if not row or row[4]:
                if method == "remove" and params.get("force") is not False:
                    return {}
                raise FileNotFoundError("ENOENT: No such file or directory")
            directory, _, created, modified, _ = row
            if method == "stat":
                return dict(isDirectory=bool(directory), isFile=not directory, isSymlink=False,
                            createdAtMs=created, modifiedAtMs=modified)
            if method == "read" and not directory:
                data, = db.execute("SELECT data FROM uploads WHERE path=?", (key,)).fetchone()
                return {"dataBase64": base64.b64encode(data).decode()}
            if method == "list" and directory:
                entries = db.execute("SELECT path,data IS NULL FROM uploads WHERE parent=? AND removed=0 ORDER BY path", (key,))
                return {"entries": [dict(fileName=PurePosixPath(p).name, isDirectory=bool(d), isFile=not d)
                                    for p, d in entries]}
            if method == "remove":
                if directory:
                    if params.get("recursive") is False and db.execute(
                            "SELECT 1 FROM uploads WHERE parent=? AND removed=0", (key,)).fetchone():
                        raise ValueError("upload directory contains files")
                # Keep delivered bytes and ownership for chat retries after the Mac releases a paste.
                # A trailing slash prevents sibling prefix matches, including names with SQL wildcards.
                prefix = key + "/"
                selected = "path=? OR substr(path,1,?)=?"
                args = (key, len(prefix), prefix)
                db.execute(f"DELETE FROM uploads WHERE owner IS NULL AND ({selected})", args)
                db.execute(f"UPDATE uploads SET removed=1 WHERE {selected}", args)
                return {}
            raise ValueError("invalid attachment operation")

    async def client(self, reader, writer):
        started = False
        try:
            try:
                async with asyncio.timeout(90):
                    size = int.from_bytes(await reader.readexactly(4), "big")
                    if size > MAX_FRAME:
                        raise ValueError("attachment request too large")
                    req = json.loads(await reader.readexactly(size))
                    if req["method"] == "export_stream":
                        with exports.open_file(self.base, req["params"]["path"]) as (src, info):
                            reply = json.dumps({"result": {"size": info.st_size}}).encode()
                            writer.write(len(reply).to_bytes(4, "big") + reply)
                            started = True
                            await writer.drain()
                            if info.st_size:
                                await asyncio.get_running_loop().sendfile(writer.transport, src, count=info.st_size)
                            return
                    result = await asyncio.to_thread(self.handle, req["method"], req["params"])
                    reply = json.dumps({"result": result}).encode()
            except (ValueError, KeyError, TypeError, OSError, EOFError, sqlite3.Error) as error:
                if started:
                    return  # The reader detects a truncated stream by its announced size.
                reply = json.dumps({"error": str(error)[:300]}).encode()
            writer.write(len(reply).to_bytes(4, "big") + reply)
            await writer.drain()
        finally:
            writer.close()
