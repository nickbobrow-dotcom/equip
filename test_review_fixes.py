#!/usr/bin/env python3
"""Проверки исправлений ревью: env, настройки, расписание, снимок, связка."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest

import bill_pull
import config
import scheduler
import settings_schema as st


class ReviewFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_env_does_not_execute_shell(self):
        path = os.path.join(self.tmp.name, ".env")
        config.update_env({"INJECT": "$(echo BAD)", "QUOTE": 'a"b$c`d'}, path)
        self.assertEqual(config.read_env(path)["INJECT"], "$(echo BAD)")
        self.assertEqual(config.read_env(path)["QUOTE"], 'a"b$c`d')
        # source безопасен: подстановки остаются текстом, а не командой.
        import subprocess
        out = subprocess.check_output(
            ["bash", "-c", 'set -a; . "$1"; printf "%s|%s" "$INJECT" "$QUOTE"', "_", path],
            text=True)
        self.assertEqual(out, '$(echo BAD)|a"b$c`d')

    def test_settings_batch_is_atomic(self):
        path = os.path.join(self.tmp.name, "db.sqlite3")
        conn = sqlite3.connect(path)
        try:
            ok, errors, _keys = st.save_many(conn, {"billing.enabled": "0", "billing.timeout": "bad"})
            self.assertFalse(ok)
            self.assertTrue(errors)
            self.assertEqual(st.effective(conn, "billing.enabled"), "1")
            ok, errors, _keys = st.save_many(conn, {"billing.enabled": "0", "billing.timeout": "120"})
            self.assertTrue(ok, errors)
            self.assertEqual(st.effective(conn, "billing.enabled"), "0")
        finally:
            conn.close()

    def test_scheduler_uses_health_port(self):
        text = scheduler.render_cron("/tmp/equip", "/tmp/py", "/tmp/data", "", "127.0.0.1", 9300)
        self.assertIn("http://127.0.0.1:9300/healthz", text)
        self.assertNotIn("http://127.0.0.1:9200/healthz", text)

    def test_snapshot_hash_ignores_built_at(self):
        old = bill_pull.SNAPSHOT
        bill_pull.SNAPSHOT = os.path.join(self.tmp.name, "accounts.json")
        try:
            bill_pull.write_snapshot([{"id": 1}])
            first = os.path.getmtime(bill_pull.SNAPSHOT)
            time.sleep(1.1)
            self.assertEqual(bill_pull.write_snapshot([{"id": 1}]), "без изменений")
            self.assertEqual(first, os.path.getmtime(bill_pull.SNAPSHOT))
        finally:
            bill_pull.SNAPSHOT = old

    def test_link_clients_clears_stale_pointer(self):
        path = os.path.join(self.tmp.name, "db.sqlite3")
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            with open("schema.sql", encoding="utf-8") as fh:
                conn.executescript(fh.read())
            conn.execute("INSERT INTO clients(id,account_id,params_id,mac,ip,status,customer_id,ls,name) "
                         "VALUES(1,1,1,'AA:AA:AA:AA:AA:AA','1.1.1.1','активен',5,'OLD','OLD')")
            conn.commit()
            bill_pull.link_clients(conn, {}, {}, "now")
            row = conn.execute("SELECT customer_id, ls, name FROM clients WHERE id=1").fetchone()
            self.assertEqual(tuple(row), (None, None, None))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
