"""Карточка абонента: кого открывает набор ключей из биллинга.

Запуск из каталога сервиса:
  /var/www/equip/.venv/bin/python test_client_card.py
Боевую базу и порт 9200 не трогает.
"""
from __future__ import annotations

import sqlite3
import unittest

import client_card


def memory_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE clients (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER,
            account_id INTEGER,
            params_id INTEGER,
            ls TEXT,
            name TEXT,
            mac TEXT,
            ip TEXT
        );
        CREATE TABLE subscribers (
            customer_id INTEGER PRIMARY KEY,
            ls TEXT,
            name TEXT
        );
        """)
    return conn


def add_client(conn, **fields) -> None:
    cols = ["customer_id", "account_id", "params_id", "ls", "name", "mac", "ip"]
    values = [fields.get(c) for c in cols]
    conn.execute(
        f"INSERT INTO clients ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        values)


def add_subscriber(conn, customer_id, ls, name) -> None:
    conn.execute(
        "INSERT INTO subscribers (customer_id, ls, name) VALUES (?, ?, ?)",
        (customer_id, ls, name))


class LoadClientCardTest(unittest.TestCase):
    def test_empty_request_is_unknown(self):
        card = client_card.load_client_card(memory_db())
        self.assertFalse(card.known)
        self.assertIsNone(card.client)
        self.assertIsNone(card.subscriber)
        self.assertEqual(card.mac, "")
        self.assertEqual(card.ip, "")

    def test_ls_opens_subscriber_and_service(self):
        conn = memory_db()
        add_subscriber(conn, 10, "100200", "Иванов")
        add_client(conn, customer_id=10, params_id=55, ls="100200",
                   name="интернет", mac="aa:bb:cc:dd:ee:ff", ip="10.0.0.5")
        card = client_card.load_client_card(conn, ls="  100200  ")
        self.assertEqual(card.customer_id, 10)
        self.assertEqual(card.subscriber["name"], "Иванов")
        self.assertEqual(card.client["params_id"], 55)
        self.assertEqual(card.mac, "aa:bb:cc:dd:ee:ff")
        self.assertEqual(card.ip, "10.0.0.5")
        self.assertTrue(card.known)

    def test_customer_id_is_not_matched_as_account_id(self):
        # account_id соседней услуги совпадает с чужим customer_id.
        conn = memory_db()
        add_client(conn, customer_id=16496, account_id=16501, params_id=1, name="чужой")
        add_client(conn, customer_id=16501, account_id=999, params_id=2, name="нужный")
        add_subscriber(conn, 16501, "16501", "Нужный")
        card = client_card.load_client_card(conn, customer_id=16501)
        self.assertEqual(card.client["name"], "нужный")
        self.assertEqual(card.subscriber["name"], "Нужный")

    def test_params_id_wins_over_account_id(self):
        conn = memory_db()
        add_client(conn, customer_id=1, account_id=50, params_id=7, name="по услуге")
        add_client(conn, customer_id=2, account_id=77, params_id=8, name="по лицевому id")
        card = client_card.load_client_card(conn, params_id=7, account_id=77)
        self.assertEqual(card.client["name"], "по услуге")

    def test_mac_finds_service_when_ids_miss(self):
        conn = memory_db()
        add_client(conn, customer_id=3, params_id=9, mac="AA:BB:CC:DD:EE:02",
                   ip="10.1.1.2", name="по маку")
        add_subscriber(conn, 3, "300", "Петров")
        card = client_card.load_client_card(conn, mac="aa:bb:cc:dd:ee:02")
        self.assertEqual(card.client["name"], "по маку")
        self.assertEqual(card.subscriber["name"], "Петров")
        self.assertEqual(card.mac, "AA:BB:CC:DD:EE:02")

    def test_given_customer_id_keeps_its_own_subscriber(self):
        conn = memory_db()
        add_subscriber(conn, 1, "1", "запрошенный")
        add_subscriber(conn, 2, "2", "из услуги")
        add_client(conn, customer_id=2, params_id=7, mac="AA:BB:CC:DD:EE:01", name="услуга")
        card = client_card.load_client_card(conn, customer_id=1, params_id=7)
        self.assertEqual(card.subscriber["name"], "запрошенный")
        self.assertEqual(card.customer_id, 1)

    def test_missing_subscriber_still_joins_by_service_mac(self):
        conn = memory_db()
        add_subscriber(conn, 2, "2", "из услуги")
        add_client(conn, customer_id=2, params_id=7, mac="AA:BB:CC:DD:EE:01", name="услуга")
        card = client_card.load_client_card(conn, customer_id=1, params_id=7)
        self.assertEqual(card.subscriber["name"], "из услуги")
        self.assertEqual(card.customer_id, 1)

    def test_without_mac_missing_customer_does_not_fall_through(self):
        # Прямой поиск обрывается на первом id, даже если справочника нет.
        # Без MAC услуги запасной склейки тоже нет.
        conn = memory_db()
        add_subscriber(conn, 2, "2", "из услуги")
        add_client(conn, customer_id=2, params_id=7, mac="", name="услуга")
        card = client_card.load_client_card(conn, customer_id=1, params_id=7)
        self.assertIsNone(card.subscriber)
        self.assertEqual(card.client["name"], "услуга")

    def test_mac_join_finds_subscriber_when_no_customer_id_was_given(self):
        conn = memory_db()
        add_subscriber(conn, 2, "2", "из услуги")
        add_client(conn, customer_id=2, params_id=7, mac="AA:BB:CC:DD:EE:01", name="услуга")
        card = client_card.load_client_card(conn, params_id=7)
        self.assertEqual(card.subscriber["name"], "из услуги")

    def test_ls_prefix_variants_find_subscriber(self):
        conn = memory_db()
        add_subscriber(conn, 10, "ЮЛ-1602", "Организация")
        add_client(conn, customer_id=10, params_id=55, ls="ЮЛ-1602",
                   name="Организация", mac="aa:bb:cc:dd:ee:ff", ip="10.0.0.5")
        for query in ("ЮЛ-1602", "юл-1602", "ЮЛ1602", "ЮЛ 1602",
                      "ЮЛ - 1602", "юл 1602", "ИП-1602", "1602"):
            card = client_card.load_client_card(conn, ls=query)
            if query in ("ИП-1602", "1602"):
                self.assertFalse(card.known, query)
            else:
                self.assertEqual(card.subscriber["name"], "Организация", query)
                self.assertEqual(card.mac, "aa:bb:cc:dd:ee:ff", query)

    def test_ls_is_skipped_when_another_key_is_present(self):
        conn = memory_db()
        add_subscriber(conn, 10, "100200", "По лицевому")
        add_subscriber(conn, 2, "2", "По услуге")
        add_client(conn, customer_id=2, params_id=7, name="услуга")
        card = client_card.load_client_card(conn, ls="100200", params_id=7)
        self.assertIsNone(card.customer_id)
        self.assertEqual(card.client["name"], "услуга")
        self.assertEqual(card.subscriber["name"], "По услуге")

    def test_service_mac_preferred_over_query_mac(self):
        conn = memory_db()
        add_client(conn, customer_id=4, params_id=11, mac="AA:BB:CC:DD:EE:11", ip="10.2.2.2")
        card = client_card.load_client_card(conn, params_id=11, mac="BB:BB:CC:DD:EE:00")
        self.assertEqual(card.mac, "AA:BB:CC:DD:EE:11")
        self.assertEqual(card.ip, "10.2.2.2")


if __name__ == "__main__":
    unittest.main()
