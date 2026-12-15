"""Кто открыт в карточке абонента: услуга, справочник, MAC и IP.

Только sqlite. Сеть и HTML сюда не входят — страницу собирает web/app.py.
Соединение должно отдавать sqlite3.Row (так открывает панель).
"""
from __future__ import annotations

import sqlite3


class ClientCard:
    def __init__(self, client: sqlite3.Row | None, subscriber: sqlite3.Row | None,
                 customer_id: int | None, mac: str, ip: str) -> None:
        self.client = client
        self.subscriber = subscriber
        self.customer_id = customer_id
        self.mac = mac
        self.ip = ip

    @property
    def known(self) -> bool:
        """Есть кого показать: услуга, справочник, MAC или IP."""
        return bool(self.client or self.subscriber or self.mac or self.ip)


def load_client_card(conn: sqlite3.Connection, params_id: int | None = None,
                     account_id: int | None = None, customer_id: int | None = None,
                     ls: str | None = None, mac: str | None = None) -> ClientCard:
    """Найти услугу и справочник так же, как карточка делала это до выноса.

    Лицевой счёт ищется в справочнике, и только если других ключей нет.
    customer_id и account_id — разные номера: сравнивать их между собой нельзя,
    иначе карточка открывает соседнюю услугу.
    Первый непустой id (аргумент, затем customer_id услуги) — единственная
    прямая попытка прочитать справочник, даже если строки нет. Дальше справочник
    ищется по MAC услуги.
    """
    if ls and not (params_id or account_id or customer_id or mac):
        row = conn.execute(
            "SELECT customer_id FROM subscribers WHERE UPPER(ls)=UPPER(?)", (str(ls).strip(),)).fetchone()
        if row:
            customer_id = row["customer_id"]
    client = None
    if params_id:
        client = conn.execute(
            "SELECT * FROM clients WHERE params_id=?", (params_id,)).fetchone()
    if client is None and account_id:
        client = conn.execute(
            "SELECT * FROM clients WHERE account_id=? LIMIT 1", (account_id,)).fetchone()
    if client is None and customer_id:
        client = conn.execute(
            "SELECT * FROM clients WHERE customer_id=? LIMIT 1", (customer_id,)).fetchone()
    if client is None and mac:
        client = conn.execute(
            "SELECT * FROM clients WHERE UPPER(mac)=UPPER(?) LIMIT 1", (mac,)).fetchone()

    sub = None
    for cid in (customer_id, client["customer_id"] if client else None):
        if cid:
            sub = conn.execute(
                "SELECT * FROM subscribers WHERE customer_id=?", (cid,)).fetchone()
            break
    if sub is None and client is not None and client["mac"]:
        sub = conn.execute(
            """SELECT s.* FROM subscribers s
               JOIN clients c ON c.customer_id = s.customer_id
               WHERE UPPER(c.mac) = UPPER(?) LIMIT 1""",
            (client["mac"],)).fetchone()

    use_mac = (client["mac"] if client and client["mac"] else mac) or ""
    use_ip = (client["ip"] if client else "") or ""
    return ClientCard(client, sub, customer_id, use_mac, use_ip)
