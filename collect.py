#!/usr/bin/env python3
"""Сбор данных с оборудования: порты и MAC-таблица (FDB).

Примеры:
  collect.py --limit 2            # первые два устройства
  collect.py --ip 192.168.88.154  # конкретное устройство
  collect.py --all --concurrency 12

Что делает: по SNMP забирает ifDescr/ifName/ifOperStatus/ifAdminStatus/ifHighSpeed и
таблицу MAC-адресов (802.1Q, при отсутствии — 802.1D), пишет порты и mac_seen,
заводит события при переезде MAC и при появлении/исчезновении устройства.
"""
from __future__ import annotations

import re
import argparse
import asyncio
import sys
import time

sys.path.insert(0, "/var/www/equip")
import config  # noqa: E402
config.load_env()
import equip_core as core  # noqa: E402
import alive  # noqa: E402  — слой живости: «в сети или нет» спрашиваем у него

def last_event_kind(conn, device_id: int) -> str:
    """Вид последнего события доступности у устройства (для смены состояния, без повторов)."""
    row = conn.execute(
        "SELECT kind FROM events WHERE device_id=? AND kind IN ('device_down','device_up')"
        " ORDER BY id DESC LIMIT 1", (device_id,)).fetchone()
    return (row["kind"] if row else "") or ""


# Семейство PON — запасной вариант модели, когда устройство в sysDescr себя не называет
# («GEPON OLT», «olt», «EasyPath Ethernet-PON»).
FAMILY = {
    "cdata_fd1xxx": "C-Data EasyPath FD1xxxS",
    "cdata_fd16xxs": "C-Data FD16xxS",
    "cdata_fd1108s": "C-Data FD1108S",
    "zte_c320": "ZTE C320",
    "bdcom_epon": "BDCOM EPON",
}


