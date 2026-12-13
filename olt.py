#!/usr/bin/env python3
"""Сбор PON-данных с OLT: список ONU (MAC + состояние) и MAC-и клиентских устройств.

У OLT обычная 802.1D/802.1Q FDB пустая — MAC-и ONU и клиентских устройств лежат в
вендорском дереве. Работаем по профилям OLT_PROFILES (взяты из старого биллинга),
профиль подбирается автоматически и запоминается в device_oid — то есть OID живут
в базе, а не «зашиты» в код сбора.

  olt.py --ip 192.168.88.244     # один OLT
  olt.py --all                   # все устройства с профилем olt
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
config.load_env()
import equip_core as core  # noqa: E402
import alive  # noqa: E402  — слой живости: «в сети или нет» спрашиваем у него



# Семейства, у которых таблица медных портов отдаётся вразнобой (обход обрывается):
# ключ терминала — прямо в индексе строки, поэтому строки можно спросить по именам.
SWEEP_COPPER = {"cdata_fd1xxx", "cdata_fd16xxs"}


async def sweep_copper(ip: str, community: str, root: str, onus: dict) -> tuple[dict, str | None]:
    """Спрашивает состояние медного порта по каждому терминалу отдельно (OID по имени)."""
    oids = [f"{root}.{idx}.0.1" for idx in onus]
    data = await core.snmp_get_many(ip, community, oids, chunk=25)
    out = {}
    for oid, val in data.items():
        key = core._oid_ints(oid)[-3] if len(core._oid_ints(oid)) >= 3 else None
        if key is None:
            continue
        txt = str(val).strip()
        if txt:
            out[key] = txt
    return out, None


async def detect_profile(dev) -> dict | None:
    """Первый вендорский профиль, у которого нашлись ONU. Сохранённый пробуем первым.

    Профиль, выбранный в карточке руками (devices.pon_profile), имеет приоритет: он заведён
    ровно для тех случаев, когда автоопределение ошибается, и опрос не должен его затирать.
    """
    community = dev["community"] or "public"
    version = dev["snmp_version"] or 2
    # Профиль PON выбирается так: код профиля устройства (единый профиль — для OLT это и есть
    # PON-профиль), затем кэш devices.pon_profile, и только потом проба таблиц ONU.
    cand = (dev["profile_code"] if "profile_code" in dev.keys() else "") or \
           (dev["pon_profile"] if "pon_profile" in dev.keys() else "") or ""
    if cand in core.OLT_PROFILES:
        return {"code": cand, **core.OLT_PROFILES[cand]}
    conn = core.connect()
    row = conn.execute(
        "SELECT oid FROM device_oid WHERE device_id=? AND key='olt_profile'", (dev["id"],)).fetchone()
    conn.close()
    order = list(core.OLT_TRY_ORDER)
    if row and row["oid"] in order:
        order.remove(row["oid"])
        order.insert(0, row["oid"])
    for code in order:
        prof = core.OLT_PROFILES[code]
        rows, _ = await core.snmp_table(dev["ip"], community, prof["onu_mac"], version,
                                       timeout=4, retries=1, max_rows=3000)
        if rows and core.parse_onu_macs(rows):
            return {"code": code, **prof}
    return None


def save_profile(conn, device_id: int, prof: dict) -> None:
    for key in ("onu_mac", "onu_status", "fdb", "port_status", "port_descr", "fdb_format"):
        if prof.get(key):
            conn.execute(
                """INSERT INTO device_oid(device_id, key, oid) VALUES(?,?,?)
                   ON CONFLICT(device_id, key) DO UPDATE SET oid=excluded.oid""",
                (device_id, key, str(prof[key])))
    conn.execute(
        """INSERT INTO device_oid(device_id, key, oid) VALUES(?,?,?)
           ON CONFLICT(device_id, key) DO UPDATE SET oid=excluded.oid""",
        (device_id, "olt_profile", prof["code"]))


async def collect(dev, conn_lock, stats, verbose: bool = True) -> bool:
    ip = dev["ip"]
    community = dev["community"] or "public"
    version = dev["snmp_version"] or 2
    # Живость — у слоя живости (alive.py), как и в collect.py: он уже проверял этот адрес своим
    # проходом, и если сети нет, тяжёлый обход OLT не запускаем.
    alive_ok, alive_err = await alive.net_alive_dev(dev)
    if not alive_ok:
        if verbose:
            print(f"  {ip:16s} НЕТ ОТВЕТА: {alive_err or 'не в сети'} — обход SNMP пропущен")
        return False
    prof = await detect_profile(dev)
    if not prof:
        if verbose:
            print(f"  {ip:16s} OLT: профиль не подошёл (ONU не найдены ни по одному вендору)")
        return False

    onu_rows, onu_err = await core.snmp_table(ip, community, prof["onu_mac"], version,
                                             timeout=4, max_rows=20000)
    places_zte: dict[int, tuple] = {}
    aliases_zte: dict[int, str] = {}
    if prof["code"] == "zte_c320":
        # У ZTE этот столбец — серийник (8 байт), а не MAC, и индекс — пара «порт, номер ONU».
        # Берём серийник и алиас «ONU-<порт>:<номер>», ключ — единый для всего сервиса.
        zte = core.parse_zte_onus(onu_rows)
        alias_rows, _ = await core.snmp_table(ip, community,
                                              "1.3.6.1.4.1.3902.1012.3.28.1.1.2", version,
                                              timeout=4, max_rows=20000)
        aliases = core.parse_zte_aliases(alias_rows)
        onus = {k: "" for k in zte}              # MAC у ZTE не отдаётся — не выдумываем его
        serials = {k: v.get("serial", "") for k, v in zte.items()}
        aliases_zte = {k: aliases.get(k, "") for k in zte}
    elif prof["code"] == "cdata_fd1108s":
        # Индекс ONU здесь из четырёх чисел (столбец, слот, порт, номер ONU): берём
        # порт и номер, иначе терминалы всех портов схлопываются в один список.
        onus = core.parse_fd1108s_column(onu_rows, "mac")
        serials = {}
    else:
        onus = core.parse_onu_macs(onu_rows)
        serials = core.parse_onu_serials(onu_rows)
    statuses = {}
    if prof.get("onu_status"):
        st_rows, _ = await core.snmp_table(ip, community, prof["onu_status"], version, timeout=4, max_rows=20000)
        if prof["code"] == "zte_c320":
            statuses = core.parse_zte_status(st_rows)
        elif prof["code"] == "cdata_fd1108s":
            statuses = core.parse_fd1108s_column(st_rows, "int")
        else:
            statuses = core.parse_onu_status(st_rows)
    fdb_rows, fdb_err = await core.snmp_table(ip, community, prof["fdb"], version,
                                              timeout=6, max_rows=40000)
    fmt = prof.get("fdb_format", "cdata")
    port_map_rows = None
    if fmt == "fd1108s":
        # Какая ONU стоит за каждой записью таблицы MAC — в отдельной таблице.
        port_map_rows, _ = await core.snmp_table(ip, community, core.CDATA_FD1108S_PORT_MAP,
                                                 version, timeout=6, max_rows=20000)
    fdb = core.parse_olt_fdb(fdb_rows, fmt, port_map_rows)

    # Дополнительные поля ONU: расстояние, аптайм, оптика, состояние медного порта.
    # OID зависят от модели OLT; для ZTE и BDCOM их нет — таблицы остаются пустыми.
    extra = core.ONU_EXTRA.get(prof["code"], {})
    edata: dict[str, dict] = {}
    for field, oid in extra.items():
        rows, _ = await core.snmp_table(ip, community, oid, version, timeout=4, max_rows=20000)
        if not rows:
            continue
        if prof["code"] == "zte_c320":
            # У ZTE индекс — пара «PON-порт, номер ONU», поэтому обычный разбор не подходит.
            edata[field] = core.parse_zte_numbers(rows)
        elif field.startswith("copper_"):
            # Медных портов у терминала бывает несколько, и индекс у семейств разный:
            # у FD1108S он заканчивается номером UNI-порта (см. core.parse_uni_port_values).
            edata[field] = core.parse_uni_port_values(
                rows, set(onus), fd1108s=(prof["code"] == "cdata_fd1108s"))
            if (not edata[field] or len(edata[field]) < len(onus) // 4) and prof["code"] in SWEEP_COPPER:
                # Обход вернул заметно меньше строк, чем есть терминалов: этот агент отдаёт
                # таблицу не по порядку, и обход обрывается. Спрашиваем строки по именам
                # (индекс тут — «номер терминала, 0, 1»).
                extra, err2 = await sweep_copper(ip, community, oid, onus)
                if extra:
                    edata[field].update(extra)
        elif prof["code"] == "cdata_fd1108s":
            # Индекс FD1108S: (слот, порт, номер ONU) — ключ «порт*1000 + номер».
            edata[field] = core.parse_fd1108s_column(
                rows, "str" if field.startswith("last_down") else "int")
        else:
            edata[field] = core.onu_extra_values(rows)

    # Место ONU на OLT: имя PON-порта и номер терминала на нём. Без этого один и тот же ONU
    # показывался дважды — как порт pon0/0/1:2 и как служебный индекс 16780550. Имена берём
    # прямо у устройства, а не из таблицы ports: порты у OLT больше не собираются (решение
    # владельца, 14.10.2026), а у C-Data 12xx вендорская таблица портов отдаёт их за 0,2 с.
    # У 16xx и ZTE имя PON-порта считает core.onu_place по индексу ONU («gpon 0/0/N»,
    # «gpon_1/x/y»); у FD1108S вендорского имени нет — там останется номер порта.
    phys_ports: list[tuple[int, str]] = []
    if prof.get("port_descr"):
        _p_rows, _ = await core.snmp_table(ip, community, prof["port_descr"], version,
                                           timeout=6, retries=1)
        phys_ports = [(int(i), str(n)) for i, n in core.parse_table(_p_rows).items()]

    ts = core.now()
    async with conn_lock:
        conn = core.connect()
        save_profile(conn, dev["id"], prof)
        # Место ONU считает общий разбор (core.onu_place): он знает и про C-Data, и про ZTE.
        # Если формула индекса неизвестна (BDCOM), смотрим имя интерфейса терминала:
        # «EPON0/1:8» — это PON-порт EPON0/1, терминал 8.
        places = {idx: core.onu_place(idx, prof["code"], phys_ports) for idx in onus}
        if any(not p[0] for p in places.values()):
            ifs, _ = await core.snmp_table(ip, community, "1.3.6.1.2.1.2.2.1.2", version,
                                           timeout=4, max_rows=20000)
            iface_names = {core._oid_ints(o)[-1]: str(v).strip() for o, v in ifs if o}
            for idx, place in list(places.items()):
                if place[0]:
                    continue
                nm = iface_names.get(idx, "")
                if ":" not in nm:
                    continue
                port_name, _, num = nm.rpartition(":")
                if num.strip().isdigit():
                    places[idx] = (port_name.strip(), int(num))
        for idx, mac in onus.items():
            conn.execute(
                """INSERT INTO onus(device_id, onu_index, onu_mac, serial, status, first_seen, last_seen,
                                    pon_port, onu_no)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(device_id, onu_index) DO UPDATE SET
                     onu_mac=excluded.onu_mac, serial=excluded.serial,
                     status=COALESCE(excluded.status, onus.status), last_seen=excluded.last_seen,
                     pon_port=excluded.pon_port, onu_no=excluded.onu_no""",
                (dev["id"], idx, (mac or None), serials.get(idx) or aliases_zte.get(idx),
                 statuses.get(idx), ts, ts,
                 places.get(idx, (None, None))[0], places.get(idx, (None, None))[1]))
        # Терминалы, которых в этом опросе не было, убираем: у ZTE после перехода на правильный
        # разбор оставались строки со старым «плоским» номером и мусорным MAC из серийника.
        # Но только если таблицу терминалов в этот раз прочитали: при разовом таймауте SNMP
        # список пустой, и уборка стирала все ONU устройства до следующего прохода.
        if onus:
            conn.execute("DELETE FROM onus WHERE device_id=? AND last_seen < ?", (dev["id"], ts))
        old = {r["mac"]: r["if_index"] for r in
               conn.execute("SELECT mac, if_index FROM mac_seen WHERE device_id=?", (dev["id"],))}
        moved = 0
        # На OLT часть адресов приходит с индексом физического порта (например xge 0/0/1) —
        # если такой порт помечен магистралью, абонентские MAC оттуда не храним (как и в collect.py).
        up_ports = {r["if_index"] for r in conn.execute(
            "SELECT if_index FROM ports WHERE device_id=? AND usage='uplink'", (dev["id"],))}
        up_ports |= set(core.parse_alias_ports(dev["uplink"])) if "uplink" in dev.keys() else set()
        # Терминалы-магистрали (`devices.onu_uplink`, «5:41»): адреса не храним,
        # как с магистральных портов.
        up_onus = core.onu_uplink_indexes(conn, dev["id"])
        # У части OLT (например BDCOM P3310B) таблица MAC не знает, за каким терминалом
        # адрес: все абонентские адреса показаны на одном порту, обычно на магистрали.
        # Зато MAC самого терминала в этой таблице есть — по нему и находим место.
        onu_by_mac = {str(m).upper(): i for i, m in onus.items() if m}
        kept = 0
        for mac, (onu_idx, vlan) in fdb.items():
            mapped = onu_by_mac.get(mac.upper())
            if mapped is not None:
                onu_idx = mapped
            elif onu_idx in up_ports:
                kept += 1
                continue
            if onu_idx in up_onus:            # терминал-магистраль: адреса не храним
                kept += 1
                continue
            # «ONU 0 -> 47» — это не переезд абонента, а первое определение терминала (у части
            # OLT в таблице MAC номер терминала не приходит, и он ищется по MAC самого ONU).
            # Настоящий переезд — когда терминал был известен и раньше.
            if mac in old and old[mac] != onu_idx and old[mac] and onu_idx:
                moved += 1
                conn.execute(
                    """INSERT INTO events(ts, kind, device_id, if_index, mac, detail)
                       VALUES(?, 'mac_moved',?,?,?,?)""",
                    (core.now(), dev["id"], onu_idx, mac, f"ONU {old[mac]} -> {onu_idx}"))
            conn.execute(
                """INSERT INTO mac_seen(device_id, if_index, mac, vlan, first_seen, last_seen, seen_count)
                   VALUES(?,?,?,?,?,?,1)
                   ON CONFLICT(device_id, mac, vlan) DO UPDATE SET
                     if_index=excluded.if_index, last_seen=excluded.last_seen,
                     seen_count=mac_seen.seen_count+1""",
                (dev["id"], onu_idx, mac, vlan, ts, ts))
            # История мест: адрес и даты остаются, когда пропал из снимка.
            conn.execute(
                """INSERT INTO mac_history(device_id, device_ip, mac, if_index, vlan,
                                           first_seen, last_seen, seen_count)
                   VALUES(?,?,?,?,?,?,?,1)
                   ON CONFLICT(mac, device_id, if_index, vlan) DO UPDATE SET
                     last_seen=excluded.last_seen, seen_count=mac_history.seen_count+1,
                     device_ip=excluded.device_ip""",
                (dev["id"], ip, mac, onu_idx, vlan, ts, ts))
        # Уборка: адреса, оставшиеся на портах-магистралях от прежних опросов. Убираем все
        # без исключений — правило простое: порт магистральный, значит адреса с него не снимаем.
        if up_ports:
            marks = ", ".join("?" * len(up_ports))
            cur = conn.execute(
                f"""DELETE FROM mac_seen WHERE device_id=? AND if_index IN ({marks})""",
                (dev["id"], *sorted(up_ports)))
            kept += max(0, cur.rowcount or 0)
        # Тот же убор на терминалах-магистралях: правило простое — помечен магистралью,
        # значит адреса с него не снимаем (в том числе если метку поставили только что).
        if up_onus:
            marks = ", ".join("?" * len(up_onus))
            cur = conn.execute(
                f"""DELETE FROM mac_seen WHERE device_id=? AND if_index IN ({marks})""",
                (dev["id"], *sorted(up_onus)))
            kept += max(0, cur.rowcount or 0)
            # С магистрали историю тоже не ведём.
            conn.execute(
                f"""DELETE FROM mac_history WHERE device_id=? AND if_index IN ({marks})""",
                (dev["id"], *sorted(up_onus)))
        # Снимок, а не копилка: невидимые в этом опросе адреса убираем (как collect.py).
        # Таблицу MAC прочитать не удалось — не трогаем.
        if not fdb_err:
            stale = conn.execute(
                "DELETE FROM mac_seen WHERE device_id=? AND last_seen < ?", (dev["id"], ts))
            kept += max(0, stale.rowcount or 0)
        # История — по сроку хранения из «Обслуживания».
        core.prune_mac_history(conn, dev["id"])
        # У ZTE оптика приходит в тысячных долях дБм, у C-Data — в сотых.
        rx_scale = 1000 if prof["code"] == "zte_c320" else 100
        if edata:
            copper_link = edata.get("copper_status", {})
            copper_speed = edata.get("copper_speed", {})
            for idx in onus:
                tx = core.dbm(edata.get("tx_power", {}).get(idx))
                if tx is not None and not (0 < tx <= 10):
                    # ONU всегда передаёт с положительным уровнем: -30 дБм — это заглушка
                    # «измерения нет» (так делает часть прошивок), а не реальный уровень.
                    tx = None
                rx = core.dbm(edata.get("rx_power", {}).get(idx), rx_scale)
                if rx is None and prof["code"] == "cdata_fd1108s":
                    # У FD1108S уровень приёма лежит в столбце 36 в линейном виде — считаем
                    # формулой старого биллинга (10·log10(v)−40). У прошивок, которые этот же
                    # линейный столбец не отдают, уровень оказывается в столбце причины
                    # числом в сотых дБм: показываем его уровнем, а не причиной отключения.
                    rx = core.dbm_from_raw_mw(edata.get("rx_power_raw", {}).get(idx))
                    if rx is None:
                        rx = core.dbm(edata.get("last_down", {}).get(idx), 100)
                # Уровень приёма не бывает положительным: 65535 (0xFFFF) — заглушка «нет данных».
                if rx is not None and rx >= 0:
                    rx = None
                vals = dict(
                    distance_m=core.to_int(edata.get("distance", {}).get(idx), None) or None,
                    uptime_s=core.onu_uptime(edata.get("uptime", {}).get(idx))
                             if (statuses.get(idx) or 0) == 1 else None,
                    rx_power=rx,
                    tx_power=tx,
                    onu_note=(edata.get("onu_name", {}).get(idx) or "").strip() or None,
                )
                raw_speed = copper_speed.get(idx)
                link = core.to_int(copper_link.get(idx), None)
                # Состояние храним числом (1 — линк, 2 — нет): интерфейс сравнивает со знаками
                # 1/2 как у остальных состояний. Раньше сюда писался текст, из-за чего
                # в карточке всегда показывалось «линка нет».
                vals["copper_status"] = link if link in (1, 2) else None
                if link == 1:
                    # FD1xxxS отдаёт битовую маску автонегоциации, FD1108S — номер скорости
                    bitmap = prof["code"] == "cdata_fd1xxx"
                    vals["copper_speed"] = core.copper_speed_text(raw_speed, bitmap=bitmap) or None
                else:
                    vals["copper_speed"] = None
                vals["firmware"] = (str(edata.get("firmware", {}).get(idx) or "").strip() or None)
                # Причина последнего отключения: у C-Data приходит текстом, у ZTE отдельного поля
                # нет — причиной служит само состояние (DyingGasp, LOS) — так же, как считал
                # старый биллинг. Дату отключения пишем, только если OLT её отдаёт.
                down = core.onu_cause_text(edata.get("last_down", {}).get(idx))
                down_at = str(edata.get("last_down_at", {}).get(idx) or "").strip() or None
                if down_at and down_at.startswith("0000-00-00"):
                    down_at = None
                if down is None and prof["code"] == "zte_c320":
                    code_now = statuses.get(idx)
                    if code_now is not None and not core.onu_status_ok(code_now, "zte_c320"):
                        down = core.onu_status_text(code_now, "zte_c320")
                vals["last_down"] = down
                vals["last_down_at"] = down_at
                sets = ", ".join(f"{k}=:{k}" for k in vals)
                conn.execute(f"UPDATE onus SET {sets} WHERE device_id=:did AND onu_index=:idx",
                             {**vals, "did": dev["id"], "idx": idx})
        # Профиль PON — это единый профиль устройства: если у устройства стоит общий 'olt'
        # (или профиля нет), переставляем его на найденный PON-профиль, чтобы тип, фильтры и
        # справочник профилей показывали одно и то же. Выбранный человеком профиль не трогаем.
        cur_code = (dev["profile_code"] if "profile_code" in dev.keys() else "") or ""
        if prof["code"] in core.OLT_PROFILES and (not cur_code or cur_code == "olt"):
            conn.execute("""UPDATE devices SET updated_at=?, pon_profile=?,
                                   profile_id=(SELECT id FROM profiles WHERE code=?)
                            WHERE id=?""", (ts, prof["code"], prof["code"], dev["id"]))
        else:
            conn.execute("UPDATE devices SET updated_at=?, pon_profile=? WHERE id=?",
                         (ts, prof["code"], dev["id"]))
        conn.commit()
        conn.close()

    stats["olt"] += 1
    stats["onus"] += len(onus)
    stats["macs"] += len(fdb)
    stats["moved"] += moved
    stats["skipped"] = stats.get("skipped", 0) + kept
    if verbose:
        note = f"  (ошибки: {onu_err or fdb_err})" if (onu_err or fdb_err) else ""
        print(f"  {ip:16s} OLT {prof['title']}: ONU {len(onus):4d}, MAC клиентов {len(fdb):5d}, "
              f"переехало {moved}, на аплинках не храним {kept}{note}")
    return True


async def main_async(args) -> int:
    conn = core.connect()
    sql = """SELECT d.*, p.code AS profile_code FROM devices d
             LEFT JOIN profiles p ON p.id = d.profile_id"""
    params: list = []
    if args.ip:
        sql += " WHERE d.ip=?"
        params.append(args.ip)
    else:
        # Признак OLT — профиль опроса (kind='pon') или сохранённый профиль PON, а не слова
        # в названии модели: модель теперь нормальная («C-Data FD1108S»), и разбор по тексту
        # молча терял бы устройства.
        sql += " WHERE p.code='olt' OR p.kind='pon' OR d.pon_profile IS NOT NULL"
    devices = conn.execute(sql, params).fetchall()
    conn.close()
    if not devices:
        print("OLT не найдены")
        return 1
    print(f"OLT к опросу: {len(devices)}")
    sem = asyncio.Semaphore(args.concurrency)
    lock = asyncio.Lock()
    stats = {"olt": 0, "onus": 0, "macs": 0, "moved": 0}
    started = time.time()

    async def run_one(d):
        async with sem:
            ok = await collect(d, lock, stats)
            if not ok and args.note:
                conn2 = core.connect()
                conn2.execute("""INSERT INTO runs(started_at, kind, note) VALUES(?,?,?)""",
                              (core.now(), "olt", f"{d['ip']}: профиль не подобран"))
                conn2.commit()
                conn2.close()

    await asyncio.gather(*[run_one(d) for d in devices])
    conn = core.connect()
    conn.execute(
        """INSERT INTO runs(started_at, finished_at, kind, devices_total, devices_ok, macs_seen, duration_s, note)
           VALUES(?,?,?,?,?,?,?,?)""",
        (_stamp(started), core.now(), "olt", len(devices), stats["olt"], stats["macs"],
         round(time.time() - started, 1), args.note or f"ONU {stats['onus']}"))
    conn.commit()
    conn.close()
    print(f"\nИтог: OLT опрошено {stats['olt']} из {len(devices)}, ONU {stats['onus']}, "
          f"MAC клиентов {stats['macs']}, переехало {stats['moved']}, "
          f"на аплинках не хранили {stats.get('skipped', 0)}, время {time.time()-started:.1f}s")
    return 0


def _stamp(ts: float) -> str:
    """Время начала прохода. Раньше в started_at писалось время окончания: давно
    прошедший проход выглядел как только что начавшийся."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--ip")
    p.add_argument("--all", action="store_true")
    p.add_argument("--concurrency", type=int, default=6)
    p.add_argument("--note", default="")
    args = p.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
