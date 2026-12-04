from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agentwrap import exports


class ExportTests(unittest.TestCase):
    def test_only_linked_regular_files_from_one_project(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        base = root / ".hub"
        base.mkdir()
        db = self.enterContext(closing(sqlite3.connect(base / "projects.sqlite")))
        db.execute("CREATE TABLE projects(name,thread)")
        with db:
            db.executemany("INSERT INTO projects VALUES(?,?)", [("alpha", "a"), ("beta", "b")])
            exports.setup(db)
        directory = root / "alpha/artifacts"
        directory.mkdir(parents=True)
        (directory / "a b.png").write_bytes(b"alpha only")
        (directory / "link").symlink_to(base)
        msg = {"type": "agentMessage", "text": "![art](/artifacts/a%20b.png) [link](/artifacts/link/projects.sqlite)"}
        exports.record(db, "a", dict(msg, type="userMessage"))
        with self.assertRaises(FileNotFoundError):
            exports.handle(base, "export_read", {"path": "/artifacts/a b.png"})
        exports.record(db, "a", msg)
        with exports.open_file(base, "/artifacts/a b.png") as (f, _):
            self.assertEqual(f.read(), b"alpha only")
        for path in ["/artifacts/link/projects.sqlite", "/artifacts/../.hub/projects.sqlite", "/etc/passwd"]:
            with self.assertRaises(ValueError):
                exports.handle(base, "export_read", {"path": path})
        exports.record(db, "b", msg)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            exports.handle(base, "export_read", {"path": "/artifacts/a b.png"})