async def poll_device(dev, sem, conn_lock, stats, skip_fdb: bool = False, client_macs: set = frozenset()):
    async with sem:
        ip, community = dev["ip"], dev["community"]
        version = dev["snmp_version"] or 2
        started = time.time()

        # Живость спрашиваем у слоя живости (alive.py), а не пингуем сами: слой проверяет адрес
        # своим проходом (ping или SNMP — по сенсору устройства, см. его описание) и хранит ответ
        # вместе со временем проверки. Нет сети — обход SNMP не запускаем вовсе: состояние уже
        # известно, а опрос молчащего устройства стоит секунды на каждом проходе.
        alive_ok, alive_err = await alive.net_alive_dev(dev)
        if not alive_ok:
            err = alive_err or "нет ответа"
            async with conn_lock:
                conn = core.connect()
                conn.execute(
                    "UPDATE devices SET snmp_ok=0, status=?, last_try=?, last_error=? WHERE id=?",
                    (core.status_code(err), core.now(), err, dev["id"]),
                )
                # В журнал пишем только смену сетевого состояния: если прошлое событие уже
                # «не в сети», повторять его не нужно.
                if last_event_kind(conn, dev["id"]) != "device_down":
                    conn.execute(
                        "INSERT INTO events(ts, kind, device_id, detail) VALUES(?, 'device_down', ?, ?)",
                        (core.now(), dev["id"], err),
                    )
                conn.commit()
                conn.close()
            stats["failed"] += 1
            stats["skipped_snmp"] = stats.get("skipped_snmp", 0) + 1
            print(f"  {ip:16s} НЕТ ОТВЕТА: {err} — обход SNMP пропущен")
            return

        # Устройство в сети. Если в журнале последним стоит «не в сети» — фиксируем возврат
        # (для устройств без SNMP это единственное место, где возврат вообще был бы виден).
        async with conn_lock:
            conn = core.connect()
            if last_event_kind(conn, dev["id"]) == "device_down":
                conn.execute("INSERT INTO events(ts, kind, device_id, detail)"
                             " VALUES(?, 'device_up', ?, ?)",
                             (core.now(), dev["id"], "устройство снова отвечает по сети"))
                conn.commit()
            conn.close()

        scalars, err = await core.snmp_get(ip, community, [core.BASE_OIDS["sys_descr"], core.BASE_OIDS["sys_name"],
                                                          core.BASE_OIDS["sys_objectid"],
                                                          core.BASE_OIDS["bridge_mac"]], version)
        if err:
            async with conn_lock:
                conn = core.connect()
                # Пока устройство молчит, событие писать каждый раз не нужно: журнал должен
                # показывать смену состояния, а не повторять один факт каждые 5 минут.
                conn.execute(
                    # Кроме текста ошибки пишем её код: интерфейс показывает состояние
                    # одним словом («нет доступа», «не отвечает»), а не сырой строкой SNMP.
                    "UPDATE devices SET snmp_ok=0, status=?, last_try=?, last_error=? WHERE id=?",
                    (core.status_code(err), core.now(), err[:200], dev["id"]),
                )
                # Молчание SNMP — НЕ событие. Устройство при этом живо по сети (живость
                # проверена слоем выше), и владелец: «молчащее по SNMP не пишем, это только
                # для информации в текущее состояние». В журнал идёт только сеть.
                conn.commit()
                conn.close()
            stats["failed"] += 1
            print(f"  {ip:16s} НЕТ ОТВЕТА: {err[:90]}")
            return

        uptime_scalar, _ = await core.snmp_get(ip, community, [core.BASE_OIDS["sys_uptime"]], version)

        # Устройство относится к PON (OLT): адреса терминалов и абонентов за ними собирает olt.py.
        # Спрашиваем это здесь — ниже от ответа зависит, какие таблицы вообще читать.
        _pc = core.connect()
        is_pon = bool(_pc.execute(
            """SELECT 1 FROM devices d JOIN profiles p ON p.id=d.profile_id
                WHERE d.id=? AND p.kind='pon'""", (dev["id"],)).fetchone())
        _pc.close()

        # У PON-устройств (OLT) стандартные таблицы интерфейсов содержат строку на КАЖДЫЙ
        # терминал: у FD1208S это 233 строки, а агент C-Data отвечает ~2 с на запрос — девять
        # обходов стоили 215-300 с за проход, не давая ничего полезного: MAC-и терминалов
        # собирает olt.py из вендорской таблицы. Поэтому у OLT читаем только то, что описывает
        # сами порты, — ровно как это делал старый биллинг (class.network_monitor): у C-Data
        # 12xx две вендорские таблицы (имена + состояние PON-портов, 0,2 с вместо 215 с),
        # у 16xx/ZTE/BDCOM — ifName + ifDescr + ifOperStatus. Скорость, ошибки, ifAdminStatus,
        # ifLastChange, ifType и оптику у OLT не собираем: их не читала и старая система.
        descrs: dict = {}
        names: dict = {}
        opers: dict = {}
        admins: dict = {}
        speeds: dict = {}
        in_errs: dict = {}
        out_errs: dict = {}
        changes: dict = {}
        types: dict = {}
        if is_pon:
            # У OLT порты не собираем вовсе (решение владельца, 14.10.2026). Причины: строки
            # портов только дублировали список ONU, а скорость, счётчики ошибок и админ-состояние
            # у них оставались замороженными с прежнего полного сбора. Полный сбор стоил
            # 215–300 с на устройство: у FD1208S таблица интерфейсов содержит строку на КАЖДЫЙ
            # терминал (233 строки), а вендорские таблицы давали только имена и состояние
            # PON-портов. Теперь у OLT читаем только скаляры (имя, модель, аптайм) и, где
            # включён сбор адресов, таблицу MAC — имена PON-портов для места ONU берёт olt.py
            # прямо из вендорской таблицы портов.
            pass
        else:
            # MikroTik (SwOS и RouterOS): таблицы интерфейсов читаем обычным обходом GETNEXT.
            # У этих устройств GETBULK залипает на таймауте (таблица из шести строк — 6,6 с
            # против 0,2 с у GETNEXT), а таблицы интерфейсов у них маленькие (6–30 строк).
            # Таблица MAC ниже остаётся на GETBULK: там сотни строк, GETNEXT был бы в разы дороже.
            read_t = core.snmp_walk if core.is_mikrotik(
                scalars.get(core.BASE_OIDS["sys_objectid"]), dev["model"],
                scalars.get(core.BASE_OIDS["sys_descr"])) else core.snmp_table
            if_descr, _ = await read_t(ip, community, core.BASE_OIDS["if_descr"], version)
            if_name, _ = await read_t(ip, community, core.BASE_OIDS["if_name"], version)
            if_oper, _ = await read_t(ip, community, core.BASE_OIDS["if_oper"], version)
            if_admin, _ = await read_t(ip, community, core.BASE_OIDS["if_admin"], version)
            if_speed, _ = await read_t(ip, community, core.BASE_OIDS["if_highspeed"], version)
            # счётчики ошибок и последнее изменение состояния порта — по ним видно битый линк
            if_in_err, _ = await read_t(ip, community, core.BASE_OIDS["if_in_errors"], version)
            if_out_err, _ = await read_t(ip, community, core.BASE_OIDS["if_out_errors"], version)
            if_change, _ = await read_t(ip, community, core.BASE_OIDS["if_last_change"], version)
            # ifType: по нему отличаем настоящий порт от bridge/vlan/loopback/туннеля
            if_types, _ = await read_t(ip, community, core.BASE_OIDS["if_type"], version)

            descrs = core.parse_table(if_descr)
            names = core.parse_table(if_name)
            opers = core.parse_table(if_oper)
            admins = core.parse_table(if_admin)
            speeds = core.parse_table(if_speed)
            in_errs = core.parse_table(if_in_err)
            out_errs = core.parse_table(if_out_err)
            changes = core.parse_table(if_change)
            types = core.parse_table(if_types)

        # Порты-магистрали нужны уже здесь: у Cisco по ним выбираем, какую запись считать
        # настоящей точкой подключения, если адрес виден сразу в нескольких VLAN.
        uplink_marks = core.parse_alias_ports(dev["uplink"])
        _cc = core.connect()
        up_now = set(uplink_marks) | {r["if_index"] for r in _cc.execute(
            "SELECT if_index FROM ports WHERE device_id=? AND usage='uplink'", (dev["id"],))}
        _cc.close()

        sysobj_now = scalars.get(core.BASE_OIDS["sys_objectid"]) or ""
        # Модель нужна уже при разборе портов: у части железа только по модели понятно, какие
        # порты физически оптические (core.SFP_PORTS_BY_MODEL) — иначе SNMP-молчаливые SFP-слоты
        # показываются медью.
        model_now = core.model_clean(
            sysobj_now,
            core.clean_snmp_text(scalars.get(core.BASE_OIDS["sys_descr"]), 120),
            None, dev["model"]) or ""
        fdb_translated = False       # у Cisco порты уже переведены (карта своя на каждый VLAN)
        # У 19 из 20 OLT стандартной таблицы MAC нет вовсе (агент отвечает «нет записи»), а
        # адреса терминалов собирает olt.py из вендорской таблицы. Обход делаем только там,
        # где сбор адресов включён в карточке (BDCOM .88.63 — у него таблица не пуста).
        if is_pon and not dev["collect_mac"]:
            skip_fdb = True
        if skip_fdb:
            fdb = {}
            fdb_err = None
        elif core.is_cisco(sysobj_now):
            # Cisco: таблица MAC ведётся отдельно на каждый VLAN, и с одним community видно
            # только служебный — абоненты «не находились». Запрашиваем как community@VLAN.
            fdb, fdb_err = await core.cisco_fdb(ip, community, version, up_now)
            fdb_translated = True
        else:
            fdb_rows, fdb_err = await core.snmp_table(ip, community, core.BASE_OIDS["fdb_q_port"], version)
            vlan_table = bool(fdb_rows)
            if not fdb_rows:
                fdb_rows, fdb_err = await core.snmp_table(ip, community,
                                                          core.BASE_OIDS["fdb_d_port"], version)
                vlan_table = False
            fdb = core.parse_fdb(fdb_rows, vlan_table) if fdb_rows else {}
        # В таблице MAC лежит номер порта МОСТА, а не ifIndex. У MikroTik RouterOS они не
        # совпадают, и MAC-и записывались на чужие интерфейсы (пачка адресов «висела» на
        # bridge/lo, а магистраль показывалась не тем портом). Переводим через
        # dot1dBasePortIfIndex; где номера совпадают (D-Link, SwOS) — результат тот же.
        if fdb_translated or not fdb:
            # Переводить нечего: у Cisco порты уже переведены, а у OLT стандартная таблица
            # пуста (адреса лежат в вендорской, её читает olt.py) — лишний обход не нужен.
            fdb_terminal = 0
        else:
            base_rows, _ = await core.snmp_table(ip, community,
                                                 core.BASE_OIDS["bridge_port_ifindex"], version)
            base_map = core.parse_table(base_rows)
            fdb, fdb_terminal = core.translate_fdb_ports(fdb, base_map)

        # Оптика в портах коммутатора (не PON): нужна поддержке, чтобы отличить оптический
        # порт от медного и увидеть уровни. Читаем только там, где вендор это отдаёт
        # (D-Link — таблица DDM в милливаттах, H3C/HPE — таблица трансиверов без уровней),
        # и не на OLT: у PON своя таблица терминалов, оптику ONU собирает olt.py.
        optics: dict = {}
        if not is_pon:
            optic_vendor = core.optic_kind(sysobj_now, dev["model"] if "model" in dev.keys() else None,
                                           scalars.get(core.BASE_OIDS["sys_descr"]))
            if optic_vendor:
                optics = await core.read_optics(ip, community, optic_vendor, version)

        uplink = core.parse_alias_ports(dev["uplink"])
        # Порты-аплинки (usage='uplink'): MAC-адреса абонентов оттуда в базу не кладём.
        # На магистрали видно сразу весь сегмент: это сотни записей на порт и 94% всей
        # таблицы mac_seen впустую — тот же абонент уже записан на своём абонентском порту.
        # Сколько MAC на порту увидели, запоминаем числом в ports.fdb_macs: по нему видно,
        # что порт магистральный, но сами адреса не храним — ни абонентские, ни MAC наших
        # устройств. Исключений нет: правило простое — порт магистральный, значит адреса с
        # него не снимаем.
        _c = core.connect()
        up_ports = set(uplink) | {r["if_index"] for r in _c.execute(
            "SELECT if_index FROM ports WHERE device_id=? AND usage='uplink'", (dev["id"],))}
        _c.close()
        async with conn_lock:
            conn = core.connect()
            ts = core.now()
            if is_pon:
                # У OLT строк портов быть не должно (см. выше). Своих строк мы больше не пишем,
                # но если что-то записало их раньше — проход с прежней версией кода, полный сбор
                # до правки, — подчищаем: иначе они висят в карточке и в счётчике «Портов».
                conn.execute("DELETE FROM ports WHERE device_id=?", (dev["id"],))
            # порты: у OLT их не собираем (см. выше), остальным устройствам пишем все
            # физические интерфейсы
            for if_index in (() if is_pon else sorted(set(descrs) | set(names) | set(opers))):
                iname = names.get(if_index, "") or descrs.get(if_index, "")
                if not core.is_physical_iface(types.get(if_index), iname):
                    # bridge/vlan/loopback/туннель — не порт: ни пометить аплинком, ни быть
                    # точкой подключения абонента он не может. Раньше такие строки попадали
                    # в список портов и в галочки аплинков (у MikroTik — lo, bridge, eoip).
                    # Строку порта при этом убираем: иначе интерфейс, попавший в базу в проходе,
                    # где имя не пришло (у .67 так осело 7 строк ONU-интерфейсов без имени,
                    # типа и описания), остаётся в списке портов навсегда и виден в карточке
                    # «фантомным портом».
                    conn.execute("DELETE FROM ports WHERE device_id=? AND if_index=?",
                                 (dev["id"], if_index))
                    conn.execute("DELETE FROM mac_seen WHERE device_id=? AND if_index=?",
                                 (dev["id"], if_index))
                    continue
                usage = core.usage_for_port(if_index, uplink, names.get(if_index, ""), descrs.get(if_index, ""))
                speed = speeds.get(if_index)
                # Тип порта и оптику пишем здесь же: у портов без модуля значения обнуляются,
                # иначе после вытащенного модуля висели бы старые уровни.
                optic = optics.get(if_index) or {}
                media = core.port_media(optic, names.get(if_index), descrs.get(if_index), model_now)
                conn.execute(
                    """INSERT INTO ports(device_id, if_index, if_name, if_descr, oper_status,
                                         admin_status, speed_mbps, usage, in_errors, out_errors,
                                         last_change, if_type, updated_at,
                                         media, tx_dbm, rx_dbm, optic, optic_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(device_id, if_index) DO UPDATE SET
                         if_name=excluded.if_name, if_descr=excluded.if_descr,
                         oper_status=excluded.oper_status, admin_status=excluded.admin_status,
                         speed_mbps=excluded.speed_mbps,
                         in_errors=excluded.in_errors, out_errors=excluded.out_errors,
                         last_change=excluded.last_change, if_type=excluded.if_type,
                         usage=CASE WHEN ports.usage='unknown' OR ports.usage='' THEN excluded.usage ELSE ports.usage END,
                         media=excluded.media, tx_dbm=excluded.tx_dbm, rx_dbm=excluded.rx_dbm,
                         optic=excluded.optic,
                         optic_at=CASE WHEN excluded.media='оптика' THEN excluded.optic_at ELSE ports.optic_at END,
                         updated_at=excluded.updated_at""",
                    (dev["id"], if_index, names.get(if_index), descrs.get(if_index),
                     int(opers.get(if_index, 0) or 0), int(admins.get(if_index, 0) or 0),
                     int(speed) if speed and speed.isdigit() else None, usage,
                     core.to_int(in_errs.get(if_index)), core.to_int(out_errs.get(if_index)),
                     core.to_int(changes.get(if_index)), core.to_int(types.get(if_index)), ts,
                     media, optic.get("tx_dbm"), optic.get("rx_dbm"),
                     optic.get("module") or ("DDM" if media == "оптика" and optic else None),
                     ts if media == "оптика" else None),
                )
            # MAC-таблица
            old = {r["mac"]: (r["if_index"], r["vlan"]) for r in
                   conn.execute("SELECT mac, if_index, vlan FROM mac_seen WHERE device_id=?", (dev["id"],))}
            new_macs = moved = skipped = 0
            port_macs: dict[int, int] = {}
            # Адреса с магистралей не храним вообще: их там сотни, это транзитный трафик, а точки
            # подключения абонента по ним всё равно не видно. Считаем только их число на порту —
            # оно попадает в ports.fdb_macs и показывается в карточке («MAC на порту 498»).
            behind_rows = []
            for mac, (if_index, vlan) in fdb.items():
                port_macs[if_index] = port_macs.get(if_index, 0) + 1
            for mac, (if_index, vlan) in fdb.items():
                if if_index in up_ports:
                    # Порт помечен магистралью — адреса с него не сохраняем вообще, без
                    # исключений: ни абонентские, ни MAC наших устройств. Их там сотни, а
                    # точки подключения по ним всё равно не видно. Число увиденных адресов
                    # остаётся в ports.fdb_macs (пишется ниже) — по нему и видно, что порт
                    # магистральный.
                    skipped += 1
                    continue
                prev = old.get(mac)
                # Нулевой индекс — это терминальный адрес (MAC самого устройства), а не порт:
                # «переехал на порт 0» ничего не значит, событие по нему не пишем.
                if prev and prev[0] != if_index and prev[0] and if_index:
                    conn.execute(
                        "INSERT INTO events(ts, kind, device_id, if_index, mac, detail)"
                        " VALUES(?, 'mac_moved',?,?,?,?)",
                        (core.now(), dev["id"], if_index, mac,
                         f"был порт {prev[0]} -> стал {if_index}"),
                    )
                    moved += 1
                elif not prev:
                    # первое появление в событие не пишем: оно и так видно по mac_seen.first_seen.
                    # Иначе первый полный обход даёт десятки тысяч «событий» и журнал теряет смысл.
                    new_macs += 1
                conn.execute(
                    """INSERT INTO mac_seen(device_id, if_index, mac, vlan, first_seen, last_seen,
                                            seen_count, behind_trunk)
                       VALUES(?,?,?,?,?,?,1,0)
                       ON CONFLICT(device_id, mac, vlan) DO UPDATE SET
                         if_index=excluded.if_index, last_seen=excluded.last_seen,
                         seen_count=mac_seen.seen_count+1, behind_trunk=0""",
                    (dev["id"], if_index, mac, vlan, ts, ts),
                )
                # История мест (mac_history): в отличие от mac_seen строка НЕ удаляется, когда
                # адрес пропадает с порта. Нужна поддержке: порт погас — по абоненту всё равно
                # видно последнее известное место, а не «не найден» (владелец, 13.10.2026).
                # Фильтр тот же: с магистральных портов историю не ведём, там транзит.
                conn.execute(
                    """INSERT INTO mac_history(device_id, device_ip, mac, if_index, vlan,
                                               first_seen, last_seen, seen_count)
                       VALUES(?,?,?,?,?,?,?,1)
                       ON CONFLICT(mac, device_id, if_index, vlan) DO UPDATE SET
                         last_seen=excluded.last_seen,
                         seen_count=mac_history.seen_count+1,
                         device_ip=excluded.device_ip""",
                    (dev["id"], ip, mac, if_index, vlan, ts, ts),
                )
            # Записи, которых в этом опросе не было, убираем: MAC мог уйти с устройства, а у Cisco
            # и ZTE после перехода на правильные таблицы оставались ещё и старые строки с другим
            # диапазоном VLAN — они показывались как «порт неизвестен».
            # У OLT адреса собирает отдельный проход по ONU (olt.py), поэтому здесь их не трогаем:
            # иначе обычный сбор стирал бы таблицу MAC, которую OLT отдаёт своей фирменной MIB.
            if not is_pon:
                stale = conn.execute(
                    "DELETE FROM mac_seen WHERE device_id=? AND last_seen < ?", (dev["id"], ts))
                if stale.rowcount:
                    skipped += max(0, stale.rowcount)
            # Сколько MAC реально видно на каждом порту (число, без адресов) + уборка старых
            # записей на портах, которые стали аплинками уже после сбора.
            # Счётчик адресов на порту сначала обнуляем по всем портам устройства: раньше он
            # обновлялся только тем портам, где адреса есть, и порт, потерявший все адреса,
            # держал старое число («MAC на порту 5» на пустом порту).
            conn.execute("UPDATE ports SET fdb_macs=0 WHERE device_id=? AND COALESCE(fdb_macs,0)<>0",
                         (dev["id"],))
            for if_index, cnt in port_macs.items():
                conn.execute("UPDATE ports SET fdb_macs=? WHERE device_id=? AND if_index=?",
                             (cnt, dev["id"], if_index))
            # Срок хранения истории — настройка в «Обслуживании».
            core.prune_mac_history(conn, dev["id"])
            if up_ports:
                # Порт стал магистралью — про адреса, снятые с него раньше, забываем: дальше
                # с него не снимаем. Это единственное место, где они удаляются, никаких
                # отдельных уборок по расписанию не нужно.
                marks = ", ".join("?" * len(up_ports))
                cur = conn.execute(
                    f"""DELETE FROM mac_seen WHERE device_id=? AND if_index IN ({marks})""",
                    (dev["id"], *sorted(up_ports)))
                skipped += max(0, cur.rowcount or 0)
            # Имя и профиль больше не вводятся руками: sysName/sysDescr/sysObjectID приходят
            # из SNMP, по ним же подбирается профиль OID (какой таблицей снимать MAC и PON).
            # sysName/sysDescr приводятся к читаемому виду: часть железок отдаёт их
            # шестнадцатеричным дампом, и в списке висели имена вида «0x4850205631…».
            sysname = core.clean_snmp_text(scalars.get(core.BASE_OIDS["sys_name"]), 56)
            # sysName у половины железок не задан или равен названию вендора («D-Link», «HP»):
            # тогда понятнее модель из sysDescr, она тоже приходит по SNMP
            if len(sysname) < 9 or sysname.lower() in ("d-link", "dlink", "hp", "hpe", "switch", "snmp"):
                sysname = ""
            sysobj = (scalars.get(core.BASE_OIDS["sys_objectid"]) or "").strip()
            descr = core.clean_snmp_text(scalars.get(core.BASE_OIDS["sys_descr"]))
            pcode = core.detect_profile(descr, sysname, sysobj)
            # Модель — в нормальном виде, производитель отдельно, sysDescr как есть: в сыром
            # виде sysDescr содержит версию прошивки и дату сборки, и в интерфейсе он выглядел
            # как «модель» только по недоразумению.
            model = core.model_clean(sysobj, descr, sysname, FAMILY.get(pcode))
            # У C-Data EasyPath модель в SNMP не сообщается вовсе: sysDescr = «EasyPath
            # Ethernet-PON» или «olt». Тогда берём модель по числу PON-портов, а если портов
            # в этом опросе не пришло (у части 16xx не приходит таблица интерфейсов) — оставляем
            # ту, что уже определена: иначе конкретное «FD1608S» сползло бы в «EasyPath FD1xxxS».
            if ((sysobj or "").strip() == core.CDATA_EASYPATH_OID
                    and (model or "") in (core.CDATA_EASYPATH_GENERIC | {""})):
                pon_n = sum(1 for i in names if core.is_pon_port(names.get(i)))
                onu_ports = None
                if core.cdata_easypath_pon_ports(pon_n) is None:
                    # Таблица интерфейсов у части этих OLT приходит усечённой (обход обрывается) —
                    # тогда берём порты, собранные ранее, а если и их нет, оцениваем по числу
                    # занятых портов терминалов. Иначе модель сползала в общее семейство каждый опрос.
                    row = conn.execute(
                        """SELECT COUNT(*) FROM ports WHERE device_id=?
                            AND LOWER(COALESCE(if_name, '')) LIKE 'pon%'
                            AND COALESCE(if_name, '') NOT LIKE '%:%'""", (dev["id"],)).fetchone()
                    pon_n = (row[0] if row else 0) or 0
                    if core.cdata_easypath_pon_ports(pon_n) is None:
                        onu_ports = conn.execute(
                            """SELECT COUNT(DISTINCT pon_port) FROM onus
                                WHERE device_id=? AND COALESCE(pon_port, '') <> ''""",
                            (dev["id"],)).fetchone()[0]
                prev = conn.execute("SELECT model FROM devices WHERE id=?",
                                    (dev["id"],)).fetchone()
                prev_model = (prev["model"] if prev else "") or ""
                model = (core.cdata_easypath_model(
                             pcode, core.cdata_easypath_pon_ports(pon_n, onu_ports))
                         or (prev_model if prev_model not in core.CDATA_EASYPATH_GENERIC else model))
            vendor = core.vendor_of(sysobj, descr)
            prow = conn.execute("SELECT id FROM profiles WHERE code=?", (pcode,)).fetchone()
            conn.execute(
                """UPDATE devices SET snmp_ok=1, status='ok', last_ok=?, last_try=?, last_error=NULL,
                          model=?, vendor=?, sysdescr=?, sysname=?, sysobjectid=?, base_mac=?,
                          -- Имя: берём только осмысленное собственное имя. Если sysName в этом
                          -- опросе не пришёл вообще, оставляем прежнее имя как есть, а если
                          -- пришёл и совпал с моделью — имя очищаем.
                          name=COALESCE(NULLIF(?,''), CASE WHEN COALESCE(?, '') = '' THEN COALESCE(name,'') ELSE '' END),
                          profile_id=COALESCE(profile_id, ?), uptime=?, updated_at=? WHERE id=?""",
                (ts, ts, model, vendor, descr[:120] or None, sysname or None, sysobj or None,
                 # MAC моста — сразу в едином виде «AA:BB:CC:DD:EE:FF»: SNMP отдаёт его как
                 # «0xb8a386cad080», и в таком виде он не сопоставлялся с таблицей MAC-адресов.
                 core.mac_from_value(scalars.get(core.BASE_OIDS["bridge_mac"]) or ""),
                 core.device_name_clean(sysname, model) or "", sysname,
                 prow["id"] if (prow and pcode != "generic") else None,
                 # sysUpTime приходит в сотых долях секунды: храним секунды, иначе карточка
                 # показывала «работает 40400 дн».
                 core.ticks_to_seconds(uptime_scalar.get(core.BASE_OIDS["sys_uptime"])), ts, dev["id"]),
            )
            # Событие возврата уже записано выше — по сети, а не по SNMP.
            conn.commit()
            conn.close()

        stats["ok"] += 1
        stats["macs"] += len(fdb)
        stats["terminal"] = stats.get("terminal", 0) + fdb_terminal
        stats["moved"] += moved
        stats["new"] += new_macs
        stats["skipped"] += skipped
        optic_txt = f"  модулей: {len(optics):2d}" if optics else ""
        print(f"  {ip:16s} портов: {len(descrs):3d}  MAC: {len(fdb):4d}  новых: {new_macs:3d}  "
              f"переехало: {moved:2d}  на аплинках не храним: {skipped:5d}{optic_txt}  "
              f"{time.time()-started:.1f}s")


