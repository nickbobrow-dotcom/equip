"""Ядро сервиса «Справочник оборудования»: база + SNMP.

Никаких внешних зависимостей, кроме pysnmp (лежит в .venv рядом).
База — SQLite в /var/lib/equip (вне веб-корня), конфиг — /etc/equip.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("EQUIP_DB", os.path.join(ROOT, "data", "equip.sqlite3"))
SCHEMA_PATH = os.environ.get("EQUIP_SCHEMA", os.path.join(ROOT, "schema.sql"))

# ------------------------------------------------------------------ база

def connect(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = connect(db_path)
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        conn.executescript(fh.read())
    conn.commit()
    ensure_profiles(conn)
    return conn


def ensure_profiles(conn: sqlite3.Connection) -> None:
    """Держит таблицу profiles в соответствии с PROFILES в коде (коды и названия)."""
    for code, info in PROFILES.items():
        conn.execute(
            """INSERT INTO profiles(code, title, oid, note) VALUES(?,?,?,?)
               ON CONFLICT(code) DO UPDATE SET title=excluded.title""",
            (code, info.get("title", code), json.dumps(info, ensure_ascii=False), "из кода сбора"),
        )
    conn.commit()


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ OID

BASE_OIDS = {
    "sys_descr": "1.3.6.1.2.1.1.1.0",
    "sys_name": "1.3.6.1.2.1.1.5.0",
    "sys_uptime": "1.3.6.1.2.1.1.3.0",
    "sys_objectid": "1.3.6.1.2.1.1.2.0",
    "bridge_mac": "1.3.6.1.2.1.17.1.1.0",   # MAC моста: по нему узнаём соседа за портом
    # dot1dBasePortIfIndex: в таблице MAC лежит номер порта МОСТА, а не ifIndex.
    # Без этого перевода MAC-и падают на чужие порты (у MikroTik он не совпадает).
    "bridge_port_ifindex": "1.3.6.1.2.1.17.1.4.1.2",
    "if_descr": "1.3.6.1.2.1.2.2.1.2",
    "if_type": "1.3.6.1.2.1.2.2.1.3",
    "if_admin": "1.3.6.1.2.1.2.2.1.7",
    "if_oper": "1.3.6.1.2.1.2.2.1.8",
    "if_name": "1.3.6.1.2.1.31.1.1.1.1",
    "if_alias": "1.3.6.1.2.1.31.1.1.1.18",
    "if_highspeed": "1.3.6.1.2.1.31.1.1.1.15",
    "if_in_octets": "1.3.6.1.2.1.2.2.1.10",
    "if_out_octets": "1.3.6.1.2.1.2.2.1.16",
    # ошибки на портах и последнее изменение состояния: показывают битый линк/кабель
    "if_in_errors": "1.3.6.1.2.1.2.2.1.14",
    "if_out_errors": "1.3.6.1.2.1.2.2.1.20",
    "if_last_change": "1.3.6.1.2.1.2.2.1.9",
    # таблицы MAC-адресов: сначала 802.1Q (с VLAN), потом 802.1D (без VLAN)
    "fdb_q_port": "1.3.6.1.2.1.17.7.1.2.2.1.2",
    "fdb_q_status": "1.3.6.1.2.1.17.7.1.2.2.1.3",
    "fdb_d_port": "1.3.6.1.2.1.17.4.3.1.2",
    "fdb_d_status": "1.3.6.1.2.1.17.4.3.1.3",
    "vlan_name": "1.3.6.1.2.1.17.7.1.4.3.1.1",
}

# Профили: чем отличаются вендоры. Ключ — code профиля, значения дополняют BASE_OIDS.
PROFILES = {
    "generic": {"title": "Общий (стандартные MIB-II)"},
    "dlink": {"title": "D-Link (DES-35xx/32xx/12xx)", "if_name": "1.3.6.1.2.1.31.1.1.1.1"},
    "hp": {"title": "HP ProCurve / HPE", "if_name": "1.3.6.1.2.1.31.1.1.1.1"},
    "mikrotik": {"title": "MikroTik RouterOS", "if_name": "1.3.6.1.2.1.31.1.1.1.1"},
    "huawei": {"title": "Huawei (S-серия, коммутатор)", "if_name": "1.3.6.1.2.1.31.1.1.1.1"},
    "olt": {"title": "OLT (EPON/GPON)", "if_name": "1.3.6.1.2.1.31.1.1.1.1"},
    "snr": {"title": "SNR / Qtech (S29xx, QSW)", "if_name": "1.3.6.1.2.1.31.1.1.1.1"},
}


def guess_profile(switch_name: str) -> str:
    n = (switch_name or "").lower()
    if "d-link" in n or "dlink" in n or "des-" in n:
        return "dlink"
    if "hp" in n or "procurve" in n or "hpe" in n or "v19" in n:
        return "hp"
    if "mikrotik" in n or "routeros" in n or "crs" in n or "ccr" in n:
        return "mikrotik"
    if "huawei" in n:
        # Huawei S-серия и прочие коммутаторы — это НЕ OLT (ONU-дерева у них нет).
        # Отдельный профиль, чтобы не путать с PON.
        return "huawei"
    if "olt" in n or "epon" in n or "gpon" in n or "cdat" in n or "bdcom" in n or "ma58" in n:
        return "olt"
    return "generic"


# ------------------------------------------------------------------ SNMP

def _hlapi():
    from pysnmp.hlapi.v3arch.asyncio import (  # noqa: PLC0415
        CommunityData,
        ContextData,
        ObjectIdentity,
        ObjectType,
        SnmpEngine,
        UdpTransportTarget,
        bulk_cmd,
        get_cmd,
        walk_cmd,
    )
    return dict(
        CommunityData=CommunityData,
        ContextData=ContextData,
        ObjectIdentity=ObjectIdentity,
        ObjectType=ObjectType,
        SnmpEngine=SnmpEngine,
        UdpTransportTarget=UdpTransportTarget,
        bulk_cmd=bulk_cmd,
        get_cmd=get_cmd,
        walk_cmd=walk_cmd,
    )


_ENGINE_LOCAL = threading.local()


def _engine():
    """SNMP-движок, один на поток — а не новый на каждый запрос.

    pysnmp собирает MIB (SNMPv2-MIB, SNMPv2-CONF и прочее) при создании SnmpEngine:
    это ~0,16 с чистого CPU. Пока движок создавался на каждый обход, а коммутатор
    обходится десятком отдельных таблиц, на разбор MIB уходило ~74 % процессорного
    времени сборщика (замер py-spy и бенч на 192.168.88.33: 2,70 с CPU на устройство
    против 0,69 с при общем движке). Побочный эффект общего движка — запросы
    по-прежнему идут параллельно: несколько команд на одном движке pysnmp разводит
    по msgID, проверено 4 устройствами одновременно.

    Движок живёт до конца процесса, поэтому его НЕ закрываем (close_dispatcher
    у общих движков вырезан ниже): сборщик, olt.py и alive.py и так работают
    отдельными процессами на один проход.
    """
    engine = getattr(_ENGINE_LOCAL, "engine", None)
    if engine is None:
        engine = _hlapi()["SnmpEngine"]()
        _ENGINE_LOCAL.engine = engine
    return engine


def _pretty(value) -> str:
    # OID-значения (sysObjectID) приводим к числовому виду: prettyPrint() отдаёт
    # «SNMPv2-SMI::enterprise.9.1.516» — по такому номер производителя не разобрать,
    # а именно по нему выбирается профиль опроса.
    if hasattr(value, "asTuple"):
        try:
            return ".".join(str(x) for x in value.asTuple())
        except Exception:
            pass
    try:
        return value.prettyPrint()
    except Exception:
        return str(value)


TOKEN_RE = re.compile(r"^(?P<name>[\w\-.]+)::(?P<rest>.*)$")


def _oid_ints(oid: str) -> list[int]:
    """'1.3.6.1.2.1.17.7.1.2.2.1.2.10.0.1.2.3.4.5.6' -> [ints] (без имени MIB)."""
    m = TOKEN_RE.match(oid)
    if m:
        oid = m.group("rest")
    parts = []
    for chunk in oid.split("."):
        if chunk.isdigit():
            parts.append(int(chunk))
        else:
            return parts
    return parts


CISCO_VTP_VLAN_NAME = "1.3.6.1.4.1.9.9.46.1.3.1.1.4"     # vtpVlanName — список VLAN у Cisco
CISCO_PEN = "1.3.6.1.4.1.9."                        # префикс sysObjectID устройств Cisco


def is_cisco(sysobjectid: str | None) -> bool:
    return str(sysobjectid or "").startswith(CISCO_PEN)


MIKROTIK_PEN = "1.3.6.1.4.1.14988."                 # префикс sysObjectID устройств MikroTik


def is_mikrotik(sysobjectid: str | None, model: str | None = None,
                sysdescr: str | None = None) -> bool:
    """MikroTik (и RouterOS, и SwOS) — у них таблицы интерфейсов надо читать GETNEXT.

    GETBULK у этих устройств залипает: таблица из ШЕСТИ строк отвечает 6,6 с (первый запрос
    пропадает, ждём таймаут, повтор проходит), а обычный обход GETNEXT отдаёт те же строки за
    0,2 с — замер 14.10.2026 на .88.110 и .88.142 (33 раза). Поднимать таймаут бесполезно:
    с 10 с тот же запрос идёт 20,6 с. Таблицы интерфейсов у MikroTik маленькие (6–30 строк),
    поэтому GETNEXT здесь дешевле; большие таблицы (FDB) остаются на GETBULK.
    """
    if str(sysobjectid or "").startswith(MIKROTIK_PEN):
        return True
    # sysObjectID приходит не всегда (у офлайн-устройств пусто) — тогда смотрим модель и sysDescr.
    text = f"{model or ''} {sysdescr or ''}".lower()
    return "mikrotik" in text or "swos" in text


async def cisco_vlans(ip: str, community: str, version: int = 2,
                      timeout: float = 3.0) -> list[int]:
    """Номера VLAN у Cisco. Служебные (1002–1005) пропускаем — в них абонентов не бывает."""
    rows, _err = await snmp_table(ip, community, CISCO_VTP_VLAN_NAME, version,
                                  timeout=timeout, max_rows=2000)
    vlans = []
    for oid, _value in rows:
        ints = _oid_ints(oid)
        if ints and 1 <= ints[-1] <= 4094 and ints[-1] not in (1002, 1003, 1004, 1005):
            vlans.append(ints[-1])
    return sorted(set(vlans))


async def cisco_fdb(ip: str, community: str, version: int = 2,
                    up_ports: set | None = None, timeout: float = 4.0) -> tuple[dict, str | None]:
    """Таблица MAC со всех VLAN: {mac: (порт моста, vlan)}.

    Если один и тот же адрес виден и на магистрали, и на абонентском порту — оставляем
    абонентский порт: именно он и есть точка подключения.
    """
    up_ports = up_ports or set()
    vlans = await cisco_vlans(ip, community, version, timeout) or [1]
    merged: dict = {}
    err: str | None = None
    for vlan in vlans:
        comm_vlan = f"{community}@{vlan}"
        rows, e = await snmp_table(ip, comm_vlan, BASE_OIDS["fdb_d_port"], version,
                                   timeout=timeout, max_rows=40000)
        if e and not rows:
            err = e
        # Карта «номер порта моста -> ifIndex» у Cisco тоже своя на каждый VLAN
        # (в служебном VLAN в ней всего пара строк) — иначе все адреса попадали бы «в никуда».
        base_rows, _be = await snmp_table(ip, comm_vlan, BASE_OIDS["bridge_port_ifindex"], version,
                                          timeout=timeout, max_rows=2000)
        base_map = parse_table(base_rows)
        vlan_fdb, _term = translate_fdb_ports(parse_fdb(rows, False), base_map)
        for mac, (port, _v) in vlan_fdb.items():
            prev = merged.get(mac)
            if prev is None:
                merged[mac] = (port, vlan)
                continue
            # Приоритет: настоящий абонентский порт > порт-магистраль > «порт неизвестен» (0).
            # Записи из служебного VLAN, которых нет в его карте портов, порта не имеют —
            # иначе рабочий адрес абонента подменялся бы пустым местом.
            def rank(p: int) -> int:
                return 2 if p not in up_ports and p else (1 if p in up_ports else 0)
            if rank(port) > rank(prev[0]):
                merged[mac] = (port, vlan)
    return merged, err


async def snmp_walk(ip: str, community: str, oid: str, version: int = 2,
                    timeout: float = 2.0, retries: int = 1, max_rows: int = 40000):
    """Обход поддерева. Возвращает (строки [(oid, value)], ошибка|None)."""
    api = _hlapi()
    mp = 1 if version == 2 else 0
    engine = _engine()
    rows, err = [], None
    try:
        target = await api["UdpTransportTarget"].create((ip, 161), timeout=timeout, retries=retries)
        iterator = api["walk_cmd"](
            engine, api["CommunityData"](community, mpModel=mp), target, api["ContextData"](),
            api["ObjectType"](api["ObjectIdentity"](oid)), lexicographicMode=False,
            lookupMib=False,
        )
        async for error_indication, error_status, error_index, var_binds in iterator:
            if error_indication:
                err = str(error_indication)
                break
            if error_status:
                err = error_status.prettyPrint()
                break
            for var_bind in var_binds:
                rows.append((str(var_bind[0]), _pretty(var_bind[1])))
                if len(rows) >= max_rows:
                    return rows, err
    except Exception as exc:  # сеть/парсинг
        err = f"{type(exc).__name__}: {exc}"
    finally:
        # Движок общий на процесс (см. _engine): закрывать его нельзя — иначе
        # следующий обход в этом же процессе получит уже погашенный диспетчер.
        pass
    return rows, err


async def snmp_bulkwalk(ip: str, community: str, oid: str, version: int = 2,
                        timeout: float = 3.0, retries: int = 1, max_rows: int = 40000,
                        max_repetitions: int = 25):
    """Обход поддерева через GETBULK (snmpbulkwalk). В разы быстрее обычного walk."""
    api = _hlapi()
    engine = _engine()
    rows: list[tuple[str, str]] = []
    err = None
    base = oid.lstrip(".")
    base_ints = _oid_ints(base)
    try:
        target = await api["UdpTransportTarget"].create((ip, 161), timeout=timeout, retries=retries)
        auth = api["CommunityData"](community, mpModel=1)
        context = api["ContextData"]()
        cur = base
        while True:
            error_indication, error_status, _, var_binds = await api["bulk_cmd"](
                engine, auth, target, context, 0, max_repetitions,
                api["ObjectType"](api["ObjectIdentity"](cur)),
                # lookupMib=False: символьные имена из MIB нам не нужны, а на каждый
                # varbind pysnmp искал имя по дереву MIB — это была заметная часть нагрузки.
                lookupMib=False,
            )
            if error_indication:
                err = str(error_indication)
                break
            if error_status:
                err = error_status.prettyPrint()
                break
            done = False
            for var_bind in var_binds:
                o = str(var_bind[0])
                v = _pretty(var_bind[1])
                ints = _oid_ints(o)
                if not ints or ints[:len(base_ints)] != base_ints:
                    done = True
                    break
                if v.startswith("No Such") or v.endswith("endOfMibView"):
                    done = True
                    break
                rows.append((o, v))
                if len(rows) >= max_rows:
                    return rows, err
            if done or not var_binds:
                break
            nxt = str(var_binds[-1][0])
            if nxt == cur:
                break
            cur = nxt
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    finally:
        # Движок общий на процесс (см. _engine): закрывать его нельзя — иначе
        # следующий обход в этом же процессе получит уже погашенный диспетчер.
        pass
    return rows, err


async def snmp_table(ip: str, community: str, oid: str, version: int = 2, **kw):
    """Обход таблицы: GETBULK (быстро), при неудаче — обычный walk."""
    if version == 2:
        rows, err = await snmp_bulkwalk(ip, community, oid, version, **kw)
        if rows or not err:
            return rows, err
        return await snmp_walk(ip, community, oid, version, **kw)
    return await snmp_walk(ip, community, oid, version, **kw)


async def snmp_get_many(ip: str, community: str, oids: list[str], chunk: int = 25,
                        version: int = 2, timeout: float = 5.0, retries: int = 1) -> dict:
    """Спрашивает значения для списка OID порциями. Возвращает {oid: значение}.

    Нужен там, где таблица приходит вразнобой и обход обрывается: мы просто спрашиваем нужные
    строки по именам. Чужие/несуществующие OID отбрасываются — по ним вернётся «нет записи».
    """
    out: dict = {}
    for i in range(0, len(oids), chunk):
        data, _err = await snmp_get(ip, community, oids[i:i + chunk], version=version,
                                    timeout=timeout, retries=retries)
        for oid, val in data.items():
            if str(val).startswith("No Such") or str(val).endswith("endOfMibView"):
                continue
            out[oid] = val
    return out


async def snmp_get(ip: str, community: str, oids: list[str], version: int = 2,
                   timeout: float = 2.0, retries: int = 1):
    """Опрос скаляров. Возвращает ({oid: value}, ошибка|None)."""
    api = _hlapi()
    mp = 1 if version == 2 else 0
    engine = _engine()
    out, err = {}, None
    try:
        target = await api["UdpTransportTarget"].create((ip, 161), timeout=timeout, retries=retries)
        error_indication, error_status, _, var_binds = await api["get_cmd"](
            engine, api["CommunityData"](community, mpModel=mp), target, api["ContextData"](),
            *[api["ObjectType"](api["ObjectIdentity"](o)) for o in oids],
            lookupMib=False,
        )
        if error_indication:
            err = str(error_indication)
        elif error_status:
            err = error_status.prettyPrint()
        else:
            for var_bind in var_binds:
                out[str(var_bind[0])] = _pretty(var_bind[1])
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    finally:
        # Движок общий на процесс (см. _engine): закрывать его нельзя — иначе
        # следующий обход в этом же процессе получит уже погашенный диспетчер.
        pass
    return out, err


# ------------------------------------------------------------------ разбор

def mac_from_ints(nums: list[int]) -> str:
    return ":".join(f"{b:02X}" for b in nums[-6:])


def parse_fdb(rows: list[tuple[str, str]], vlan_table: bool) -> dict[str, tuple[int, int]]:
    """Из строк dot1q/dot1d-FDB делает {mac: (if_index, vlan)}."""
    result: dict[str, tuple[int, int]] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 6 or not value.isdigit():
            continue
        if vlan_table and len(ints) >= 7:
            vlan = ints[-7]
            mac = mac_from_ints(ints[-6:])
        else:
            vlan = 0
            mac = mac_from_ints(ints[-6:])
        if_index = int(value)
        result[mac] = (if_index, vlan)
    return result


def to_int(value, default=None):
    """«Timeticks: (123456) 0:20:34.56», «0x78000000» или «12» -> 123456 / 2013265920 / 12.

    Разные вендоры отдают счётчики по-разному: у C-Data скорость медного порта
    приходит битовой маской в шестнадцатеричном виде, и обычный поиск числа
    разбирал «0x78000000» как 0 — из-за этого скорость не определялась.
    """
    if value is None or value == "":
        return default
    if isinstance(value, int):
        return value
    text = str(value)
    m = re.search(r"0x([0-9a-fA-F]+)", text)
    if m:
        return int(m.group(1), 16)
    m = re.search(r"\((\d+)\)", text)
    if m:
        return int(m.group(1))
    m = re.search(r"-?\d+", text)
    return int(m.group(0)) if m else default


def parse_table(rows: list[tuple[str, str]]) -> dict[int, str]:
    """ifXxxx таблицы -> {ifIndex: значение}. Индекс — последний элемент OID."""
    out: dict[int, str] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if ints:
            out[ints[-1]] = value
    return out


def parse_alias_ports(uplink: str) -> set[int]:
    """'25,26,27,28' -> {25,26,27,28} (порты аплинка в терминах старой базы)."""
    out = set()
    for chunk in re.split(r"[,\s;]+", uplink or ""):
        if chunk.strip().isdigit():
            out.add(int(chunk.strip()))
    return out


def usage_for_port(if_index: int, uplink: set[int], if_name: str, if_descr: str) -> str:
    if if_index in uplink:
        return "uplink"
    text = f"{if_name or ''} {if_descr or ''}".lower()
    if "pon" in text or "epon" in text or "gpon" in text:
        return "pon"
    if "trunk" in text or "agg" in text:
        return "uplink"
    if "cpu" in text or "mgmt" in text or "management" in text or "loopback" in text:
        return "service"
    return "abonent"


# ---------------------------------------------------------------- PON / OLT
# Вендорские OID взяты из старого биллинга (class/class.api.php), у OLT обычная
# 802.1D/802.1Q FDB пустая — MAC-и ONU лежат в вендорском дереве. Профиль подбирается
# автоматически: пробуем по очереди, берём тот, где нашлись ONU.

OLT_PROFILES: dict[str, dict] = {
    "cdata_fd1xxx": {
        "title": "OLT C-Data FD1xxxS (EasyPath)",
        "onu_mac": "1.3.6.1.4.1.17409.2.3.4.1.1.7",
        "onu_status": "1.3.6.1.4.1.17409.2.3.4.1.1.8",
        "fdb": "1.3.6.1.4.1.34592.1.3.100.12.2.1.1.3",
        "fdb_format": "cdata",
        "port_status": "1.3.6.1.4.1.17409.2.3.3.1.1.5",
        "port_descr": "1.3.6.1.4.1.17409.2.3.3.1.1.21",
    },
    "cdata_fd1108s": {
        "title": "OLT C-Data FD1108S",
        "onu_mac": "1.3.6.1.4.1.34592.1.3.4.1.1.7.1",
        "onu_status": "1.3.6.1.4.1.34592.1.3.4.1.1.11.1",
        "fdb": "1.3.6.1.4.1.34592.1.3.3.16.1.3.1",
        "fdb_format": "fd1108s",
    },
    "cdata_fd16xxs": {
        "title": "OLT C-Data FD16xxS (GPON, ONU по серийнику)",
        "onu_mac": "1.3.6.1.4.1.17409.2.8.4.1.1.3",
        "onu_status": "1.3.6.1.4.1.17409.2.8.4.1.1.7",
        "fdb": "1.3.6.1.4.1.17409.2.3.2.4.2.1.4",
        "fdb_format": "cdata",
    },
    "zte_c320": {
        "title": "OLT ZTE C320",
        "onu_mac": "1.3.6.1.4.1.3902.1012.3.28.1.1.5",
        "onu_status": "1.3.6.1.4.1.3902.1012.3.28.2.1.4",
        "fdb": "1.3.6.1.4.1.3902.1015.6.1.3.1.5.1",
        "fdb_format": "zte",
    },
    "bdcom_epon": {
        "title": "OLT BDCOM (EPON)",
        "onu_mac": "1.3.6.1.4.1.3320.101.10.1.1.3",
        "fdb": "1.3.6.1.4.1.3320.152.1.1.1",
        "fdb_format": "bdcom",
    },
}
OLT_TRY_ORDER = ["cdata_fd1xxx", "cdata_fd16xxs", "cdata_fd1108s", "zte_c320", "bdcom_epon"]


def mac_key_value(value: str | None) -> str:
    """MAC без разделителей (AABBCCDDEEFF) — для сравнения в любом написании."""
    return "".join(ch for ch in str(value or "").upper() if ch in "0123456789ABCDEF")


def digits_only(value: str | None) -> str:
    """Только цифры значения — для сравнения телефонов и лицевых счетов («+7 921 …» = «7921…»).

    Считать на стороне SQL нечем: функции нормализации в sqlite нет, а скан 7 тысяч строк
    на каждом запросе — лишняя работа. Поэтому при записи в базу кладём ещё и цифровую копию.
    """
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def name_key(value: str | None) -> str:
    """ФИО/адрес без разделителей и регистра — чтобы сравнение не зависело от формата записи."""
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def mac_from_value(value: str) -> str | None:
    """MAC-адрес из значения SNMP: '0xe0e8e6043ccb', '0x44423139b34f9eee' или 'AA:BB:..'."""
    v = (value or "").strip().strip('"').lower()
    if v.startswith("0x"):
        h = "".join(ch for ch in v[2:] if ch in "0123456789abcdef")
        if len(h) >= 12:
            h = h[-12:]  # у ZTE впереди префикс серийника
            return ":".join(h[i:i + 2] for i in range(0, 12, 2)).upper()
        return None
    if len(v) == 17 and v.count(":") == 5:
        return v.upper()
    return None


# --- ZTE C320 и C-Data FD1108S: пересчёт индексов ONU -----------------------------------------
# C-Data FD1108S: таблица «номер записи в таблице MAC -> номер ONU на порту».
CDATA_FD1108S_PORT_MAP = "1.3.6.1.4.1.34592.1.3.3.16.1.4"
ZTE_ONU_TABLE_BASE = 0x10010000     # база индекса таблицы ONU: 0x10010000 + порт*0x100
ZTE_MAC_ONU_BASE = 0xA0000000       # база индекса в таблице MAC: + (порт-1)*0x10000 + ONU*0x100


def zte_onu_key(port: int, onu: int) -> int:
    """Единый ключ ONU для базы: тот же вид, что в таблице MAC OLT.

    По нему адрес клиента из таблицы MAC сходится с записью ONU, и в карточке видно,
    за каким терминалом сидит абонент.
    """
    return ZTE_MAC_ONU_BASE | (((port - 1) & 0xFF) << 16) | ((onu & 0xFF) << 8)


def zte_onu_from_mac_index(idx: int) -> tuple[int, int] | None:
    """Индекс из таблицы MAC OLT -> (порт, номер ONU)."""
    if idx < ZTE_MAC_ONU_BASE or idx == 0xF1000001:
        return None
    port = ((idx >> 16) & 0xFF) + 1
    onu = (idx >> 8) & 0xFF
    if not (1 <= port <= 64) or onu < 1:
        return None
    return port, onu


def zte_onu_from_mac_table_index(idx: int) -> tuple[int, int] | None:
    """Индекс из таблицы MAC ZTE -> (сквозной номер PON-порта, номер терминала).

    От таблицы ONU (3.28.1.1) отличается нумерацией: здесь номер терминала считается
    С НУЛЯ, а в таблице ONU — с единицы. Проверено на живой OLT 13.10.2026 сверкой с
    консолью: адрес терминала 14:6 (`show mac gpon onu gpon-onu_1/1/14:6`) лежит по
    индексу 0xA00D0500, терминала 14:1 — по 0xA00D0000. Без прибавления единицы каждый
    адрес уезжает на предыдущий терминал, и в карточке выходит «терминал выключен,
    а устройства за ним в сети». Младший байт индекса — не номер терминала (там порт UNI),
    номер читаем из битов 8–15.
    """
    if idx < ZTE_MAC_ONU_BASE or idx == 0xF1000001:
        return None
    port = ((idx >> 16) & 0xFF) + 1
    onu = ((idx >> 8) & 0xFF) + 1
    if not (1 <= port <= 64) or not (1 <= onu <= 128):
        return None
    return port, onu


def zte_port_slot(global_port: int) -> tuple[int, int]:
    """Сквозной номер PON-порта -> (полка, порт): у C320 по 16 портов на полку."""
    return (global_port - 1) // 16 + 1, (global_port - 1) % 16 + 1


def zte_onu_from_table_index(base: int, onu: int) -> tuple[int, int] | None:
    """Индекс таблицы ONU ZTE -> (сквозной номер PON-порта, номер ONU).

    База = 0x10<<24 | полка<<16 | порт<<8 (например 0x10010100 — полка 1, порт 1;
    0x10020100 — полка 2, порт 1). Сквозной номер нужен, чтобы совпасть с ключом
    из таблицы MAC, где нумерация продолжается со следующей полки (17, 18, …).
    """
    if base < ZTE_ONU_TABLE_BASE or (base >> 24) != 0x10:
        return None
    slot, port = (base >> 16) & 0xFF, (base >> 8) & 0xFF
    if not (1 <= slot <= 16) or not (1 <= port <= 16) or not (1 <= onu <= 128):
        return None
    return (slot - 1) * 16 + port, onu


def parse_zte_onus(rows: list[tuple[str, str]]) -> dict[int, dict]:
    """Таблица ONU ZTE -> {единый ключ: {serial, port, onu}}.

    Серийник лежит в 8-байтовом поле, и это НЕ MAC-адрес: первые байты — ASCII-префикс
    («DB19»), остальные — продолжение серийника. Раньше мы показывали из него мусорный MAC.
    """
    out: dict[int, dict] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 2:
            continue
        place = zte_onu_from_table_index(ints[-2], ints[-1])
        if not place:
            continue
        port, onu_no = place
        raw = _pretty(value).strip()
        serial = ""
        if raw.startswith("0x") and len(raw) == 18:
            # Первые 4 байта — ASCII-префикс серийника («DB19»), остальные — его продолжение
            # в шестнадцатеричном виде: получается привычный серийник вида DB19B34F9EEE.
            data = bytes.fromhex(raw[2:])
            serial = data[:4].decode("ascii", "replace") + data[4:].hex().upper()
        elif raw and not raw.isdigit():
            serial = raw
        rec = out.setdefault(zte_onu_key(port, onu_no), {})
        if serial:
            rec["serial"] = serial
        rec["port"], rec["onu"] = port, onu_no
    return out


def parse_zte_numbers(rows: list[tuple[str, str]]) -> dict[int, int]:
    """Числовые значения из таблиц ZTE -> {единый ключ: число} (оптика, расстояние)."""
    out: dict[int, int] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 2:
            continue
        place = zte_onu_from_table_index(ints[-2], ints[-1])
        if not place:
            continue
        txt = _pretty(value).strip()
        if txt.lstrip("-").isdigit():
            out[zte_onu_key(*place)] = int(txt)
    return out


def parse_zte_aliases(rows: list[tuple[str, str]]) -> dict[int, str]:
    """Алиас ONU («ONU-1:8») -> {единый ключ: алиас}."""
    out: dict[int, str] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 2:
            continue
        place = zte_onu_from_table_index(ints[-2], ints[-1])
        if not place:
            continue
        txt = _pretty(value).strip()
        if txt:
            out[zte_onu_key(*place)] = txt
    return out


def parse_zte_status(rows: list[tuple[str, str]]) -> dict[int, int]:
    """Состояние ONU ZTE -> {единый ключ: код}. Индекс тот же, что в таблице ONU."""
    out: dict[int, int] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 2:
            continue
        place = zte_onu_from_table_index(ints[-2], ints[-1])
        if not place:
            continue
        txt = _pretty(value).strip()
        if txt.lstrip("-").isdigit():
            out[zte_onu_key(*place)] = int(txt)
    return out


def zte_onu_place(index: int, ports) -> tuple[str | None, int | None]:
    """Место ONU на ZTE: имя PON-порта и номер терминала на нём."""
    place = zte_onu_from_mac_index(index)
    if not place:
        return None, None
    port, onu = place
    slot, local = zte_port_slot(port)
    for if_index, if_name in ports:
        name = str(if_name or "").strip().lower()
        if name.endswith(f"/{local}") and f"/{slot}/" in name and ("gpon" in name or "epon" in name):
            return str(if_name).strip(), onu
    return f"gpon_1/{slot}/{local}", onu


def fd1108s_key(port: int, onu: int) -> int:
    """Единый ключ терминала FD1108S: порт и номер ONU в одном числе.

    Номер ONU на порту не больше 128, поэтому порт*1000 не пересекается с номером.
    """
    return int(port) * 1000 + int(onu)


def parse_fd1108s_column(rows, kind: str = "int") -> dict:
    """Столбец таблицы ONU FD1108S -> {единый ключ: значение}.

    Индекс здесь из четырёх чисел (столбец, слот, порт, номер ONU) — обычный разбор
    по последнему числу сваливает терминалы всех портов в один список.
    """
    out: dict = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 2:
            continue
        key = fd1108s_key(ints[-2], ints[-1])
        if kind == "mac":
            v = mac_from_value(value)
        elif kind == "int":
            t = _pretty(value).strip()
            v = int(t) if t.lstrip("-").isdigit() else None
        else:
            v = _pretty(value).strip() or None
        if v is not None:
            out[key] = v
    return out


def parse_onu_macs(rows: list[tuple[str, str]]) -> dict[int, str]:
    """{индекс ONU: MAC ONU}."""
    out: dict[int, str] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        mac = mac_from_value(value)
        if ints and mac:
            out[ints[-1]] = mac
    return out


def serial_from_value(value: str) -> str | None:
    """Серийник ONU у GPON C-Data: 0x485754436a1f4150 -> 'HWTC6A1F4150'.

    Значение = 4 ASCII-байта префикса серийника + 4 байта серийного номера.
    """
    v = (value or "").strip().strip('"').lower()
    if not v.startswith("0x"):
        return None
    h = "".join(ch for ch in v[2:] if ch in "0123456789abcdef")
    if len(h) != 16:
        return None
    try:
        prefix = bytes.fromhex(h[:8]).decode("ascii")
    except UnicodeDecodeError:
        return None
    if not prefix.isprintable() or not prefix.isalnum():
        return None
    return f"{prefix.upper()}{h[8:].upper()}"


def parse_onu_serials(rows: list[tuple[str, str]]) -> dict[int, str]:
    """{индекс ONU: серийник} — только для тех, у кого он есть (GPON)."""
    out: dict[int, str] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        serial = serial_from_value(value)
        if ints and serial:
            out[ints[-1]] = serial
    return out


def parse_onu_status(rows: list[tuple[str, str]]) -> dict[int, int]:
    out: dict[int, int] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if ints and value.strip().lstrip("-").isdigit():
            out[ints[-1]] = int(value)
    return out


def parse_olt_fdb(rows: list[tuple[str, str]], fmt: str,
                  port_map_rows: list[tuple[str, str]] | None = None
                  ) -> dict[str, tuple[int, int]]:
    """FDB на OLT -> {mac: (индекс ONU/порта, vlan)}.

    cdata:   индекс = [vlan?, mac6..., порт], значение = индекс ONU (напр. 2^24 + N)
    zte:     индекс = [индекс ONU, vlan, mac6...], значение = статус
    fd1108s: индекс = [порт, номер записи], значение = MAC клиента; какая это ONU —
             во второй таблице (port_map_rows), поэтому её надо передать сюда.
    """
    out: dict[str, tuple[int, int]] = {}
    if fmt == "fd1108s":
        onu_of: dict[tuple[int, int], int] = {}
        for oid, value in (port_map_rows or []):
            ints = _oid_ints(oid)
            t = str(value).strip()
            if len(ints) >= 2 and t.isdigit():
                onu_of[(ints[-2], ints[-1])] = int(t)
        for oid, value in rows:
            ints = _oid_ints(oid)
            if len(ints) < 2:
                continue
            mac = mac_from_value(value)
            onu = onu_of.get((ints[-2], ints[-1]))
            if mac and onu:
                out[mac] = (fd1108s_key(ints[-2], onu), 0)
        return out
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 7 or not value.strip().lstrip("-").isdigit():
            continue
        if fmt == "zte" and len(ints) >= 8:
            mac = mac_from_ints(ints[-6:])
            # [индекс ONU, vlan, mac…]. Индекс приводим к единому ключу ONU: у ZTE в таблице
            # MAC номер терминала считается с нуля (см. zte_onu_from_mac_table_index), иначе
            # адрес попадает на предыдущий терминал — «выключен, а устройства за ним в сети».
            place = zte_onu_from_mac_table_index(ints[-8])
            out[mac] = (zte_onu_key(*place) if place else ints[-8], ints[-7])
        elif fmt == "cdata":
            mac = mac_from_ints(ints[-7:-1])
            out[mac] = (int(value), 0)
        else:
            mac = mac_from_ints(ints[-6:])
            out[mac] = (int(value), 0)
    return out


# Предприятия (pen) производителей в sysObjectID: по ним профиль определяется точнее,
# чем по тексту sysDescr — тексты вендоры меняют от прошивки к прошивке.
VENDOR_PENS = {
    "171": "dlink", "14988": "mikrotik", "11": "hp", "2011": "huawei",
    "17409": "olt", "34592": "olt", "3902": "olt", "3320": "olt", "8886": "olt",
    "40418": "snr", "27514": "snr",     # SNR-S29xx и Qtech QSW
}

VENDOR_WORDS = [
    ("dlink", ("d-link", "dlink", "des-", "dgs-", "dcs-", "swos")),
    ("mikrotik", ("routeros", "mikrotik")),
    ("hp", ("procurve", "provision", "hewlett", "aruba")),
    ("huawei", ("huawei", "quidway", "vrp")),
    ("olt", ("cdata", "c-data", "epon", "gpon", "olt", "bdcom", "zte", "fd1", "fd2", "ont")),
    ("snr", ("snr-s", "qsw-", "qtech", "snr-")),
]


def clean_snmp_text(value, limit: int | None = None) -> str:
    """Текст из SNMP -> читаемая строка.

    Часть прошивок отдаёт sysName/sysDescr шестнадцатеричным дампом («0x48502056…» —
    это «HP V…»), иногда с префиксом «SNMP». В списке устройств такие имена выглядели
    мусором. Декодируем дамп, выкидываем управляющие символы, оставляем первую строку.
    """
    text = str(value or "").strip()
    if not text:
        return ""

    def decode(match: re.Match) -> str:
        hx = match.group(1)
        if len(hx) % 2:
            hx = hx[:-1]
        try:
            raw = bytes.fromhex(hx)
        except ValueError:
            return match.group(0)
        dec = raw.decode("utf-8", "replace")
        printable = sum(1 for ch in dec if ch.isprintable() or ch in "\r\n\t")
        if printable < max(1, int(len(dec) * 0.75)):
            return match.group(0)
        return dec

    text = re.sub(r"0x([0-9A-Fa-f]{16,})", decode, text)
    text = text.replace("\r", "\n")
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    text = lines[0] if lines else ""
    text = re.sub(r"\s+", " ", text).strip()
    # «SNMP» перед текстом — служебный префикс, в имени он не нужен
    text = re.sub(r"^SNMP(?=[A-Z0-9])", "", text).strip()
    return text[:limit].strip() if limit else text


def device_name_hint(sysname: str | None, descr: str | None) -> str:
    """Короткое имя устройства для списка: модель, а не вся строка версии.

    «HP V1910-24G Switch Software, Version 5.20 …» -> «HP V1910-24G Switch Software»,
    «Cisco IOS Software, C3550 Software …» -> «Cisco IOS Software».
    """
    for candidate in (clean_snmp_text(sysname), clean_snmp_text(descr)):
        if len(candidate) < 9:
            continue
        if candidate.lower() in ("d-link", "dlink", "hp", "hpe", "switch", "snmp", "olt"):
            continue
        parts = [p.strip() for p in candidate.split(",")]
        head = parts[0]
        use = head if len(head) >= 9 else candidate
        # «Cisco IOS Software, C3550 Software (…), Version 12.2» -> «Cisco IOS Software C3550»:
        # модель из второй части полезнее, чем строка версии.
        if use.lower().endswith("software") and len(parts) > 1:
            token = parts[1].split()[0] if parts[1].split() else ""
            if token and len(token) <= 20 and any(ch.isdigit() for ch in token):
                use = f"{use} {token}"
        # «… Switch Software Version 5.20» — хвост с версией в списке устройств не нужен
        use = re.split(r"\s+[Vv]ersion\s+", use)[0].strip()
        return use[:56].strip()
    return ""


def detect_profile(sys_descr: str | None, sys_name: str | None, sys_objectid: str | None) -> str:
    """Профиль устройства по SNMP. Сначала sysObjectID, затем слова в sysDescr/sysName.

    Профиль нужен, чтобы знать, какими OID снимать MAC-таблицу и PON: руками его
    выставлять не надо, при опросе подтянется сам.
    """
    oid = str(sys_objectid or "")
    if oid.startswith("1.3.6.1.4.1."):
        pen = oid.split(".")[6] if len(oid.split(".")) > 6 else ""
        if pen in VENDOR_PENS:
            return VENDOR_PENS[pen]
    text = f"{sys_descr or ''} {sys_name or ''}".lower()
    for code, words in VENDOR_WORDS:
        if any(w in text for w in words):
            return code
    return "generic"

# --- дополнительные поля ONU (расстояние, аптайм, оптика, медный порт) ---------------
# OID найдены разведкой по вендорским MIB (NSCRTV-FTTX-EPON-MIB / -GPON-MIB / FD-ONU-MIB)
# и подтверждены живыми значениями. Последний компонент OID — индекс ONU.
# Множители у C-Data: оптика и температура — сотые доли (centi-dBm / centi-°C).
ONU_EXTRA: dict[str, dict[str, str]] = {
    "cdata_fd1xxx": {
        "distance": "1.3.6.1.4.1.17409.2.3.4.1.1.15",
        "uptime": "1.3.6.1.4.1.17409.2.3.4.1.1.18",
        "firmware": "1.3.6.1.4.1.17409.2.3.4.1.1.13",
        "onu_name": "1.3.6.1.4.1.17409.2.3.4.1.1.26",
        "rx_power": "1.3.6.1.4.1.17409.2.3.4.2.1.4",
        "tx_power": "1.3.6.1.4.1.17409.2.3.4.2.1.5",
        "temperature": "1.3.6.1.4.1.17409.2.3.4.2.1.8",
        "copper_status": "1.3.6.1.4.1.17409.2.3.5.1.1.5",
        "copper_speed": "1.3.6.1.4.1.17409.2.3.5.1.1.7",
        # Причина последнего отключения терминала. У моделей 1204S/1208S/1216S это отдельная
        # таблица C-Data (тот же OID, что читает старый биллинг для типов 154–156), а не столбец
        # таблицы ONU: строк столько же, сколько терминалов, индекс — индекс ONU. Значение
        # остаётся и после того, как терминал вернулся, — это причина последнего отключения.
        "last_down": "1.3.6.1.4.1.34592.1.3.100.12.3.1.1.7",
    },
    "cdata_fd16xxs": {
        "distance": "1.3.6.1.4.1.17409.2.8.4.1.1.9",
        "uptime": "1.3.6.1.4.1.17409.2.8.4.1.1.13",
        "firmware": "1.3.6.1.4.1.17409.2.8.4.2.1.2",
        "rx_power": "1.3.6.1.4.1.17409.2.8.4.4.1.4",
        "tx_power": "1.3.6.1.4.1.17409.2.8.4.4.1.5",
        "temperature": "1.3.6.1.4.1.17409.2.8.4.4.1.8",
        "copper_status": "1.3.6.1.4.1.17409.2.8.5.1.1.5",
        "copper_speed": "1.3.6.1.4.1.17409.2.8.5.1.1.6",
        # Причина последнего отключения: столбец 103 — текст («dying-gasp»), 102 — время записи.
        "last_down": "1.3.6.1.4.1.17409.2.8.4.1.1.103",
        "last_down_at": "1.3.6.1.4.1.17409.2.8.4.1.1.102",
    },
    "zte_c320": {
        # Проверено на C320 (.150/.151): расстояние в метрах, оптика в тысячных долях дБм.
        "distance": "1.3.6.1.4.1.3902.1012.3.11.4.1.2",
        "rx_power": "1.3.6.1.4.1.3902.1015.1010.11.2.1.2",
    },
    "cdata_fd1108s": {
        "distance": "1.3.6.1.4.1.34592.1.3.4.1.1.13",
        # Уровень приёма ONU: столбец 36 отдаёт линейную величину, дБм считает
        # core.dbm_from_raw_mw (формула 10·log10(v)−40 — та же, что в старом биллинге).
        "rx_power_raw": "1.3.6.1.4.1.34592.1.3.4.1.1.36",
        # Медный порт ONU: onuUniPortTable = { slot, olt, onu, uniPort } (FD-ONU-MIB)
        "copper_status": "1.3.6.1.4.1.34592.1.3.4.3.1.3",   # uniPortLink: 1 — линк, 2 — нет
        "copper_speed": "1.3.6.1.4.1.34592.1.3.4.3.1.5",    # uniPortSpeed: 1/2/3 = 10/100/1000
        "copper_duplex": "1.3.6.1.4.1.34592.1.3.4.3.1.6",   # uniPortDuplex: 1 — full
        # Причина последнего отключения — столбец 45 таблицы ONU (текст, время не отдаётся).
        # Внимание: у части прошивок (192.168.88.97) в этом же столбце лежит УРОВЕНЬ приёма
        # в сотых дБм (−2537), а не причина — числа причиной не считаем (core.onu_cause_text)
        # и используем их как запасной источник уровня.
        "last_down": "1.3.6.1.4.1.34592.1.3.4.1.1.45",
    },
    # ZTE C320 и BDCOM: расстояние, оптика и медный порт по SNMP не отдаются —
    # проверено обходом всего поддерева, слоты намеренно не заполнены.
}


# Как из индекса ONU получить место терминала на OLT. Индекс ONU — служебное число из
# таблицы OLT, а не «номер терминала»: у C-Data EPON это (слот<<24)|(ifIndex PON-порта<<8)|номер
# ONU, у C-Data GPON — 0x00480000|((номер порта-1)<<12)|номер ONU. Проверено на живых OLT:
# расшифровка совпадает с таблицей интерфейсов у всех EPON-моделей и у GPON FD16xxS.
# Без расшифровки один и тот же ONU показывался дважды: в списке портов (как pon0/0/1:2) и в
# списке ONU (как 16780550).
ONU_INDEX_RULES: dict[str, str] = {
    "cdata_fd1xxx": "ifindex_port",
    "cdata_fd1108s": "port_pair",
    "cdata_fd16xxs": "cdata_gpon",
}


def ticks_to_seconds(value) -> int | None:
    """sysUpTime (TimeTicks, сотые доли секунды) -> секунды.

    В MIB-II sysUpTime измеряется в сотых долях секунды, а в интерфейсе значение
    трактовалось как секунды — аптайм выглядел в 100 раз больше реального.
    """
    n = to_int(value, None)
    if n is None or n < 0:
        return None
    return n // 100


def onu_uptime(value) -> int | None:
    """Аптайм ONU в секундах.

    Часть прошивок (например C-Data FD1608S) отдаёт счётчик, близкий к 2^32 — это
    «значение не инициализировано», а не 136 лет работы. Такие отбрасываем, иначе в
    карточке получалось «работает 49710 дн».
    """
    n = to_int(value, None)
    if n is None or n <= 0 or n > 4_000_000_000:
        return None
    return n


def parse_onu_marks(text: str | None) -> list[tuple[int, int]]:
    """«5:41, pon0/0/6:2» → [(5, 41), (6, 2)]. Берём два последних числа в куске."""
    out: list[tuple[int, int]] = []
    for part in re.split(r"[,;\s]+", (text or "").strip()):
        nums = re.findall(r"\d+", part)
        if len(nums) < 2:
            continue
        pair = (int(nums[-2]), int(nums[-1]))
        if pair not in out:
            out.append(pair)
    return out


def onu_uplink_indexes(conn, device_id: int) -> set[int]:
    """Индексы ONU из `devices.onu_uplink`. Не найденный терминал — пусто."""
    try:
        row = conn.execute("SELECT onu_uplink FROM devices WHERE id=?", (device_id,)).fetchone()
    except sqlite3.OperationalError:
        return set()                        # колонки ещё нет
    pairs = parse_onu_marks(row[0] if row else "")
    if not pairs:
        return set()
    out: set[int] = set()
    for idx, pon_port, onu_no in conn.execute(
            "SELECT onu_index, pon_port, onu_no FROM onus WHERE device_id=?", (device_id,)):
        if not pon_port or not onu_no:
            continue
        nums = re.findall(r"\d+", str(pon_port))
        if nums and (int(nums[-1]), int(onu_no)) in pairs:
            out.add(int(idx))
    return out


def onu_place(index: int, code: str, ports) -> tuple[str | None, int | None]:
    """Место ONU на OLT: (имя PON-порта, номер ONU на этом порту).

    ports — список (if_index, if_name) физических портов устройства (без «:» в имени).
    Для профилей, где формула неизвестна (ZTE, BDCOM), вернёт (None, None) — номер
    терминала по индексу не восстановить, это надо делать отдельным опросом.
    """
    if code == "zte_c320" or (index >= ZTE_MAC_ONU_BASE and index != 0xF1000001):
        # ZTE: индекс прямо задаёт порт и номер терминала (см. zte_onu_place)
        return zte_onu_place(index, [(int(i), (n or "").strip()) for i, n in ports])
    rule = ONU_INDEX_RULES.get(code or "")
    phys = [(int(i), (n or "").strip()) for i, n in ports if n and ":" not in str(n)]
    if rule == "ifindex_port":
        port_if = (index >> 8) & 0xFF
        onu = index & 0xFF
        for if_index, name in phys:
            if if_index == port_if:
                return name, (onu or None)
        return (f"PON-порт #{port_if}" if port_if else None), (onu or None)
    if rule == "port_pair":
        # FD1108S: ключ — порт*1000 + номер ONU (см. fd1108s_key)
        port, onu = index // 1000, index % 1000
        for if_index, name in phys:
            if re.search(rf"GE-{port}$", name) or re.search(rf"[ /]{port}$", name):
                return name, (onu or None)
        return (f"PON-порт {port}" if port else None), (onu or None)
    if rule == "cdata_gpon":
        # C-Data GPON (FD16xxS): номер PON-порта закодирован в индексе ONU
        # (0x00480000 | ((порт-1) << 12) | номер), как и считал старый биллинг для типа 157.
        # Имя порта берём ТОЧНЫМ совпадением «gpon 0/0/<N>»: поиск по окончанию «…<N>» цеплял
        # абонентские порты самого OLT («ge 0/0/1»), и у портов 1–4 в карточке абонента
        # оказывался порт коммутатора терминала вместо PON-порта.
        pon = ((index & 0xF000) >> 12) + 1
        onu = index & 0xFFF
        want = f"gpon 0/0/{pon}"
        for _if_index, name in phys:
            if name.strip().lower() == want:
                return name, onu
        return want, onu
    return None, None


def onu_extra_values(rows) -> dict[int, str]:
    """Пары (OID, значение) -> {индекс ONU: значение}.

    Индекс ONU в этих таблицах стоит не всегда последним: у оптики он с хвостом
    `.0.0` (…4.2.1.4.<индекс ONU>.0.0), у расстояния — последним. Поэтому идём
    по индексу справа налево и берём первый ненулевой компонент.
    """
    out: dict[int, str] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        idx = next((c for c in reversed(ints) if c), None)
        if idx is None:
            continue
        out[idx] = str(value)
    return out


def onu_copper_values(rows) -> dict[int, str]:
    """Таблицы медного порта: индекс состоит из индекса ONU и номера порта.

    В индекс ONU попадает предпоследний компонент; из нескольких портов ONU
    оставляем тот, где есть линк, иначе первый по порядку.
    """
    out: dict[int, tuple[int, str]] = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 2:
            continue
        onu, link = ints[-2], to_int(value)
        # индекс ONU бывает и третьим с конца (FD1108S): пишем под обоими ключами
        for key in {ints[-2], ints[-3] if len(ints) >= 3 else ints[-2]}:
            cur = out.get(key)
            if cur is None or (link == 1 and cur[0] != 1):
                out[key] = (link, str(value))
    return {k: v[1] for k, v in out.items()}


# Причины отключения терминала у C-Data приходят текстом по-английски. Переводим те, что
# встречаются: значение «--» означает, что отключения не было — это не причина.
ONU_CAUSE_TEXT = {
    # Владелец: формулировка — просто «питание» (было «потеря питания» / «пропало питание»).
    "dying-gasp": "питание",
    "dyinggasp": "питание",
    "los": "потеря сигнала",
    "losi": "потеря сигнала",
    "lof": "потеря сигнала (LOF)",
    "lofi": "потеря сигнала (LOF)",
    "loss": "потеря сигнала",
    "power-off": "выключен",
    "reboot": "перезагрузка",
    "--": None,
    "-": None,
    "": None,
}


_CAUSE_WORD_RE = re.compile(r"[A-Za-z][A-Za-z\- ]{0,30}")


def onu_cause_text(raw) -> str | None:
    """«dying-gasp» -> «питание». Неизвестный текст отдаём как есть, пустое — None."""
    txt = str(raw or "").strip()
    if not txt:
        return None
    low = txt.lower()
    if low in ONU_CAUSE_TEXT:
        return ONU_CAUSE_TEXT[low]
    # Число причиной быть не может: часть прошивок в том же столбце отдаёт «0» или уровень
    # оптики вроде «-2455». Показать такое как причину отключения — соврать поддержке.
    # Пропускаем только слово-подобные значения: у «-2455» и «0» это уровень оптики и пустышка,
    # а «V2.1» — версия прошивки из соседнего столбца. Причина отключения цифр не содержит.
    if not _CAUSE_WORD_RE.fullmatch(txt):
        return None
    return txt


# Кто из семейств OLT вообще сообщает причину отключения терминала (проверено обходом таблиц):
#   yes   — есть отдельное поле с текстом причины;
#   state — причина видна только когда терминал не в работе (само состояние = причина);
#   no    — не сообщает ничего, прочерк в интерфейсе означал бы «мы не спросили», а это не так.
ONU_CAUSE_SUPPORT = {
    "cdata_fd16xxs": "yes",
    "cdata_fd1108s": "yes",
    "cdata_fd1xxx": "yes",     # модели 1204S/1208S/1216S: отдельная таблица причины
    "cdata_fd1xxx_c": "yes",
    "zte_c320": "state",
    "bdcom_epon": "no",
}


def onu_cause_note(pcode: str | None) -> str | None:
    """Текст-пояснение для пустой причины отключения (или None, если объяснять нечего)."""
    kind = ONU_CAUSE_SUPPORT.get(pcode or "")
    if kind == "no":
        return "OLT причину не сообщает"
    if kind == "state":
        return "OLT сообщает причину, только когда терминал отключён"
    return None


def parse_uni_port_values(rows, known: set, fd1108s: bool = False) -> dict:
    """Строки таблицы медных портов ONU -> {ключ ONU: значение}.

    Ключи у семейств разные, и это главная ловушка: у FD1108S индекс заканчивается номером
    UNI-порта, поэтому ключ ONU — третье и второе числа с конца (порт, номер ONU). У остальных
    C-Data индекс заканчивается парой «номер ONU, 0», и ключ ONU — третье с конца.

    Если у терминала несколько медных портов, берём порт с линком: поддержке важно, есть ли
    связь с абонентским устройством, а не какой именно порт терминала занят.
    """
    out: dict = {}
    for oid, value in rows:
        ints = _oid_ints(oid)
        if len(ints) < 3:
            continue
        if fd1108s:
            key = ints[-3] * 1000 + ints[-2]
        elif ints[-3] in known:
            key = ints[-3]
        elif ints[-2] in known:
            key = ints[-2]
        else:
            continue
        v = _pretty(value).strip()
        if not v:
            continue
        cur = out.get(key)
        # Линк важнее: если на одном порту терминала линк есть, показываем его.
        if cur is None or (str(v) == "1" and str(cur) != "1"):
            out[key] = v
    return out


def copper_speed_text(raw, bitmap: bool = False) -> str:
    """Скорость медного порта: FD1108S отдаёт enum 1/2/3, FD1xxxS — битовую маску
    автонегоциации (IEEE 802.3 30.6.1.1.5)."""
    if raw is None or raw == "":
        return ""
    v = to_int(raw)
    if bitmap:
        if v & 0x06400000:
            return "до 1 Гбит/с"
        if v & 0x78000000:
            return "10/100 Мбит/с"
        return ""
    return {1: "10 Мбит/с", 2: "100 Мбит/с", 3: "1 Гбит/с"}.get(v, "")


# Состояние терминала ONU. Значения кодов у каждого вендора свои — расшифровка взята
# из старого биллинга (/var/www/billing/class/class.network_monitor.php), там она проверена годами.
ONU_STATUS_BY_PROFILE = {
    "zte_c320": {1: "нет сигнала", 2: "идёт настройка", 3: "в работе", 4: "питание",
                 5: "не прошёл авторизацию", 6: "выключен", 7: "регистрируется"},
    "bdcom_epon": {1: "терминала нет", 2: "выключен", 3: "в работе", 4: "в работе",
                   5: "неисправен"},
    "cdata_fd1xxx": {1: "в работе", 2: "выключен"},
    # FD1108S отдаёт свои коды (старый биллинг, тип 153): 3 — в работе, 2 — выключен,
    # 1 — терминала нет, 4 — норма, 5 — неисправен. Раньше здесь было «1 — в работе»,
    # и в карточке все терминалы выглядели выключенными.
    "cdata_fd1108s": {1: "терминала нет", 2: "выключен", 3: "в работе", 4: "в работе",
                      5: "неисправен"},
    "cdata_fd16xxs": {1: "в работе", 2: "выключен"},
}
ONU_STATUS_UP = {          # какие коды означают «терминал работает» (для подсветки)
    "zte_c320": {3},
    "bdcom_epon": {3, 4},
    "cdata_fd1xxx": {1},
    "cdata_fd1108s": {3, 4},
    "cdata_fd16xxs": {1},
}


def onu_status_text(code, profile_code: str | None) -> str:
    """Человеческое состояние терминала. Неизвестный код не выдумываем — показываем как есть."""
    if code is None or code == "":
        return "состояние не собрано"
    code = to_int(code)
    table = ONU_STATUS_BY_PROFILE.get((profile_code or "").strip(), {})
    if code in table:
        return table[code]
    return f"код {code} (как отдаёт OLT)"


def onu_status_ok(code, profile_code: str | None) -> bool:
    return to_int(code) in ONU_STATUS_UP.get((profile_code or "").strip(), set())


def dbm(raw, scale: int = 100) -> float | None:
    """Оптика C-Data приходит в сотых долях дБм (-2131 -> -21.31).

    Значения вида 1 (то есть 0.01 дБм) — не измерение, а заглушка «данных нет»:
    такого уровня приёма на PON не бывает. Отбрасываем всё, что по модулю
    меньше 1 дБм, иначе на экране появляется «приём 0.01 дБм».
    """
    if raw is None or raw == "":
        return None
    v = to_int(raw)
    if v is None or abs(v) < scale:
        return None
    if v <= -80 * scale:
        # -80 дБм — не измерение, а признак «уровень не снят» (встречается у выключенных ONU
        # на ZTE). На PON такого уровня не бывает, приём слабее -40 уже означает обрыв.
        return None
    return round(v / float(scale), 2)

# --- Что считать портом -------------------------------------------------------------------
# ifType (1.3.6.1.2.1.2.2.1.3): bridge, vlan, loopback и туннели — это НЕ порты. В списке портов
# устройства им делать нечего: их нельзя пометить аплинком и они не могут быть точкой подключения
# абонента. На MikroTik именно эти интерфейсы создавали «непонятный список портов».
PHYSICAL_IFTYPES = {
    6,    # ethernetCsmacd
    117,  # gigabitEthernet (D-Link и SwOS отдают его части портов)
    71,   # ieee80211 (радио — для точки доступа обычный рабочий интерфейс)
    161,  # ieee8023adLag (агрегат из физических портов)
    250,  # gpon — оптический порт OLT: это настоящий порт, за ним стоят абонентские ONU
}
VIRTUAL_IFTYPES = {
    1,    # other (в том числе RouterOS lo)
    24,   # softwareLoopback
    53,   # propVirtual
    131,  # tunnel
    135,  # l2vlan (802.1Q Encapsulation Tag)
    142,  # System
    209,  # bridge
}
VIRTUAL_NAME_HINTS = ("bridge", "vlan", "vrf", "tunnel", "loopback", "bond", "lag-",
                      "wireguard", "ovpn", "sstp", "pppoe", "eoip", "gre-", "ipip", "vrrp")

# «Портовое» имя у строки с ifType=1 («other»). C-Data EasyPath FD16xxS отдаёт этим типом и
# PON-порты (gpon 0/0/N), и 10-гигабитные (xge 0/0/N): по типу они «виртуальные», по имени —
# настоящие порты. Старый биллинг на 147 список портов OLT по типу не фильтровал вообще
# (SwitchTypeArray[157]: switch_ifdescr = ifname, switch_mibport = ifOperStatus) и показывал
# их все; без этого правила у 16xx в базе оседало 4 порта из 22 и не было видно ни одного
# PON-порта, к которому привязаны абонентские ONU.
PHYSICAL_NAME_RE = re.compile(
    r"^(?:ge|hge|xge|10ge|te|gbe|gpon|epon|xgepon|pon)[- ]?\d+(?:/\d+)*$")


# ------------------------------------------------- оптика на портах коммутаторов
# Это НЕ PON: там «терминал» и уровни ONU. Здесь — обычный коммутатор, в порту которого стоит
# оптический модуль. «Терминалом» такой порт называть нельзя: поддержка путается.
OPTIC_ROOTS = {
    "dlink": "1.3.6.1.4.1.171.12.72.2.1.1.1",     # swDdmCurrentTable (DDM-MGMT-MIB)
    "h3c": "1.3.6.1.4.1.25506.2.70.1.1.1",        # hh3cTransceiverTable
}


def optic_kind(sysobjectid: str | None, model: str | None = None, descr: str | None = None) -> str:
    """Умеет ли устройство рассказывать про оптические модули и по какой таблице."""
    oid = (sysobjectid or "").strip()
    text = f"{model or ''} {descr or ''}".lower()
    if oid.startswith("1.3.6.1.4.1.171.") or any(w in text for w in
                                                 ("d-link", "dlink", "des-", "dgs-", "des ", "dgs ")):
        return "dlink"
    if oid.startswith("1.3.6.1.4.1.25506.") or any(w in text for w in
                                                   ("h3c", "comware", "v1910", "hpe", "hewlett", "procurve", "3com")):
        return "h3c"
    return ""


def mw_to_dbm(mw) -> float | None:
    """Милливатты в дБм. D-Link отдаёт мощность в мВт, людям понятнее дБм."""
    import math
    try:
        v = float(str(mw).strip())
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return round(10 * math.log10(v), 2)


def dbm_from_raw_mw(raw) -> float | None:
    """Уровень приёма ONU у C-Data FD1108S: дБм = 10·log10(v) − 40.

    Формула и сам столбец (36 таблицы ONU) взяты из старого биллинга — тип 153,
    `get_onu_rx_power()`: `round((10*log10(v))-40, 2)`. Проверено на живом OLT .97:
    v=29 → −25,38 дБм, что совпало с уровнем того же терминала из другого столбца
    (−25,37). Ноль и единица — не измерение, а «данных нет» (так у отключённых ONU).
    """
    import math
    v = to_int(raw, None)
    if v is None or v <= 1:
        return None
    val = round(10 * math.log10(v) - 40, 2)
    if val <= -80 or abs(val) < 1:
        return None
    return val


def is_optical_port(if_name: str | None, if_descr: str | None = None) -> bool:
    """Порт назван оптическим? Это только догадка: точный ответ даёт таблица модулей.

    PON-порты OLT (gpon_1/1/1, epon0/1) сюда же: это оптика, а не медь.
    """
    text = f"{if_name or ''} {if_descr or ''}".lower()
    return any(w in text for w in ("sfp", "qsfp", "xfp", "combo", "fiber", "optical", "-fx", "pon"))


def _optic_number(value):
    """Число из значения таблицы: «3.28», «  -», «2147483647» (нет данных)."""
    txt = str(value or "").strip()
    if txt in ("", "-", "--", "N/A", "n/a", "none", "None"):
        return None
    try:
        num = float(txt)
    except ValueError:
        return None
    if num == 2147483647 or num <= -2147483647:   # «нет данных» у H3C
        return None
    return num


async def read_optics(ip: str, community: str, kind: str, version: int = 2,
                      timeout: float = 2.5, retries: int = 0) -> dict:
    """{if_index: {media, tx_dbm, rx_dbm, module, wave_nm, temp_c}} по таблице вендора.

    Пустой словарь — устройство не умеет или модулей нет. Ходим коротким таймаутом: это
    добавка к обычному опросу, и ждать её дольше, чем читается вся таблица интерфейсов, нельзя.
    """
    root = OPTIC_ROOTS.get(kind)
    if not root:
        return {}
    rows, _err = await snmp_bulkwalk(ip, community, root, version, timeout=timeout, retries=retries)
    out: dict[int, dict] = {}
    for oid, value in rows or []:
        parts = oid.split(".")
        if len(parts) < 2:
            continue
        try:
            col, idx = int(parts[-2]), int(parts[-1])
        except ValueError:
            continue
        item = out.setdefault(idx, {})
        if kind == "dlink":
            if col == 2:
                num = _optic_number(value)
                if num is not None and -40 < num < 120:
                    item["temp_c"] = round(num, 1)
            elif col == 5:
                item["tx_dbm"] = mw_to_dbm(value)
            elif col == 6:
                item["rx_dbm"] = mw_to_dbm(value)
        elif kind == "h3c":
            txt = str(value or "").strip()
            if col == 1 and txt:
                item["module_kind"] = txt          # SM (оптика) | Copper | ...
            elif col == 2 and txt:
                item["module"] = txt[:60]          # 1000_BASE_LX_SFP
            elif col == 3:
                wave = _optic_number(value)
                if wave and 800 <= wave <= 1700:
                    item["wave_nm"] = int(wave)
    # Пустые и нефизичные значения — это «нет данных», а не уровень: у не-DDM модулей
    # приходит 0, у H3C — 2147483647. Показывать «−inf дБм» нельзя.
    for idx, item in list(out.items()):
        for key in ("tx_dbm", "rx_dbm"):
            val = item.get(key)
            if val is None or not (-45 <= val <= 15):
                item.pop(key, None)
        if not item:
            out.pop(idx, None)
    return out


# Порты, которые по железу бывают только оптическими, но устройство об этом не рассказывает по
# SNMP (нет ни DDM, ни MAU-MIB, ifType у всех портов одинаковый). Номера — последние цифры
# в имени интерфейса. Заполняется только по проверенному факту из CLI/паспорта модели.
SFP_PORTS_BY_MODEL: dict[str, frozenset[int]] = {
    # 16 медных PoE + 4 SFP; CLI: «Hardware is Giga-FX» (0/17–0/19) и «1000BASE-X(SM)» (0/20)
    "BDCOM S2500-16P4S": frozenset({17, 18, 19, 20}),
}


def port_media(item: dict | None, if_name: str | None = None, if_descr: str | None = None,
               model: str | None = None) -> str:
    """Тип порта человеческим языком: «оптика» или «медь».

    Оптикой считаем порт только по факту: есть оптический модуль (или вендор прямо говорит SM)
    либо порт так назван. Оптический модуль без диагностики (старые SFP без DDM) отличить
    нечем — такие порты показываются медными, это редкий случай и о нём лучше сказать честно.

    Отдельный случай — железо, у которого часть портов физически только оптическая, а SNMP об
    этом молчит (BDCOM S2500-16P4S: ifType у всех 20 портов 117, MAU-MIB не реализован, DDM мы
    у него не читаем; в CLI при этом прямо видно «Hardware is Giga-FX» для 0/17–0/20). Для таких
    моделей номера SFP-портов держим таблицей — это факт о железе, а не догадка по имени.
    """
    data = item or {}
    kind = (data.get("module_kind") or "").lower()
    if kind in ("sm", "mm", "single", "multi") or "fiber" in kind or "optical" in kind:
        return "оптика"
    if data.get("tx_dbm") is not None or data.get("rx_dbm") is not None:
        return "оптика"
    if data.get("module") and "sfp" in str(data["module"]).lower() and "tx" not in str(data["module"]).lower():
        return "оптика"
    if is_optical_port(if_name, if_descr):
        return "оптика"
    sfp_ports = SFP_PORTS_BY_MODEL.get((model or "").strip())
    if sfp_ports:
        num = port_number_of(if_name)
        if num is not None and num in sfp_ports:
            return "оптика"
    if kind in ("copper", "1000_base_t", "1000base-t"):
        return "медь"
    return "медь"


def port_number_of(if_name: str | None) -> int | None:
    """Номер порта из имени интерфейса: «GigaEthernet0/17» -> 17, «ether5» -> 5, «Gi1/0/24» -> 24."""
    m = re.search(r"(\d+)\s*$", (if_name or "").strip())
    return int(m.group(1)) if m else None



def port_media_note(item: dict | None, if_name: str | None = None,
                    if_descr: str | None = None) -> str:
    """Чем подтверждён тип порта — для подсказки при наведении, чтобы не было догадок."""
    data = item or {}
    if data.get("tx_dbm") is not None or data.get("rx_dbm") is not None:
        txt = "в порту оптический модуль с диагностикой (DDM)"
    elif (data.get("module_kind") or "").lower() in ("sm", "mm"):
        txt = "вендор сообщает оптический модуль (SM)"
    elif data.get("module"):
        txt = f"модуль по данным устройства: {data['module']}"
    elif is_optical_port(if_name, if_descr):
        txt = "порт назван оптическим (sfp/combo)"
    else:
        txt = "оптического модуля в порту не видно"
    if data.get("wave_nm"):
        txt += f", длина волны {data['wave_nm']} нм"
    if data.get("temp_c") is not None:
        txt += f", температура модуля {data['temp_c']} °C"
    return txt


def optics_text(item: dict | None, sep: str = " · ") -> str:
    """Уровни для показа: «RX −6.1 / TX −7.0 дБм». Пусто, если модуль их не отдаёт."""
    data = item or {}
    bits = []
    if data.get("rx_dbm") is not None:
        bits.append(f"RX {data['rx_dbm']:+.1f}")
    if data.get("tx_dbm") is not None:
        bits.append(f"TX {data['tx_dbm']:+.1f}")
    return (sep.join(bits) + " дБм") if bits else ""


ONU_IFACE_RE = re.compile(r"^onu\s*\d+([/.]\d+)+$")


# --- Модель устройства -----------------------------------------------------------------
# Производитель по номеру предприятия в sysObjectID: это поле отдаёт само устройство и оно
# не зависит от формулировок в sysDescr, поэтому ему и доверяем.
VENDOR_BY_ENTERPRISE = {
    "9": "Cisco", "43": "3Com", "171": "D-Link", "2011": "Huawei", "3320": "BDCOM",
    "3902": "ZTE", "14988": "MikroTik", "17409": "C-Data", "25506": "HPE",
    "27514": "Qtech", "34592": "C-Data", "40418": "SNR",
}

# Известные модели по sysObjectID: там, где обозначение не выводится из sysDescr однозначно.
MODEL_BY_SYSOBJECTID = {
    "1.3.6.1.4.1.171.10.64.1": "D-Link DES-3526",
    "1.3.6.1.4.1.171.10.64.2": "D-Link DES-3550",
    "1.3.6.1.4.1.171.10.63.6": "D-Link DES-3028",
    "1.3.6.1.4.1.171.10.63.8": "D-Link DES-3052",
    "1.3.6.1.4.1.171.10.75.15": "D-Link DES-1210-28",
    "1.3.6.1.4.1.171.10.75.17.1": "D-Link DES-1210-08P",
    "1.3.6.1.4.1.171.10.94.5": "D-Link DGS-3100-24TG",
    "1.3.6.1.4.1.171.10.113.1.1": "D-Link DES-3200-10",
    "1.3.6.1.4.1.171.10.113.3.1": "D-Link DES-3200-18/C1",
    "1.3.6.1.4.1.171.10.116.2": "D-Link DES-1228/ME",
    "1.3.6.1.4.1.171.10.117.1.3": "D-Link DGS-3120-24SC",
    "1.3.6.1.4.1.171.10.134.2.1": "D-Link DGS-1100-10/ME",
    "1.3.6.1.4.1.25506.11.1.81": "HPE V1910-16G",
    "1.3.6.1.4.1.25506.11.1.82": "HPE V1910-24G",
    "1.3.6.1.4.1.25506.11.1.85": "HPE V1910-48G",
    "1.3.6.1.4.1.43.1.8.72": "3Com 2928-SFP Plus",
    "1.3.6.1.4.1.43.1.8.73": "3Com 2952-SFP Plus",
    "1.3.6.1.4.1.2011.2.23.515": "Huawei S5320-28TP-LI-AC",
    "1.3.6.1.4.1.3320.1.228.0": "BDCOM P3310B",
    "1.3.6.1.4.1.3902.1015.320.1.2": "ZTE C320",
    "1.3.6.1.4.1.9.1.367": "Cisco C3550",
    "1.3.6.1.4.1.14988.1": "MikroTik RouterOS",
    "1.3.6.1.4.1.17409": "C-Data EasyPath FD1xxxS",
    "1.3.6.1.4.1.34592": "C-Data FD1108S",
}

# Слова, с которых начинается уже описание, а не модель: версия прошивки, дата сборки и т.п.
_MODEL_CUT_MARKERS = (
    " software", " firmware", " device,", " device:", " device ", " version", ", version",
    " compiled", " copyright", " swos", " build", " routeros ", " ros version", " (",
)
# «Класс» устройства — то, что идёт после обозначения модели в sysDescr.
_MODEL_CLASS_WORDS = (
    " fast ethernet", " fast-ethernet", " gigabit ethernet", " gigabit-ethernet",
    " metro ethernet", " ethernet switch", " ethernet-port", " stackable", " managed switch",
    " l2 managed", " baseline switch", " ethernet-p", " fast-e", " swos",
)


def vendor_of(sysobjectid: str | None, sysdescr: str | None = None) -> str | None:
    """Производитель по sysObjectID, при отсутствии — по началу sysDescr."""
    oid = (sysobjectid or "").strip()
    if oid.startswith("1.3.6.1.4.1."):
        ent = oid.split(".")[6]
        if ent in VENDOR_BY_ENTERPRISE:
            return VENDOR_BY_ENTERPRISE[ent]
    low = (sysdescr or "").lower()
    for vendor, hints in (("D-Link", ("d-link", "dlink", "des-", "dgs-")),
                          ("HPE", ("hewlett", "hpe ", "hp v19", "procurve")),
                          ("MikroTik", ("mikrotik", "routeros", "swos")),
                          ("SNR", ("snr-", "qtech", "qsw-")),
                          ("Cisco", ("cisco",)), ("Qtech", ("qsw-",)),
                          ("C-Data", ("c-data", "easypath")), ("ZTE", ("zxr10", "zxpon")),
                          ("BDCOM", ("bdcom",)), ("3Com", ("3com",))):
        if any(h in low for h in hints):
            return vendor
    return None


# Слова-классы: в sysDescr они идут после обозначения модели и моделью не являются.
_TAIL_WORDS = {"switch", "switches", "gigabit", "fast", "ethernet", "metro", "managed",
               "stackable", "l2", "l3", "port", "series", "pon", "device"}


def _strip_tail_words(token: str) -> str:
    """Убирает хвостовые слова-классы: «HPE V1910-16G Switch» -> «HPE V1910-16G»."""
    words = token.split()
    while len(words) > 1 and words[-1].lower().strip(",") in _TAIL_WORDS and re.search(r"\d", " ".join(words[:-1])):
        words.pop()
    return " ".join(words)


# Как писать производителя в начале модели: sysDescr у части устройств пишет его иначе
# («Mikrotik», «Dlink», «HP») — в интерфейсе это выглядело как разные производители.
_FIRST_WORD_STYLE = {"mikrotik": "MikroTik", "dlink": "D-Link", "d-link": "D-Link", "dl-ink": "D-Link",
                     "hp": "HPE", "hpe": "HPE", "hpv": "HPE", "qtech": "Qtech", "qsw": "Qtech",
                     "cdata": "C-Data", "c-data": "C-Data", "snr": "SNR", "zte": "ZTE",
                     "bdcom": "BDCOM", "cisco": "Cisco", "huawei": "Huawei", "3com": "3Com"}


def _fix_brand_style(token: str) -> str:
    """«Mikrotik RB260GS» -> «MikroTik RB260GS», «Dlink DGS 1100-10» -> «D-Link DGS 1100-10»."""
    first, sep, rest = token.partition(" ")
    style = _FIRST_WORD_STYLE.get(first.lower().strip("-,"))
    return f"{style}{sep}{rest}" if style else token


def _clean_token(token: str) -> str:
    """Убирает из обозначения модели торговые знаки и лишние пробелы."""
    token = token.replace("(tm)", " ").replace("(TM)", " ").replace("®", " ").replace("™", " ")
    token = " ".join(token.split()).strip(" -,.")
    if token[:3].upper() == "HP ":
        token = "HPE " + token[3:]          # HP V1910 и HPE V1910 — одно и то же устройство
    return _fix_brand_style(_strip_tail_words(token))


def _cut_model(text: str) -> str:
    """Отрезает от sysDescr всё, что идёт после обозначения модели."""
    low = text.lower()
    cut = len(text)
    for marker in _MODEL_CUT_MARKERS:
        pos = low.find(marker)
        if pos > 0:
            cut = min(cut, pos)
    for word in _MODEL_CLASS_WORDS:
        pos = low.find(word)
        if pos > 0:
            cut = min(cut, pos)
    # Версия в конце («DGS-1100-10/ME V1.01.B117», «DES-1210-28 5.10.B012»).
    m = re.search(r"\s+v?\d+\.\d+", text[:cut])
    if m:
        cut = min(cut, m.start())
    return text[:cut].strip(" -,")


# C-Data EasyPath: у всего семейства один sysObjectID, а модель в SNMP не сообщается
# (sysDescr отвечает «EasyPath Ethernet-PON» или «olt»). Модель внутри семейства задаёт число
# PON-портов: 12xx — 4 → FD1204S, 8 → FD1208S, 16 → FD1216S; 16xx — 8 → FD1608S, 16 → FD1616S.
CDATA_EASYPATH_OID = "1.3.6.1.4.1.17409"
# Подписи, которые не называют модель: их заменяем определённой по числу PON-портов.
CDATA_EASYPATH_GENERIC = {"C-Data EasyPath FD1xxxS", "C-Data EasyPath", "EasyPath", "olt"}


def is_pon_port(if_name: str | None) -> bool:
    """Порт — это сам PON-порт OLT, а не интерфейс отдельного терминала.

    «EPON0/1» — порт, «EPON0/1:8» — терминал на нём (по нему MAC собирает отдельный проход).
    """
    low = (if_name or "").strip().lower()
    if not low:
        return False
    return ":" not in low and (low.startswith("pon") or low.startswith("gpon")
                               or low.startswith("epon") or low.startswith("xgepon"))


def cdata_easypath_pon_ports(pon_ports: int | None, onu_ports: int | None = None) -> int | None:
    """Число PON-портов семейства EasyPath: точное (4/8/16) или оценка снизу.

    Модель внутри семейства задаёт именно это число, поэтому когда точного нет (таблица
    интерфейсов пришла усечённой), считаем по числу занятых портов терминалов и округляем вверх
    до стандартного: 4, 8 или 16. Оценка не выдумывает новую модель — она лишь выбирает из
    существующих моделей семейства.
    """
    if pon_ports in (4, 8, 16):
        return pon_ports
    used = onu_ports or 0
    for lim in (4, 8, 16):
        if 0 < used <= lim:
            return lim
    return None


def cdata_easypath_model(profile_code: str | None, pon_ports: int | None) -> str | None:
    """Модель C-Data EasyPath по семейству и числу PON-портов (None — если не определили)."""
    code = (profile_code or "").lower()
    if pon_ports not in (4, 8, 16):
        return None
    if code.startswith("cdata_fd16"):
        return {4: "C-Data FD1604S", 8: "C-Data FD1608S", 16: "C-Data FD1616S"}[pon_ports]
    if code.startswith("cdata_fd1"):
        return {4: "C-Data FD1204S", 8: "C-Data FD1208S", 16: "C-Data FD1216S"}[pon_ports]
    return None


def model_clean(sysobjectid: str | None, sysdescr: str | None, sysname: str | None = None,
                fallback: str | None = None) -> str | None:
    """Модель устройства в нормальном виде.

    Порядок: точная таблица по sysObjectID → разбор sysDescr → семейство из профиля (fallback).
    """
    vendor = vendor_of(sysobjectid, sysdescr)
    descr = " ".join((sysdescr or "").split())
    token = ""
    if descr:
        text, low = descr, descr.lower()
        # «C-Data System Software Device Model: FD1616S-B1» — самое точное обозначение модели.
        m = re.search(r"device\s+model[:\s]+([^,]+)", text, re.I)
        if m:
            token = _clean_token(m.group(1))
        if not token:
            for prefix in ("device model:", "device:", "device "):
                if low.startswith(prefix):
                    text = text[len(prefix):].strip()
                    low = text.lower()
            if low.startswith("cisco ios"):
                m = re.search(r"\bC(\d{4})\b", text)
                if m:
                    return f"Cisco C{m.group(1)}"
            if "zpon" in low or "c320" in low:
                return "ZTE C320"
            if "baseline switch" in low:
                # «3Com Baseline Switch 2920-SFP Plus Software Version…» — модель после «Switch».
                after = text[low.index("baseline switch") + len("baseline switch"):].split()
                token = _clean_token(" ".join(after[:2]))
            if not token:
                if low.startswith("routeros"):
                    text = text[len("routeros"):].strip()
                token = _clean_token(_cut_model(text))
        # Моделью считаем только обозначение с цифрами: «GEPON OLT», «C-Data System», «olt» —
        # это описание или служебное слово, а не модель.
        if token and not re.search(r"\d", token):
            token = ""
    if not token and vendor and sysname:
        # У части OLT модель обозначена в имени устройства (например FD1104SN-R1ASge1).
        hint = _clean_token(str(sysname))
        if re.search(r"\d", hint) and " " not in hint and len(hint) >= 4:
            token = hint
    if not token:
        return MODEL_BY_SYSOBJECTID.get((sysobjectid or "").strip()) or fallback or None
    if vendor:
        brand_inside = any(b in token.upper() for b in
                           ("SNR", "DLINK", "D-LINK", "QSW", "ZTE", "BDCOM", "C-DATA",
                            "CDATA", "HUAWEI", "CISCO", "3COM", "HPE", "HP ", "MIKROTIK"))
        if not brand_inside:
            token = f"{vendor} {token}"
    return token


# Слова из заводского описания: sysName вида «HP V1910 Switch» или «EasyPath Series PON Switch
# Access» — это не имя устройства, а то же описание модели, только с завода.
_FACTORY_NAME_WORDS = ("switch", "pon", "olt", "router", "gpon", "epon", "access", "series",
                       "baseline", "gateway")


def device_name_clean(sysname: str | None, model: str | None) -> str | None:
    """Собственное имя устройства из SNMP — только если оно не повторяет модель.

    Пустое значение честнее выдумки: у большинства коммутаторов имени нет, и в интерфейсе
    должно быть видно модель и адрес, а не обрезанный sysDescr.
    """
    name = " ".join(str(sysname or "").split())
    if not name or name.lower() in ("none", "null", "snmp", "switch", "olt", "gpon olt", "epon"):
        return None
    if model and name.lower() in model.lower():
        return None
    if " " in name and any(w in name.lower() for w in _FACTORY_NAME_WORDS):
        return None
    return name


# --- Сенсоры устройства: чем проверяем состояние ---------------------------------------
# «Сенсор» — способ узнать состояние устройства. Сейчас их два:
#   ping — быстрая проверка доступности до всякого SNMP: нет ответа на ICMP → устройство офлайн,
#          обход SNMP не запускаем вовсе (молчащий коммутатор стоит секунды на каждом проходе);
#   snmp — как было: состояние определяется ответом на SNMP-запрос.
# Хранятся строкой («ping», «ping,snmp»), чтобы позже можно было добавить третий (например
# отдельный опрос по SSH или API, как у BRAS).
SENSOR_PING = "ping"
SENSOR_SNMP = "snmp"
SENSOR_LIST = (
    (SENSOR_PING, "ping", "быстро: нет ответа на ping — устройство офлайн, обход SNMP не запускаем"),
    (SENSOR_SNMP, "SNMP", "как раньше: состояние — по ответу на SNMP-запрос"),
)


def has_sensor(dev, code: str) -> bool:
    """Включён ли у устройства этот сенсор (строка «ping,snmp»)."""
    try:
        raw = (dev["sensor"] if "sensor" in dev.keys() else "") or ""
    except (KeyError, IndexError, TypeError):
        raw = ""
    return code in [p.strip() for p in str(raw).split(",") if p.strip()]


def ping_host_sync(ip: str, timeout: float = 1.0, count: int = 1) -> bool:
    """Отвечает ли адрес на ICMP (системный ping). Синхронный вариант — для скриптов-миграций."""
    import subprocess
    if not ip:
        return False
    wait = max(1, int(round(timeout)))
    try:
        res = subprocess.run(["/usr/bin/ping", "-n", "-q", "-c", str(count), "-W", str(wait), ip],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             timeout=wait + 2)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False
    return res.returncode == 0


async def ping_host(ip: str, timeout: float = 1.0, count: int = 1) -> bool:
    """Отвечает ли адрес на ICMP — быстрая проверка доступности вместо обхода SNMP.

    Используем системный `ping` (iputils): он есть на сервере, не требует сырых сокетов и
    возвращает код возврата. Одна посылка и ожидание до `timeout` секунд: для состояния этого
    достаточно, а случайная потеря пакета не приговор — следующий проход проверит снова (5 минут).
    """
    if not ip:
        return False
    wait = max(1, int(round(timeout)))
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/ping", "-n", "-q", "-c", str(count), "-W", str(wait), ip,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=wait + 2)
    except (asyncio.TimeoutError, FileNotFoundError, OSError):
        if proc is not None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        return False
    return proc.returncode == 0


# --- Состояние опроса ------------------------------------------------------------------
# Одна и та же беда раньше называлась по-разному в мониторинге и в карточке: где-то
# «не отвечает», где-то текст ошибки, а «authorizationError» — вообще не «не отвечает».
STATUS_TEXT = {
    "ok": "отвечает",
    "auth": "нет доступа: не подходит community",
    "timeout": "не отвечает по SNMP (нет ответа)",
    "no_ping": "не отвечает (нет ответа на ping)",
    "unreachable": "недоступен по сети",
    "bad_oid": "отвечает, но нужные таблицы не отдаёт",
    "other": "ошибка опроса",
    "unknown": "ещё не опрашивалось",
}
# Отдельный код для сенсора ping: «молчит по ICMP» — это не «молчит по SNMP», и в карточке
# оператор должен видеть разницу.
STATUS_NO_PING = "no_ping"


def status_code(err: str | None, ok: bool = False) -> str:
    """Код состояния опроса по тексту ошибки SNMP."""
    if ok:
        return "ok"
    low = (err or "").lower()
    if not low:
        return "unknown"
    if "нет ответа на ping" in low:
        # Ошибка от сенсора ping, а не от SNMP: «молчит по ICMP» — отдельное состояние.
        return STATUS_NO_PING
    if "authorization" in low or "authentication" in low:
        return "auth"
    if "timeout" in low or "no snmp response" in low or "no response" in low:
        return "timeout"
    if "unreachable" in low or "network is unreachable" in low or "no route" in low:
        return "unreachable"
    if "nosuchobject" in low or "no such object" in low or "no such instance" in low:
        return "bad_oid"
    return "other"


def status_text(code: str | None, err: str | None = None) -> str:
    """Человеческое название состояния (сырой текст ошибки остаётся в подсказке)."""
    key = (code or "").strip() or "unknown"
    if key == "other" and err:
        return f"{STATUS_TEXT['other']}: {str(err)[:60]}"
    return STATUS_TEXT.get(key, STATUS_TEXT["unknown"])


def device_label(model: str | None, sysname: str | None, ip: str | None,
                 fallback: str | None = None) -> str:
    """Одно представление устройства во всех местах: модель · собственное имя · адрес."""
    head = (model or fallback or "модель не определена").strip()
    parts = [head]
    # Имя — по тому же правилу, что и при записи в базу: «HP V1910 Switch» это не имя, а
    # заводское описание модели, и в подписи оно только путало.
    name = (device_name_clean(sysname, head) or "").strip()
    if name and name.lower() not in head.lower():
        parts.append(name)
    if ip:
        parts.append(str(ip))
    return " · ".join(parts)



def is_physical_iface(if_type, name: str | None = None) -> bool:
    """Физический ли это порт. Тип интерфейса важнее имени.

    Часть устройств ifType не отдаёт — тогда смотрим имя, и только явно служебное имя
    (bridge/vlan/tunnel) считаем виртуальным: у коммутаторов порты бывают подписаны руками
    («administration», «CAM»), и терять их нельзя.
    """
    # «Onu 0/1/1» — виртуальный интерфейс терминала: у OLT это не порт, терминалы показываются
    # отдельным списком ONU. Проверяем имя раньше типа: у части OLT эти строки помечены типом
    # обычного порта, и тогда правило «тип важнее имени» пропускало 147 терминалов в порты.
    if ONU_IFACE_RE.match((name or "").strip().lower()):
        return False
    # «pon0/0/4:1» — интерфейс отдельного терминала (в таблице интерфейсов есть строка на каждую
    # ONU). У части OLT он помечен типом обычного порта, поэтому проверяем имя раньше типа:
    # иначе в карточке появлялись десятки «портов», которых на устройстве нет.
    low_name = (name or "").strip().lower()
    if ":" in low_name and "pon" in low_name:
        return False
    t = to_int(if_type)
    if t in PHYSICAL_IFTYPES:
        return True
    if t == 1 and PHYSICAL_NAME_RE.match(low_name):
        # ifType=1 («other») — самый спорный тип: у OLT так помечены настоящие PON- и 10G-порты
        # («gpon 0/0/1», «xge 0/0/1»), у RouterOS — lo/bridge/vlan. Разрешаем только явно
        # «портовые» имена; всё остальное с этим типом по-прежнему виртуальное.
        return True
    if t in VIRTUAL_IFTYPES:
        return False
    low = (name or "").strip().lower()
    if not low:
        return True
    return not any(h in low for h in VIRTUAL_NAME_HINTS)


def port_number(if_name: str | None, if_index: int) -> tuple:
    """Ключ сортировки портов по-человечески: ether1..etherN, Port1..N, 1/7…, оптические — в конец.

    Без этого порты идут по ifIndex, и у MikroTik список начинается с lo, а ether1 оказывается
    третьим — выглядит как сбитая нумерация.
    """
    nm = (if_name or "").strip()
    low = nm.lower()
    optics = low.startswith(("sfp", "qsfp", "combo"))
    m = re.search(r"(\d+)(?:/(\d+))?", nm)
    if m:
        return (1 if optics else 0, int(m.group(1)), int(m.group(2) or 0), low)
    return (2, 0, if_index, low)


def translate_fdb_ports(fdb: dict, base_map: dict) -> tuple[dict, int]:
    """Переводит номера портов из таблицы MAC в ifIndex.

    base_map — dot1dBasePortIfIndex (номер порта моста -> ifIndex). Записи, которых в таблице нет
    (это порт 0 — сам мост), остаются с индексом 0: это терминальные адреса, их НЕ выбрасываем.
    Возвращает (таблица, сколько записей оказалось терминальными).
    """
    if not base_map:
        return fdb, 0
    out, terminal = {}, 0
    for mac, (port, vlan) in fdb.items():
        real = base_map.get(port)
        if real is None:
            out[mac] = (0, vlan)      # терминальный адрес: своего порта у него нет
            terminal += 1
            continue
        out[mac] = (int(real), vlan)
    return out, terminal


TERMINAL_PORT = 0        # if_index терминальных адресов (сам мост)
TERMINAL_TITLE = "сам мост (терминальный адрес)"


def port_title(if_name: str | None, if_descr: str | None, if_index: int) -> str:
    """Как показать порт человеку: имя устройства, иначе подпись, иначе индекс."""
    if int(if_index or 0) == TERMINAL_PORT:
        return TERMINAL_TITLE
    return (if_name or if_descr or f"индекс {if_index}").strip()


MAC_KEEP_DEFAULT = 90        # дней: срок хранения истории мест MAC, если настройка не задана
MAC_PLACE_STALE = 14         # дней: место, которого не видно дольше, сворачиваем до последнего


def setting(conn, key: str, default: str = "") -> str:
    """Значение из таблицы `settings` (страница «Обслуживание»). Таблицы нет — default."""
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return str(row[0]) if row and row[0] is not None else default


def set_setting(conn, key: str, value) -> None:
    """Записать настройку (таблицу заводим на месте, если её ещё нет)."""
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO settings(key, value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def mac_keep_days(conn) -> int:
    """Сколько дней хранить историю мест MAC — одно значение на весь сервис."""
    try:
        days = int(setting(conn, "mac_keep_days", str(MAC_KEEP_DEFAULT)))
    except (TypeError, ValueError):
        days = MAC_KEEP_DEFAULT
    return max(1, min(3650, days))


def collapse_mac_places(conn, device_id: int | None = None,
                        stale_days: int = MAC_PLACE_STALE) -> int:
    """Свернуть старые места MAC до последнего. Свежие (`stale_days`) не трогаем:
    по ним видно переезд и петлю."""
    sql = ("DELETE FROM mac_history WHERE last_seen < date('now', ?) "
           "AND EXISTS (SELECT 1 FROM mac_history h2 WHERE h2.mac = mac_history.mac "
           "            AND (h2.last_seen > mac_history.last_seen "
           "                 OR (h2.last_seen = mac_history.last_seen "
           "                     AND h2.id > mac_history.id)))")
    args: list = [f"-{int(stale_days)} day"]
    if device_id is not None:
        sql += " AND device_id=?"
        args.append(device_id)
    return max(0, conn.execute(sql, tuple(args)).rowcount or 0)


def prune_mac_history(conn, device_id: int | None = None) -> int:
    """Удалить записи старше срока и свернуть старые места. Без device_id — по всей базе."""
    sql = "DELETE FROM mac_history WHERE last_seen < date('now', ?)"
    args: list = [f"-{mac_keep_days(conn)} day"]
    if device_id is not None:
        sql += " AND device_id=?"
        args.append(device_id)
    removed = max(0, conn.execute(sql, tuple(args)).rowcount or 0)
    return removed + collapse_mac_places(conn, device_id)


def mac_last_seen(conn, macs: list) -> dict:
    """Когда MAC последний раз видели на оборудовании: {MAC: '2026-09-29 15:15:00'}.

    Одним запросом на пачку адресов: список справочника — это до нескольких сотен строк,
    отдельный запрос на строку заметно тормозит страницу.
    """
    wanted = sorted({str(m).upper() for m in macs if m})
    out: dict[str, str] = {}
    if not wanted:
        return out
    for i in range(0, len(wanted), 500):
        part = wanted[i:i + 500]
        marks = ",".join("?" * len(part))
        for row in conn.execute(
                f"""SELECT UPPER(mac) AS m, MAX(last_seen) AS s FROM mac_seen
                     WHERE UPPER(mac) IN ({marks}) GROUP BY UPPER(mac)""", part):
            out[row["m"]] = row["s"] or ""
        # Если адрес ушёл из снимка (порт погас, оборудование выключили), дата последнего
        # наблюдения не должна пропадать — её даёт история мест (mac_history). Иначе в списках
        # вместо «не видно · 12.10 18:14» стоит просто «не видно» без времени.
        try:
            for row in conn.execute(
                    f"""SELECT UPPER(mac) AS m, MAX(last_seen) AS s FROM mac_history
                         WHERE UPPER(mac) IN ({marks}) GROUP BY UPPER(mac)""", part):
                prev = out.get(row["m"]) or ""
                out[row["m"]] = max(prev, row["s"] or "") if prev else (row["s"] or "")
        except sqlite3.OperationalError:
            pass        # таблицы истории ещё нет — работаем как раньше
    return out


def mac_seen_now(conn, macs: list) -> set:
    """MAC, которые есть в текущем снимке FDB (не в истории): {MAC, ...}.

    Нужен один ответ на вопрос «клиент в сети сейчас»: история говорит, когда видели
    в последний раз, а снимок — виден ли адрес на порту прямо сейчас.
    """
    wanted = sorted({str(m).upper() for m in macs if m})
    out: set[str] = set()
    if not wanted:
        return out
    for i in range(0, len(wanted), 500):
        part = wanted[i:i + 500]
        marks = ",".join("?" * len(part))
        for row in conn.execute(
                f"""SELECT DISTINCT UPPER(mac) AS m FROM mac_seen
                     WHERE UPPER(mac) IN ({marks}) AND COALESCE(behind_trunk, 0) = 0""", part):
            out.add(row["m"])
    return out


def device_state(last_seen, mac) -> tuple:
    """(текст, css-класс) — видно ли устройство на сети сейчас.

    Считаем по таблице MAC: адрес, который видно в последний час, — устройство на связи;
    если видели раньше, показываем когда именно. Для камеры это и есть признак жизни.
    """
    if not mac:
        return ("MAC не указан", "small")
    if not last_seen:
        return ("не видно", "chip bad")
    try:
        when = time.strptime(str(last_seen)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return (str(last_seen), "small")
    stamp = time.strftime("%d.%m %H:%M", when)
    if time.time() - time.mktime(when) <= 3600:
        return (f"на связи · {stamp}", "chip ok")
    # Дата последнего появления — только в подсказке: нужен один короткий ответ.
    return ("не видно", "chip bad")
