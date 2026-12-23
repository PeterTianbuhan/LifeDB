"""Fictional mounted exports. No account, device or network needed."""

import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from components.desktop import health_sync


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "input"
        self.dest = self.root / "archive"
        self.export = self.src / "Health Sync Activity" / "day.csv"
        self.export.parent.mkdir(parents=True)
        self.target = self.dest / "Health" / "Health Sync" / self.export.relative_to(self.src)

    def sync(self, rc=0):
        self.assertEqual(health_sync.run(self.dest, self.src), rc)
        return json.loads((self.dest / "state" / "health-sync.json").read_text())

    def test_new_revision_without_mirroring_deletes(self):
        (self.src / "other.csv").write_bytes(b"ignore")
        self.export.write_bytes(b"first")
        self.assertEqual(self.sync()["copied"], 1)
        self.assertEqual(self.sync()["unchanged"], 1)
        self.export.write_bytes(b"second")
        self.assertEqual(self.sync()["versions"], 1)
        self.export.unlink()
        self.assertEqual(self.sync(1)["phase"], "empty")
        self.assertEqual(self.target.read_bytes(), b"second")
        sha = hashlib.sha256(b"first").hexdigest()
        self.assertEqual((self.dest / "state" / "health-revisions" / sha[:2] / sha).read_bytes(), b"first")

    def test_rejects_nested_roots_and_skips_links(self):
        self.export.write_bytes(b"fixture")
        with self.assertRaises(ValueError):
            health_sync.run(self.src / "output", self.src)
        secret = self.root / "not-an-export"
        secret.write_text("unrelated")
        (self.export.parent / "link.csv").symlink_to(secret)
        self.assertEqual(self.sync()["checked"], 1)
        self.assertFalse((self.target.parent / "link.csv").exists())

    def test_bad_export_keeps_last_verified_copy(self):
        self.export.write_bytes(b"v1")
        self.sync()
        self.export.write_bytes(b"")
        self.assertEqual(self.sync(1)["phase"], "review")
        self.export.write_bytes(b"new")
        with patch.object(health_sync, "digest", return_value="wrong"):
            self.assertEqual(self.sync(1)["errors"], 1)
        self.assertEqual(self.target.read_bytes(), b"v1")
        self.assertEqual(self.export.read_bytes(), b"new")
