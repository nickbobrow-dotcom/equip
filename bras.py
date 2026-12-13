#!/usr/bin/env python3
"""Диагностика абонента через BRAS (MikroTik) по API.

Зачем: часть абонентов видна в базе оборудования только на магистрали, а с магистралей мы
MAC-адреса не храним. Тогда точку подключения подсказывает BRAS: DHCP-аренда по MAC, ping,
ARP-запись и, при необходимости, замер скорости.

Правила:
  * данные BRAS не сохраняются ни в базу, ни в файлы — только показываются в момент диагностики;
  * пароль читается из файла (secret_file в таблице bras), в базу и логи не попадает;
  * ничего, кроме чтения и ping/замера по прямому запросу, на BRAS не выполняется.

Протокол RouterOS API: предложение = набор слов, каждое слово с префиксом длины.
"""
from __future__ import annotations

import socket
import sqlite3
import struct
import sys

import config
config.load_env()

DB = config.db_path()

# Диагностика ограничена по объёму: больше 50 строк в ответе обычно не нужно
ROW_LIMIT = 50


class RosError(RuntimeError):
    """BRAS ответил ошибкой (!trap) или связь оборвалась."""


def _encode_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    if n < 0x4000:
        return struct.pack(">H", n | 0x8000)
    if n < 0x200000:
        return struct.pack(">I", n | 0xC00000)[1:]
    return struct.pack(">I", n | 0xE0000000)