async def safe_poll(dev, sem, conn_lock, stats, skip_fdb: bool = False, client_macs: set = frozenset()):
    """Опрос устройства, который не может уронить весь проход.

    Любое неожиданное исключение внутри опроса (разбор ответа, запись в базу, редкий сбой
    pysnmp) раньше всплывало из asyncio.gather и обрывало ВСЮ половину: устройства, до которых
    очередь не дошла, оставались без данных, а строка в runs не записывалась вовсе. Теперь
    сбой одного устройства — это «не опросили одно устройство»: считаем его в failed, пишем
    причину в карточку и идём дальше. Запись статуса тоже под try: сломанная база не должна
    превращать сбой одного устройства в сбой прохода.
    """
    try:
        await poll_device(dev, sem, conn_lock, stats, skip_fdb, client_macs)
    except Exception as exc:                     # noqa: BLE001 — сбор не имеет права падать целиком
        stats["failed"] = stats.get("failed", 0) + 1
        print(f"  {dev['ip']:16s} СБОЙ ОПРОСА: {type(exc).__name__}: {exc}"[:160])
        try:
            conn = core.connect()
            conn.execute("UPDATE devices SET snmp_ok=0, status='other', last_try=?, last_error=?"
                         " WHERE id=?",
                         (core.now(), f"сбой сбора: {type(exc).__name__}: {exc}"[:200], dev["id"]))
            conn.commit()
            conn.close()
        except Exception:                        # noqa: BLE001 — и это не повод ронять проход
            pass


