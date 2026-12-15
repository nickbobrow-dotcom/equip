#!/usr/bin/env python3
"""Проверки исправлений ревью: env, настройки, расписание, снимок, связка."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import bill_pull
import config
import scheduler
import searchq
import settings_schema as st
import sync_addresses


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

    def test_site_name_setting(self):
        self.assertEqual(st.BY_KEY["site.name"].default, "ВН-Телеком")
        conn = sqlite3.connect(":memory:")
        try:
            ok, errors, _keys = st.save_many(conn, {"site.name": "Выбор-Нет"})
            self.assertTrue(ok, errors)
            self.assertEqual(st.effective(conn, "site.name"), "Выбор-Нет")
            ok, errors, _keys = st.save_many(conn, {"site.name": ""})
            self.assertTrue(ok, errors)
            self.assertEqual(st.effective(conn, "site.name"), "ВН-Телеком")
        finally:
            conn.close()

    def test_ls_prefix_normalization(self):
        self.assertEqual(searchq.norm_ls("ЮЛ-1602"), "ЮЛ1602")
        self.assertEqual(searchq.norm_ls("юл 1602"), "ЮЛ1602")
        self.assertEqual(searchq.norm_ls("ИП-2305"), "ИП2305")
        self.assertEqual(searchq.norm_ls("0016524"), "16524")
        self.assertNotEqual(searchq.norm_ls("1602"), searchq.norm_ls("ЮЛ-1602"))

    def test_link_clients_by_account_id(self):
        path = os.path.join(self.tmp.name, "db.sqlite3")
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            with open("schema.sql", encoding="utf-8") as fh:
                conn.executescript(fh.read())
            accounts = [
                {"id": "500", "customer_id": "700", "personal_account": {"num": "юл-1602"},
                 "customer": {"name": "Орг"}, "params": "0|IP: 10.0.0.1, MAC: AA:BB:CC:DD:EE:01",
                 "block": "0"},
                {"id": "501", "customer_id": "700", "personal_account": {"num": "юл-1602"},
                 "customer": {"name": "Орг"}, "params": "0|IP: 10.0.0.2, MAC: AA:BB:CC:DD:EE:02",
                 "block": "0"},
            ]
            by_mac, by_ip, by_account, sub = bill_pull.pull_accounts(conn, accounts, 0, "t1")
            self.assertEqual(by_account["500"]["customer_id"], 700)
            self.assertEqual(sub["customers"], 1)
            self.assertEqual(conn.execute("SELECT ls FROM subscribers WHERE customer_id=700").fetchone()[0],
                             "ЮЛ-1602")
            for rid, account_id, params_id, mac, ip in (
                    (1, 500, 1, "AA:BB:CC:DD:EE:01", "10.0.0.1"),
                    (2, 501, 2, "AA:BB:CC:DD:EE:02", "10.0.0.2"),
                    (3, 999, 3, "AA:BB:CC:DD:EE:03", "10.0.0.3")):
                conn.execute("INSERT INTO clients(id,account_id,params_id,mac,ip,status,raw,synced_at) "
                             "VALUES(?,?,?,?,?,?,?,?)", (rid, account_id, params_id, mac, ip, "a", "{}", "t1"))
            bill_pull.link_clients(conn, by_mac, by_ip, "t1", by_account=by_account)
            rows = {r["id"]: r for r in conn.execute(
                "SELECT id, customer_id, ls, name FROM clients ORDER BY id")}
            self.assertEqual(rows[1]["customer_id"], 700)
            self.assertIsNone(rows[2]["customer_id"])
            self.assertEqual(rows[2]["ls"], "ЮЛ-1602")
            self.assertIsNone(rows[3]["customer_id"])
        finally:
            conn.close()

    def test_prune_guard_skips_empty_or_partial_feed(self):
        path = os.path.join(self.tmp.name, "db.sqlite3")
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            with open("schema.sql", encoding="utf-8") as fh:
                conn.executescript(fh.read())
            for i in (1, 2, 3):
                conn.execute("INSERT INTO clients(id,account_id,params_id,mac,ip,status,raw,synced_at) "
                             "VALUES(?,?,?,?,?,?,?,?)", (i, i, i, f"AA:BB:CC:DD:EE:0{i}", f"10.0.0.{i}",
                                                       "a", "{}", "old"))
            for i in (10, 11):
                conn.execute("INSERT INTO subscribers(customer_id,ls,name,synced_at) VALUES(?,?,?,?)",
                             (i, str(i), f"Абонент {i}", "old"))
            conn.commit()
            st1 = bill_pull.pull_services(conn, {}, "new")
            self.assertTrue(st1.get("prune_skipped"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0], 3)
            one = {"1": {"service": {}, "block": "0",
                         "params": {"100": {"mac": "AA:BB:CC:DD:EE:01", "ip": "10.0.0.1"}}}}
            st2 = bill_pull.pull_services(conn, one, "new")
            self.assertTrue(st2.get("prune_skipped"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0], 4)
            _bm, _bi, _ba, sub = bill_pull.pull_accounts(
                conn, [{"id": "1", "customer_id": "10", "personal_account": {"num": "10"},
                        "customer": {"name": "Абонент 10"}}], 0, "new")
            self.assertTrue(sub.get("prune_skipped"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0], 2)
        finally:
            conn.close()

    def test_sync_addresses_removes_stale_auto_links(self):
        path = os.path.join(self.tmp.name, "addr.sqlite3")
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE devices(id INTEGER PRIMARY KEY, ip TEXT, name TEXT, nasp TEXT, street TEXT, house TEXT);
            CREATE TABLE addr_address(id INTEGER PRIMARY KEY, name TEXT, nasp TEXT, street TEXT, house TEXT,
                                      address_type INTEGER, mountpoint INTEGER);
            CREATE TABLE device_address(device_id INTEGER, address_id INTEGER, source TEXT,
                                        confidence TEXT, matched_at TEXT,
                                        PRIMARY KEY(device_id, address_id));
            INSERT INTO devices VALUES(1,'1.1.1.1','Коммутатор','д. Тест','ул. Тест','1');
            INSERT INTO addr_address VALUES(1,'','д. Тест','ул. Тест','1',0,0);
            INSERT INTO device_address VALUES(1,1,'auto_by_name','medium','old');
        """)
        conn.commit()
        conn.close()

        def new_conn():
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            return c

        with mock.patch.object(sync_addresses.core, "connect", side_effect=new_conn):
            sync_addresses.link_devices()
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM device_address").fetchone()[0], 0)
        finally:
            conn.close()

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