def _decode_word(raw: bytes) -> str:
    """Слова RouterOS API: имена интерфейсов приходят в cp1251, остальное — utf-8.

    Без этой развилки имя русскоязычного интерфейса превращается в «???????»,
    и ARP-ping (`interface=<имя>`) не запускается: «input does not match any value».
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251", "replace")


def _encode_word(w: str) -> bytes:
    """Ответная сторона той же медали: кириллицу этот RouterOS ждёт в cp1251.

    Если имя интерфейса отправить в utf-8, в ответ на ARP-ping приходит
    «input does not match any value of interface». Латиницу не трогаем.
    """
    try:
        w.encode("ascii")
        return w.encode("utf-8")
    except UnicodeEncodeError:
        try:
            return w.encode("cp1251")
        except UnicodeEncodeError:
            return w.encode("utf-8")


class RosApi:
    """Минимальный клиент RouterOS API: только то, что нужно для диагностики."""

    def __init__(self, host: str, user: str, password: str, port: int = 8728, timeout: float = 10.0):
        self.host, self.user, self.password, self.port = host, user, password, port
        self.timeout = timeout
        self.sock: socket.socket | None = None

    # --- служебное ---------------------------------------------------------
    def _read_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise RosError("BRAS закрыл соединение")
            buf += chunk
        return buf

    def _read_len(self) -> int:
        b0 = self._read_exact(1)[0]
        if b0 < 0x80:
            return b0
        if b0 < 0xC0:
            return ((b0 & 0x3F) << 8) + self._read_exact(1)[0]
        if b0 < 0xE0:
            return ((b0 & 0x1F) << 16) + int.from_bytes(self._read_exact(2), "big")
        return int.from_bytes(self._read_exact(4), "big") & 0x0FFFFFFF

    def _read_sentence(self) -> list[str]:
        words = []
        while True:
            n = self._read_len()
            if n == 0:
                return words
            words.append(_decode_word(self._read_exact(n)))

    def _write(self, words: list[str]) -> None:
        out = b""
        for w in words:
            raw = _encode_word(w)
            out += _encode_len(len(raw)) + raw
        out += b"\x00"
        self.sock.sendall(out)

    # --- соединение --------------------------------------------------------
    def connect(self) -> None:
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)
        self._write(["/login", f"=name={self.user}", f"=password={self.password}"])
        res = self._read_sentence()
        if res and res[0] == "!trap":
            raise RosError("BRAS не принял логин: " + "; ".join(res[1:]))

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def __enter__(self) -> "RosApi":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- выполняемые команды ----------------------------------------------
    def talk(self, words: list[str]) -> list[dict]:
        """Отправить команду и собрать строки ответа (без !done/!re)."""
        self._write(words)
        rows: list[dict] = []
        while True:
            sent = self._read_sentence()
            if not sent:
                continue
            if sent[0] == "!re":
                row: dict[str, str] = {}
                for w in sent[1:]:
                    if w.startswith("="):
                        k, _, v = w[1:].partition("=")
                        row[k] = v
                rows.append(row)
            elif sent[0] == "!trap":
                raise RosError("; ".join(sent[1:]) or "команда отклонена")
            elif sent[0] == "!done":
                return rows
            # !fatal и прочее — просто ждём !done

    # --- конкретные задачи диагностики ------------------------------------
    def identity(self) -> dict:
        rows = self.talk(["/system/identity/print", "=.proplist=name"])
        res = self.talk(["/system/resource/print",
                         "=.proplist=version,board-name,uptime,cpu-load,free-memory"])
        out = dict(res[0]) if res else {}
        if rows:
            out["identity"] = rows[0].get("name", "")
        return out

    def leases(self, mac: str | None = None, ip: str | None = None) -> list[dict]:
        """Активные DHCP-аренды: по MAC или по адресу."""
        words = ["/ip/dhcp-server/lease/print",
                 "=.proplist=address,mac-address,host-name,status,server,comment,last-seen,expires-after,active-address,active-mac-address,blocked,disabled"]
        if mac:
            words.append(f"?mac-address={mac.upper()}")
        if ip:
            words.append(f"?address={ip}")
        return self.talk(words)[:ROW_LIMIT]

    def arp(self, ip: str) -> list[dict]:
        return self.talk(["/ip/arp/print",
                          "?address=" + ip,
                          "=.proplist=address,mac-address,interface,comment,dynamic,invalid,complete"])[:20]

    def ping(self, ip: str, count: int = 4, arp: bool = False, interface: str = "") -> dict:
        """/ping возвращает строки хода проверки; берём последнюю как итог.

        arp=True — ARP-ping: RouterOS проверяет ответ на ARP-запрос вместо ICMP. Так видно
        абонента, у которого на роутере закрыт ICMP (обычная история у Keenetic). Для ARP-ping
        RouterOS требует интерфейс — берём тот, где адрес виден (обычно супер-VLAN сервера).
        """
        words = ["/ping", f"=address={ip}", f"=count={count}"]
        if arp:
            words.append("=arp-ping=yes")
            if interface:
                words.append(f"=interface={interface}")
        rows = self.talk(words)
        summary: dict = {"address": ip, "count": count, "raw": rows[-1] if rows else {}}
        last = rows[-1] if rows else {}
        for k in ("sent", "received", "packet-loss", "min-rtt", "avg-rtt", "max-rtt", "status"):
            if k in last:
                summary[k] = last[k]
        summary["ok"] = str(last.get("received", "0")).strip() not in ("0", "")
        summary["arp"] = arp
        # Строки для показа «как настоящий пинг»: seq, время, статус, MAC (у ARP-ping host = MAC).
        summary["lines"] = [
            {"seq": r.get("seq", ""), "host": r.get("host", ""), "time": r.get("time", ""),
             "status": r.get("status", ""), "ttl": r.get("ttl", ""), "size": r.get("size", "")}
            for r in rows[-40:]]
        return summary

    def iface_for_ip(self, ip: str) -> dict:
        """Где адрес виден на BRAS: интерфейс, MAC, отвечает ли по ARP.

        Для IPoE это и есть «сессия»: аренда DHCP + живая ARP-запись. Конфигурацию не трогаем.
        """
        rows = self.arp(ip)
        if not rows:
            return {"interface": "", "mac": "", "complete": False}
        r = rows[0]
        return {"interface": r.get("interface", ""), "mac": (r.get("mac-address") or "").upper(),
                "complete": str(r.get("complete", "")).lower() == "true"}

    def torch(self, ip: str, interface: str = "", seconds: int = 2, direction: str = "src") -> dict:
        """Текущая скорость абонента по данным BRAS. Только чтение: конфигурация не меняется.

        /tool/torch отдаёт две секции: 1 — итог за время наблюдения, 2 — за последний интервал.
        Берём вторую, а если она пустая — первую: она показывает среднее за наблюдение.
        Направление задаётся фильтром: «src» — трафик от абонента, «dst» — к абоненту.
        """
        addr_key = "dst-address" if direction == "dst" else "src-address"
        words = ["/tool/torch", f"={addr_key}={ip}", f"=duration={max(1, seconds)}"]
        if interface:
            words.append(f"=interface={interface}")
        rows = self.talk(words)
        last: dict = {}
        total: dict = {}
        for r in rows:
            sec = str(r.get(".section", ""))
            if sec == "2":
                last = r
            elif sec == "1":
                total = r

        def bits(d: dict, key: str) -> int:
            try:
                return int(str(d.get(key, "0")).strip() or 0)
            except ValueError:
                return 0
        # Пустая вторая секция — обычное дело на тихом канале: тогда берём среднее за наблюдение.
        use = last if (bits(last, "rx") or bits(last, "tx")) else total
        return {"ip": ip, "seconds": seconds, "interface": interface, "direction": direction,
                "rx_bps": bits(use, "rx"), "tx_bps": bits(use, "tx"),
                "rows": len(rows), "empty": not rows}

    def bandwidth(self, ip: str, seconds: int = 5, user: str = "", password: str = "") -> dict:
        """Замер скорости до абонента. Нагружает линию абонента — только по прямому запросу.

        Замер идёт от BRAS к bandwidth-server на стороне абонента (MikroTik с включённым
        /tool/bandwidth-server). Если на том конце включена проверка логина, нужны user/password
        от него — в базе они не хранятся, оператор вводит их в форме.
        """
        words = ["/tool/bandwidth-test", f"=address={ip}", f"=duration={seconds}", "=direction=both"]
        if user:
            words.append(f"=user={user}")
        if password:
            words.append(f"=password={password}")
        rows = self.talk(words)
        last = rows[-1] if rows else {}
        return {"address": ip, "seconds": seconds,
                "status": last.get("status", ""),
                "rx": last.get("rx-current", ""), "tx": last.get("tx-current", ""),
                "rx_avg": last.get("rx-total-average", ""), "tx_avg": last.get("tx-total-average", ""),
                "lost": last.get("lost-packets", ""), "rows": len(rows)}


# Состояния аренды DHCP — словарь из старого биллинга (`class/class.routeros.php`, массив
# $dhcp_status) и его страница «DHCP-аренда». RouterOS отдаёт status машинным словом, оператору
# нужно человеческое: «арендован» — адрес выдан и держится, «ожидание» — адрес за MAC закреплён,
# но абонент его сейчас не держит (именно этот случай выглядит как «аренда не продлена»).
DHCP_STATUS = {
    "bound": "арендован",
    "busy": "занят",
    "offered": "не подтвердил аренду",
    "waiting": "ожидание",
    "expired": "истёк",
    "released": "освобождён",
}


def lease_view(row: dict) -> dict:
    """Одна аренда DHCP в терминах оператора (как показывал старый биллинг, `online_user.php`).

    Из старого биллинга взяты и поля, и их смысл: `address` — адрес, закреплённый за MAC,
    `active-address` — адрес, который абонент занял сейчас, `expires-after` — «аренда истекает
    через», `last-seen` — «аренда последняя» (когда последний раз видели; это НЕ «продлена»),
    `status` — отдельным словом. Продлена аренда только тогда, когда status=bound и BRAS отдал
    срок: у «ожидания» срока нет, и подпись «продлена» была бы неправдой.
    """
    st = str(row.get("status", "")).strip().lower()
    expires = str(row.get("expires-after", "") or "").strip()
    return {
        "status": st,
        "status_text": DHCP_STATUS.get(st, row.get("status", "") or ""),
        "renewed": st == "bound" and bool(expires),
        "expires_after": expires,
        "last_seen": str(row.get("last-seen", "") or "").strip(),
        "address": str(row.get("address", "") or "").strip(),
        "active_address": str(row.get("active-address", "") or "").strip(),
        "mac": str(row.get("mac-address", "") or "").strip().upper(),
        "active_mac": str(row.get("active-mac-address", "") or "").strip().upper(),
        "host_name": str(row.get("host-name", "") or "").strip(),
        "dynamic": str(row.get("dynamic", "")).lower() == "true",
        "blocked": str(row.get("blocked", "")).lower() == "true",
        "disabled": str(row.get("disabled", "")).lower() == "true",
        "comment": str(row.get("comment", "") or "").strip(),
        "ip": str(row.get("active-address", "") or row.get("address", "") or "").strip(),
    }


def nets_list(rec) -> list:
    """Сети абонентов этого BRAS из поля nets («10.20.0.0/18, 10.30.0.0/18») → список подсетей."""
    import ipaddress
    out = []
    for part in (rec["nets"] or "").replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return out


def bras_serves(rec, ip: str) -> bool:
    """Обслуживает ли этот BRAS указанный адрес абонента."""
    import ipaddress
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    return any(addr in net for net in nets_list(rec))


def bras_record(conn: sqlite3.Connection, ip: str | None = None) -> sqlite3.Row | None:
    """Запись BRAS: если известен адрес абонента — тот, в чьих сетях этот адрес."""
    rows = conn.execute("SELECT * FROM bras WHERE enabled=1 AND host IS NOT NULL AND host<>'' "
                        "ORDER BY id").fetchall()
    if ip:
        for r in rows:
            if bras_serves(r, ip):
                return r
    return rows[0] if rows else None


def read_password(rec) -> str:
    path = (rec["secret_file"] or "").strip()
    if not path:
        raise RosError("для BRAS не указан файл с паролем")
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def open_bras(conn: sqlite3.Connection | None = None, ip: str | None = None) -> "RosApi":
    """Подключение к BRAS. Если известен адрес абонента — берём тот BRAS, чьи сети его покрывают."""
    own = conn is None
    conn = conn or sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rec = bras_record(conn, ip)
    if not rec:
        if own:
            conn.close()
        raise RosError("BRAS не заведён в справочнике")
    api = RosApi(rec["host"], rec["login"] or "", read_password(rec),
                 port=int(rec["api_port"] or 8728), timeout=10.0)
    if own:
        conn.close()
    return api


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Проверка связи с BRAS и разовая диагностика")
    ap.add_argument("--check", action="store_true", help="только вход и опознание")
    ap.add_argument("--mac", help="найти абонента по MAC (DHCP-аренда)")
    ap.add_argument("--ip", help="адрес для ping / ARP / аренды")
    ap.add_argument("--ping", action="store_true", help="ping")
    ap.add_argument("--arp", action="store_true", help="ARP-запись по адресу")
    ap.add_argument("--speed", type=int, metavar="СЕК", help="замер скорости (нагружает линию)")
    args = ap.parse_args()

    try:
        with open_bras() as api:
            info = api.identity()
            print(f"BRAS: {info.get('identity', '?')} — {info.get('board-name', '?')}, "
                  f"RouterOS {info.get('version', '?')}, uptime {info.get('uptime', '?')}")
            if args.check:
                return 0
            if args.mac:
                rows = api.leases(mac=args.mac)
                print(f"DHCP-аренд по MAC {args.mac}: {len(rows)}")
                for r in rows:
                    print(f"   адрес {r.get('address','?')}  состояние {r.get('status','?')}  "
                          f"имя {r.get('host-name','')}  mac {r.get('mac-address','')}  "
                          f"сервер {r.get('server','')}  коммент {r.get('comment','')}")
            if args.ip:
                rows = api.leases(ip=args.ip)
                print(f"DHCP-аренд по адресу {args.ip}: {len(rows)}")
                for r in rows:
                    print(f"   mac {r.get('mac-address','?')}  состояние {r.get('status','?')}  "
                          f"имя {r.get('host-name','')}  коммент {r.get('comment','')}")
            if args.arp and args.ip:
                for r in api.arp(args.ip):
                    print(f"ARP: {r.get('address','?')} → {r.get('mac-address','—')} "
                          f"через {r.get('interface','?')} динамический={r.get('dynamic','')}")
            if args.ping and args.ip:
                p = api.ping(args.ip)
                print(f"ping {args.ip}: отправлено {p.get('sent','?')}, получено {p.get('received','?')}, "
                      f"потери {p.get('packet-loss','?')}, среднее {p.get('avg-rtt','?')}")
            if args.speed and args.ip:
                b = api.bandwidth(args.ip, args.speed)
                print(f"замер {args.ip} за {args.speed}с: состояние {b['status'] or '—'}, "
                      f"от BRAS {b['tx'] or 0}, к BRAS {b['rx'] or 0}, потери {b['lost'] or 0}")
    except (RosError, OSError) as e:
        print(f"не получилось: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
