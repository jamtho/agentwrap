"""Resolve links posted by managed Codex chats to regular files in their artifact directories."""

import base64
from contextlib import closing, contextmanager
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
from urllib.parse import unquote

from . import session

# Markdown inline links, including images, angle-delimited destinations, and balanced filename parentheses.
LINK = re.compile(r"\]\(\s*(?:<(?P<angle>/artifacts/[^<>\n]+)>|(?P<plain>/artifacts/(?:\\.|[^()<>\s\\]|\([^()\n]*\))+))(?=[\s)])")
ROOT = PurePosixPath("/artifacts")
MAX_INLINE = 32 * 1024 * 1024


def relative(path):
    value = PurePosixPath(path)
    if (str(value) != path or not value.is_relative_to(ROOT) or value == ROOT or ".." in value.parts
            or len(path.encode()) > 4096 or any(ord(char) < 32 for char in path)):
        raise ValueError("invalid artifact path")
    return value.relative_to(ROOT)


def setup(db):
    db.execute("CREATE TABLE IF NOT EXISTS export_links(path TEXT, thread TEXT, PRIMARY KEY(path,thread))")
    db.execute("CREATE TABLE IF NOT EXISTS export_history(thread TEXT PRIMARY KEY, newest_turn TEXT NOT NULL)")


def record(db, thread, item):
    if item.get("type") != "agentMessage":
        return
    paths = set()
    for match in LINK.finditer(item.get("text", "")):
        path = unquote(re.sub(r"\\([()\\])", r"\1", match["angle"] or match["plain"]))
        try:
            relative(path)
        except ValueError:
            continue
        paths.add(path)
    if paths:
        with db:
            db.executemany("INSERT OR IGNORE INTO export_links SELECT ?,thread FROM projects WHERE thread=?",
                           [(path, thread) for path in paths])


async def recover(db, rpc, thread):
    previous = db.execute("SELECT newest_turn FROM export_history WHERE thread=?", (thread,)).fetchone()
    cursor = newest = None
    while True:
        params = {"threadId": thread, "limit": 4, "itemsView": "summary", "sortDirection": "desc"}
        if cursor:
            params["cursor"] = cursor
        page = await rpc.call("thread/turns/list", params)
        turns = page["data"]
        if not turns:
            break
        newest = newest or turns[0]["id"]
        for turn in turns:
            for item in turn.get("items", []):
                record(db, thread, item)
            if previous and turn["id"] == previous[0]:
                break
        else:
            cursor = page.get("nextCursor")
            if cursor:
                continue
        break
    if newest:
        with db:
            db.execute("INSERT OR REPLACE INTO export_history VALUES(?,?)", (thread, newest))


@contextmanager
def open_file(base, path):
    tail = relative(path)
    with closing(sqlite3.connect((base / "projects.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""SELECT p.name FROM export_links e JOIN projects p ON p.thread=e.thread
                             WHERE e.path=? LIMIT 2""", (path,)).fetchall()
    if not rows:
        raise FileNotFoundError("ENOENT: no project has shared this artifact")
    if len(rows) != 1:
        raise ValueError("artifact link is ambiguous; share it under a project-specific directory")
    # Pin every component, including the project and artifacts directories. Never open devices or sockets.
    fd = session.open_path(base.parent / session.validate_id(rows[0][0]) / "artifacts" / tail)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("expected a regular artifact file")
        with open(f"/proc/self/fd/{fd}", "rb") as stream:
            yield stream, info
    finally:
        os.close(fd)


def handle(base, method, params):
    with open_file(base, params["path"]) as (stream, info):
        if method == "export_stat":
            return dict(isDirectory=False, isFile=True, isSymlink=False, createdAtMs=info.st_ctime_ns // 1_000_000,
                        modifiedAtMs=info.st_mtime_ns // 1_000_000)
        if info.st_size > MAX_INLINE:
            raise ValueError("artifact exceeds the 32 MiB inline file limit")
        data = stream.read(info.st_size)
        if len(data) != info.st_size:
            raise OSError("artifact changed during read")
        return {"dataBase64": base64.b64encode(data).decode()}
