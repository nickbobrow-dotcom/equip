import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))


class TestMacUpperIndexes(unittest.TestCase):
    def run_migration(self, db: str) -> str:
        env = os.environ.copy()
        env["EQUIP_DB"] = db
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "migrate_mac_upper_indexes.py")],
            cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        return proc.stdout

    def test_skip_equivalent_create_missing_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "test.sqlite3")
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE clients (mac TEXT);
                CREATE INDEX idx_clients_upper ON clients(UPPER(mac));
                CREATE TABLE mac_seen (mac TEXT);
                CREATE TABLE onus (onu_mac TEXT);
                CREATE TABLE mac_history (mac TEXT);
            """)
            conn.close()
            out = self.run_migration(db)
            self.assertIn("создано 3", out)
            self.assertIn("уже были 1", out)
            conn = sqlite3.connect(db)
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}
            conn.close()
            self.assertIn("idx_clients_upper", names)
            self.assertNotIn("idx_clients_mac_u", names)
            self.assertIn("idx_mac_seen_mac_u", names)
            self.assertIn("idx_onus_mac_u", names)
            self.assertIn("idx_mac_history_mac_u", names)
            out = self.run_migration(db)
            self.assertIn("создано 0", out)
            self.assertIn("уже были 4", out)


if __name__ == "__main__":
    unittest.main()
