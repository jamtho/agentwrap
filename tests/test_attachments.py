import base64
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from agentwrap.attachments import MOUNT, ROOT, Store


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.base)
        with closing(sqlite3.connect(self.base / "projects.sqlite")) as db, db:
            db.execute("CREATE TABLE projects(name, thread)")
            db.executemany("INSERT INTO projects VALUES(?,?)", [("alpha", "thread-a"), ("beta", "thread-b")])

    def upload(self, path, data):
        self.store.handle("mkdir", {"path": str(path.parent), "recursive": True})
        self.store.handle("write", {"path": str(path), "dataBase64": base64.b64encode(data).decode()})

    def deliver(self, thread, *refs):
        return self.store.handle("deliver", {"thread": thread, "references": [str(ref) for ref in refs]})

    def test_paste_registry_and_per_thread_publication(self):
        registry = ROOT / "pasted-text-attachments.json"
        with self.assertRaisesRegex(FileNotFoundError, "ENOENT"):
            self.store.handle("read", {"path": str(registry)})
        self.upload(registry, b"private desktop metadata")
        self.assertEqual(self.deliver("thread-a", registry), {})
        slot = str(uuid4())
        path = ROOT / slot / "notes (1).md"
        self.upload(path, bytes(range(256)))
        self.assertFalse(any(self.store.published.rglob(path.name)))
        expected = f"{MOUNT}/alpha/{slot}/{path.name}"
        self.assertEqual(self.deliver("thread-a", f"## notes: {path}\n"), {str(path): expected})
        self.assertEqual(self.deliver("thread-a", path), {str(path): expected})
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.upload(path, b"different")
        other = ROOT / str(uuid4()) / "other.md"
        self.upload(other, b"other")
        with self.assertRaisesRegex(ValueError, "another chat"):
            self.deliver("thread-b", other, path)
        self.assertFalse(any((self.store.published / "beta").iterdir()))
        self.assertIn(str(other), self.deliver("thread-a", other))
        self.store.handle("remove", {"path": str(path.parent), "recursive": True})
        self.store = Store(self.base)
        with self.assertRaises(FileNotFoundError):
            self.store.handle("read", {"path": str(path)})
        self.assertEqual(self.deliver("thread-a", path), {str(path): expected})
        with self.assertRaisesRegex(ValueError, "another chat"):
            self.deliver("thread-b", path)
        self.assertEqual((self.store.published / "alpha" / slot / path.name).read_bytes(), bytes(range(256)))

    def test_host_files_and_unknown_threads(self):
        for path in ["/etc/passwd", str(ROOT / ".." / "auth.json"), str(ROOT) + "//auth.json"]:
            with self.assertRaises(ValueError):
                self.store.handle("read", {"path": path})
        with self.assertRaisesRegex(ValueError, "registered"):
            self.deliver("unknown", ROOT / str(uuid4()) / "notes")
