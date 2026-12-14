#!/usr/bin/env python3
"""Слой живости: «в сети объект или нет» — отдельно от сбора данных.

Задача слоя одна: по любому объекту — оборудованию из `devices` и устройствам из `assets` —
сказать, в сети он или нет, и записать это со временем проверки в одну таблицу `liveness`.
Способ проверки берётся из поля `sensor` самого объекта:
  ping — ICMP системным ping (как было в collect.py);
  snmp — дешёвый запрос одного значения по SNMP (для тех, у кого ICMP закрыт, а SNMP читается).

Сборщики сами больше не пингуют: они спрашивают `net_alive_dev()` / `net_alive_asset()`, а тот
берёт свежий ответ из `liveness` и только при устаревшем проверяет заново. Поэтому проверка
живости живёт в одном месте, и любой новый сборщик получает её даром — ему достаточно спросить.

Ничего, кроме живости, слой не опрашивает: обходы портов, MAC-таблиц и терминалов остаются
сборщикам. Это и есть та граница, ради которой слой выделен.

Запуск:
  alive.py --all                  # весь парк и справочник (крон, каждые 2 минуты)
  alive.py --kind devices         # только оборудование
  alive.py --kind assets          # только справочник (камеры, регистраторы)
  alive.py --check 192.168.88.150 # один адрес, для проверки руками
  alive.py --status 20            # что записано сейчас: сводка и не ответившие
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import config  # noqa: E402
config.load_env()
import equip_core as core  # noqa: E402
import assets  # noqa: E402

NET_STALE = 300        # насколько свежим должен быть ответ, чтобы им пользоваться сборщику
PING_WAIT = 2          # сколько ждать ответа на посылку; 1 с под нагрузкой прохода не хватало
PING_COUNT = 3         # три посылки: на .88.69 и .88.190 первая теряется, а SNMP с них читается,
                       # и одиночная потеря пакета не должна выглядеть обрывом (было в collect.py)
SNMP_TIMEOUT = 2.0
CONCURRENCY = 64

DDL = (
    "CREATE TABLE IF NOT EXISTS liveness("
    " kind TEXT NOT NULL,"          # 'device' — оборудование, 'asset' — устройства справочника
    " object_id INTEGER NOT NULL,"
    " alive INTEGER NOT NULL,"      # 1 — в сети, 0 — нет
    " src TEXT,"                    # чем проверяли: ping | snmp
    " checked_at TEXT,"
    " error TEXT,"
    " PRIMARY KEY(kind, object_id))"
)


# ------------------------------------------------------------------ таблица слоя

def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(DDL)
    conn.commit()


def get(conn: sqlite3.Connection, kind: str, object_id: int):
    try:
        return conn.execute("SELECT * FROM liveness WHERE kind=? AND object_id=?",
                            (kind, object_id)).fetchone()
    except sqlite3.OperationalError:
        return None                      # таблицы ещё нет: справочник ни разу не проверяли
    except sqlite3.DatabaseError:
        return None


def state_by_ip(conn: sqlite3.Connection, ip: str, kind: str | None = None):
    """Что слой знает про объект по его адресу: строка liveness или None.

    Нужно тем, у кого на руках только адрес (замер скорости, диагностика), а не строка объекта.
    """
    try:
        if kind:
            return conn.execute(
                "SELECT l.*, COALESCE(d.model, a.name) AS what FROM liveness l"
                " LEFT JOIN devices d ON l.kind='device' AND d.id=l.object_id"
                " LEFT JOIN assets a ON l.kind='asset' AND a.id=l.object_id"
                " WHERE l.kind=? AND COALESCE(d.ip, a.ip)=? LIMIT 1", (kind, ip)).fetchone()
        return conn.execute(
            "SELECT l.*, COALESCE(d.model, a.name) AS what FROM liveness l"
            " LEFT JOIN devices d ON l.kind='device' AND d.id=l.object_id"
            " LEFT JOIN assets a ON l.kind='asset' AND a.id=l.object_id"
            " WHERE COALESCE(d.ip, a.ip)=? ORDER BY l.kind LIMIT 1", (ip,)).fetchone()
    except sqlite3.OperationalError:
        return None


def _age(ts: str | None) -> float:
    if not ts:
        return 1e9
    try:
        return (datetime.now() - datetime.fromisoformat(ts)).total_seconds()
    except ValueError:
        return 1e9


def save(conn: sqlite3.Connection, kind: str, object_id: int, alive: bool,
         src: str, err: str | None) -> None:
    conn.execute(
        "INSERT INTO liveness(kind, object_id, alive, src, checked_at, error) VALUES(?,?,?,?,?,?)"
        " ON CONFLICT(kind, object_id) DO UPDATE SET alive=excluded.alive, src=excluded.src,"
        " checked_at=excluded.checked_at, error=excluded.error",
        (kind, object_id, 1 if alive else 0, src, core.now(), (err or "")[:200] or None),
    )
    conn.commit()


# ------------------------------------------------------------------ проверка

async def ping_confirmed(ip: str) -> bool:
    """ICMP-проба с подтверждением провала.

    Одиночная проба изредка проваливается на живом адресе (потеря посылок, задержка ответа
    под нагрузкой прохода). Поэтому провал перепроверяем: пауза, вторая проба с большим
    ожиданием — и только если молчат обе, считаем адрес неответившим.
    """
    if await core.ping_host(ip, count=PING_COUNT, timeout=PING_WAIT):
        return True
    await asyncio.sleep(PING_WAIT)
    return await core.ping_host(ip, count=PING_COUNT, timeout=PING_WAIT + 1)


async def probe(ip: str, sensor: str | None, community: str = "public",
                version: int = 2) -> tuple[bool, str, str | None]:
    """Проверить один адрес: (в сети, чем проверяли, текст ошибки).

    Устройство без сенсора проверяем пингом: так же, как панель заводит новое оборудование.
    """
    if not ip:
        return False, "нет адреса", "у объекта не заполнен адрес"
    raw = (sensor or "").lower()
    if "ping" in raw or "snmp" not in raw:
        ok = await ping_confirmed(ip)
        return ok, "ping", None if ok else "нет ответа на ping (две пробы)"
    got, err = await core.snmp_get(ip, community, [core.BASE_OIDS["sys_uptime"]], version,
                                   timeout=SNMP_TIMEOUT)
    if not err and got:
        return True, "snmp", None
    # SNMP молчит — это ещё НЕ значит, что объекта нет в сети. Устройство может быть живым, а
    # SNMP не отвечать (пароль доступа, ACL, SNMP выключен): тогда мы обязаны проверить пингом
    # и, если он есть, записать «в сети», оставив причину SNMP в тексте ошибки. Владелец:
    # «если ping есть, но не отвечает по snmp, то это не значит, что устройство не в сети».
    snmp_err = err or "нет ответа на SNMP"
    if await ping_confirmed(ip):
        return True, "snmp→ping", f"SNMP: {snmp_err} (на ping отвечает)"
    return False, "snmp→ping", f"нет ответа на ping; SNMP: {snmp_err}"


async def net_alive(kind: str, object_id: int, ip: str, sensor: str | None = None,
                    community: str = "public", version: int = 2) -> tuple[bool, str | None]:
    """В сети ли объект: свежий ответ из `liveness`, иначе проверяем и записываем.

    Возвращает (в сети, текст ошибки). Сборщикам — вместо собственного пинга.
    """
    conn = core.connect()
    ensure_table(conn)
    row = get(conn, kind, object_id)
    if row is not None and _age(row["checked_at"]) < NET_STALE:
        conn.close()
        return bool(row["alive"]), (None if row["alive"] else (row["error"] or "не в сети"))
    conn.close()
    ok, src, err = await probe(ip, sensor, community, version)
    conn = core.connect()
    save(conn, kind, object_id, ok, src, err)
    conn.close()
    return ok, err


async def net_alive_dev(dev) -> tuple[bool, str | None]:
    """В сети ли оборудование (строка из `devices`)."""
    return await net_alive("device", dev["id"], dev["ip"], dev["sensor"],
                           dev["community"] or "public", dev["snmp_version"] or 2)


async def net_alive_asset(asset) -> tuple[bool, str | None]:
    """В сети ли устройство справочника (строка из `assets`)."""
    return await net_alive("asset", asset["id"], asset["ip"], asset["sensor"])


# ------------------------------------------------------------------ проход по парку

def _objects(conn: sqlite3.Connection, kinds: tuple[str, ...]) -> list[tuple[str, sqlite3.Row]]:
    assets.ensure_assets(conn)
    rows: list[tuple[str, sqlite3.Row]] = []
    if "device" in kinds:
        rows += [("device", r) for r in conn.execute(
            "SELECT id, ip, sensor, community, snmp_version FROM devices"
            " WHERE COALESCE(ip,'') <> '' ORDER BY ip")]
    if "asset" in kinds:
        rows += [("asset", r) for r in conn.execute(
            "SELECT id, ip, sensor FROM assets WHERE COALESCE(ip,'') <> '' ORDER BY ip")]
    return rows


async def run(kinds: tuple[str, ...] = ("device", "asset"), only_ip: str | None = None,
              verbose: bool = True) -> dict:
    """Проверить живость по всему парку (или по одному адресу) и записать результат."""
    conn = core.connect()
    ensure_table(conn)
    objects = _objects(conn, kinds)
    if only_ip:
        objects = [x for x in objects if x[1]["ip"] == only_ip]
    conn.close()
    if not objects:
        return {"total": 0, "alive": 0, "down": 0, "ping": 0, "snmp": 0, "down_list": []}

    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(kind: str, row):
        async with sem:
            community = row["community"] if "community" in row.keys() else "public"
            version = (row["snmp_version"] if "snmp_version" in row.keys() else 2) or 2
            ok, src, err = await probe(row["ip"], row["sensor"], community or "public", version)
            return kind, row["id"], row["ip"], ok, src, err

    results = await asyncio.gather(*(one(k, r) for k, r in objects))

    conn = core.connect()
    ensure_table(conn)
    ts = core.now()
    for kind, object_id, _ip, ok, src, err in results:
        conn.execute(
            "INSERT INTO liveness(kind, object_id, alive, src, checked_at, error) VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(kind, object_id) DO UPDATE SET alive=excluded.alive, src=excluded.src,"
            " checked_at=excluded.checked_at, error=excluded.error",
            (kind, object_id, 1 if ok else 0, src, ts, (err or "")[:200] or None),
        )
    # Справочник устройств (камеры, регистраторы) показывает своё состояние из
    # assets.ping_ok / ping_at — пишем и туда, чтобы у панели не было второго, отдельного
    # цикла проверки: раньше его вёл poll_worker.py своим темпом (раз в 5 минут).
    asset_rows = [(1 if ok else 0, ts, object_id)
                  for kind, object_id, _ip, ok, _src, _err in results if kind == "asset"]
    if asset_rows:
        conn.executemany("UPDATE assets SET ping_ok=?, ping_at=? WHERE id=?", asset_rows)
        conn.commit()
    conn.close()

    down = [(kind, ip, err) for kind, _id, ip, ok, _src, err in results if not ok]
    stats = {
        "total": len(results),
        "alive": sum(1 for r in results if r[3]),
        "down": len(down),
        "ping": sum(1 for r in results if r[4] == "ping"),
        "snmp": sum(1 for r in results if r[4] == "snmp"),
        "down_list": down,
    }
    if verbose:
        print(f"  живость: проверено {stats['total']}, в сети {stats['alive']}, "
              f"не в сети {stats['down']} (пингом {stats['ping']}, SNMP {stats['snmp']})")
        for kind, ip, err in down[:12]:
            print(f"    не в сети: {ip:16s} {'оборудование' if kind == 'device' else 'устройство'}"
                  f" — {err}")
        if len(down) > 12:
            print(f"    ... и ещё {len(down) - 12}")
    return stats


def show_status(limit: int = 20) -> int:
    """Что записано в слое сейчас: сводка и те, кто не отвечает."""
    conn = core.connect()
    ensure_table(conn)
    total = conn.execute("SELECT COUNT(*) FROM liveness").fetchone()[0]
    if not total:
        print("слой живости ещё не заполнен: запустите alive.py --all")
        return 1
    print("── состояние слоя живости:")
    for r in conn.execute("SELECT kind, alive, src, COUNT(*) n, MAX(checked_at) fresh"
                          " FROM liveness GROUP BY kind, alive, src ORDER BY kind, alive DESC"):
        print(f"   {r['kind']:7s} {'в сети' if r['alive'] else 'НЕ в сети':9s} {r['src'] or '—':5s}"
              f" {r['n']:4d}   последняя проверка {r['fresh']}")
    down = conn.execute("SELECT l.*, COALESCE(d.ip, a.ip) ip, d.model, a.name"
                        " FROM liveness l"
                        " LEFT JOIN devices d ON l.kind='device' AND d.id=l.object_id"
                        " LEFT JOIN assets  a ON l.kind='asset'  AND a.id=l.object_id"
                        " WHERE l.alive=0 ORDER BY l.checked_at DESC LIMIT ?", (limit,)).fetchall()
    if down:
        print("── не отвечают:")
        for r in down:
            what = r["model"] or r["name"] or "без названия"
            print(f"   {r['ip']:16s} {what[:34]:34s} {r['src'] or '—':5s} с {r['checked_at']}"
                  f" — {r['error'] or 'нет ответа'}")
    conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Слой живости: в сети объект или нет")
    ap.add_argument("--all", action="store_true", help="оборудование и устройства справочника")
    ap.add_argument("--kind", choices=["devices", "assets"], help="только одна часть")
    ap.add_argument("--check", help="один адрес, для проверки руками")
    ap.add_argument("--status", type=int, nargs="?", const=20, help="показать записанное сейчас")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    core.init_db()
    if args.status is not None:
        return show_status(args.status)

    kinds: tuple[str, ...] = ("device", "asset")
    if args.kind == "devices":
        kinds = ("device",)
    elif args.kind == "assets":
        kinds = ("asset",)
    if not (args.all or args.kind or args.check):
        ap.print_help()
        return 2

    started = datetime.now()
    stats = asyncio.run(run(kinds, only_ip=args.check, verbose=not args.quiet))
    spent = (datetime.now() - started).total_seconds()
    if not args.quiet:
        print(f"  время прохода: {spent:.1f} с")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