async def main_async(args) -> int:
    conn = core.connect()
    sql = "SELECT * FROM devices"
    params: list = []
    if args.ip:
        sql += " WHERE ip=?"
        params.append(args.ip)
    elif args.limit:
        sql += " WHERE collect_mac=1 LIMIT ?"
        params.append(args.limit)
    else:
        # PON-устройства (OLT) опрашиваются всегда, даже с выключенным сбором MAC: у них
        # «лёгкий» проход — только порты и аптайм (см. poll_device), а сам сбор адресов
        # терминалов включён флагом collect_mac. Галочка «MAC» на OLT больше не решает,
        # будет ли устройство опрошено.
        sql += (" WHERE collect_mac=1"
                " OR profile_id IN (SELECT id FROM profiles WHERE kind='pon')")
    devices = conn.execute(sql, params).fetchall()
    # MAC-адреса абонентов из биллинга: только они сохраняются с магистралей («за магистралью»).
    client_macs = {r[0].upper() for r in conn.execute(
        "SELECT DISTINCT mac FROM clients WHERE mac IS NOT NULL AND mac <> ''")}
    conn.commit()
    conn.close()
    # Сбор можно вести двумя процессами: каждый берёт свою часть списка. Делим по чётности id,
    # а не по порядку — тогда части не «слипаются» на соседних устройствах одного сегмента.
    if args.portion:
        part, total = (int(x) for x in args.portion.split("/"))
        devices = [d for i, d in enumerate(devices) if i % total == part - 1]
    if not devices:
        print("нет устройств для опроса")
        return 1

    print(f"Опрашиваю устройств: {len(devices)} (одновременно {args.concurrency})")
    sem = asyncio.Semaphore(args.concurrency)
    lock = asyncio.Lock()
    stats = {"ok": 0, "failed": 0, "macs": 0, "moved": 0, "new": 0, "skipped": 0}
    started = time.time()
    # safe_poll, а не poll_device: исключение на одном устройстве не должно обрывать половину
    # (см. его описание). return_exceptions — вторая страховка на случай, если что-то вылетит
    # уже из самой обёртки.
    await asyncio.gather(*[safe_poll(d, sem, lock, stats, args.skip_fdb, client_macs)
                           for d in devices], return_exceptions=True)

    conn = core.connect()
    conn.execute(
        """INSERT INTO runs(started_at, finished_at, kind, devices_total, devices_ok, macs_seen, events, duration_s, note)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (_stamp(started), core.now(), "mac", len(devices), stats["ok"], stats["macs"],
         stats["moved"] + stats["new"], round(time.time() - started, 1), args.note or ""),
    )
    conn.commit()
    conn.close()
    conn.close()

    print(f"\nИтог: ответили {stats['ok']} из {len(devices)}, MAC-записей {stats['macs']}, "
          f"новых {stats['new']}, переехало {stats['moved']}, "
          f"на аплинках не хранили {stats['skipped']}, "
          f"терминальных адресов (сам мост) {stats.get('terminal', 0)}, "
          f"время {time.time()-started:.1f}s")
    return 0


def _stamp(ts: float) -> str:
    """Время начала прохода. Раньше в started_at писалось время окончания: давно
    прошедший проход выглядел как только что начавшийся."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--ip")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--all", action="store_true")
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--note", default="")
    p.add_argument("--portion", default="", help="часть работы, например 1/2 или 2/2")
    p.add_argument("--skip-fdb", action="store_true", help="не обходить таблицу MAC (быстрый проход по портам)")
    args = p.parse_args()
    if args.portion:
        try:
            part, total = (int(x) for x in args.portion.split("/"))
            if not (1 <= part <= total):
                raise ValueError
        except ValueError:
            print("--portion ожидает вид 1/2 (часть/всего)")
            return 2
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
