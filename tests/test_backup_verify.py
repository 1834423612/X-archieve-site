import tempfile
import unittest
import zipfile
from pathlib import Path

from worker.backup import export_bundle
from worker.backup_verify import export_database_bundle, verify_bundle
from worker.database import connect


class BackupVerifyTests(unittest.TestCase):
    def test_checksum_and_standalone_schema_dump(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "snapshot.zip"
            export_database_bundle(dest)
            result = verify_bundle(dest)
            self.assertTrue(result["databaseDump"])
            with zipfile.ZipFile(dest) as archive:
                dump = archive.read("database.dump")
                self.assertTrue(dump.startswith(b"PGDMP"))
                (root / "schema.dump").write_bytes(dump)
                import subprocess

                listing = subprocess.check_output(
                    ["pg_restore", "--list", str(root / "schema.dump")], text=True
                )
                self.assertIn("TABLE xarchive posts", listing)
                self.assertIn("TABLE DATA xarchive posts", listing)
                self.assertIn("TABLE xarchive site_users", listing)
                self.assertNotIn("TABLE DATA xarchive site_", listing)
                with zipfile.ZipFile(root / "corrupt.zip", "w") as damaged:
                    for name in archive.namelist():
                        damaged.writestr(
                            name, b"broken" if name == "database.dump" else archive.read(name)
                        )
            with self.assertRaises(ValueError):
                verify_bundle(root / "corrupt.zip")
            with connect() as db:
                export_bundle(db, root / "portable.zip")
                self.assertFalse(verify_bundle(root / "portable.zip")["databaseDump"])
                db.rollback()
