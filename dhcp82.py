#!/usr/bin/env python3
"""Аренды DHCP с option82 → какая ONU обслуживает клиента.

Зачем: шейпер ищет ONU по MAC-таблицам головы (`mac_seen`). Если MAC там не появился,
ONU остаётся без лимита. Circuit-id из option82 несёт место напрямую.

Таблица `lease82` — снимок текущих аренд; её читает `olt_shaper.py` (onu_by_lease).

Два формата circuit-id, которые у нас реально встречаются:
  · с серийником (16-я серия): `0046/0/1/HWTCA6978C24` — VLAN, слот, PON, серийник;
  · с номером ONU (12-я серия): `0202/0/1/60` — VLAN, слот, PON, номер ONU в PON.
Коммутаторы доступа пишут `Vlan15+Ethernet1/0/2` — ONU не называют, такие пропускаем.

VLAN в circuit-id идёт десятичным с ведущими нулями: `0046` — это VLAN 46, `0202` — VLAN 202
(сверено с `dhcp-snooping vlan` в конфигах голов).
"""
from __future__ import annotations

import re
import sqlite3
import sys
from datetime import datetime

import config
config.load_env()
import bras

DB = config.db_path()
CID = re.compile(r"^([0-9A-Fa-f]{4})/(\d+)/(\d+)/([A-Za-z0-9]+)$")
LEASE_SQL = ("=.proplist=address,mac-address,agent-circuit-id,agent-remote-id,"
             "host-name,server,status")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=60)
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        create table if not exists lease82 (
            mac        text primary key,
            ip         text,
            device_id  integer,
            onu_index  integer,
            serial     text,
            onuid      integer,
            vlan       integer,
            cid        text,
            hostname   text,
            seen_at    text
        );
        create index if not exists lease82_dev on lease82(device_id, onu_index);
        create table if not exists opt82_heads (
            rid       text primary key,
            device_id integer,
            seen_at   text
        );
    """)
    cols = {r[1] for r in conn.execute("pragma table_info(lease82)")}
    if "onuid" not in cols:                       # таблица могла быть создана раньше
        conn.execute("alter table lease82 add column onuid integer")


def mac_bytes(text: str) -> str | None:
    """`50:5b:1d:6a:1:fb` → `505b1d6a01fb`. RouterOS печатает байты без ведущих нулей."""
    parts = (text or "").split(":")
    if len(parts) != 6:
        return None
    try:
        return "".join(f"{int(p, 16):02x}" for p in parts)
    except ValueError:
        return None


def _rid(lease: dict) -> str:
    """remote-id в одном виде: `E0:67:B3:7A:87:1F` и `e067b37a871f` — одно и то же."""
    raw = (lease.get("agent-remote-id") or "").lower()
    return mac_bytes(raw) or raw


# коды состояния, при которых терминал считается работающим (как в equip_core.ONU_STATUS_UP)
ONU_UP = {
    "zte_c320": {3},
    "bdcom_epon": {3, 4},
    "cdata_fd1xxx": {1},
    "cdata_fd1108s": {3, 4},
    "cdata_fd16xxs": {1},
}


def _head_of(lease: dict, hit: dict | None = None) -> str:
    """Кто вставил опцию: remote-id, а если его нет (ZTE) — MAC головы из circuit-id."""
    rid = _rid(lease)
    if rid:
        return rid
    return (hit or {}).get("oltmac", "")


def parse_cid(cid: str) -> dict | None:
    """Разбирает circuit-id по видам, которые реально приходят с голов.

    · `0046/0/1/HWTCA6978C24`      — VLAN/слот/PON/серийник (16-я серия, свой формат);
    · `0202/0/1/60`                — VLAN/слот/PON/номер ONU (12-я серия, ранний вариант);
    · `0200/1/5/505B1D6A01FB/1`    — VLAN/PON/номер ONU/MAC ONU/порт на терминале (12-я, текущий);
    · `aa:bb:cc:dd:ee:ff`          — только MAC ONU (встроенный type3).

    VLAN идёт десятичным с ведущими нулями (`0046` = VLAN 46, `0202` = VLAN 202),
    сверено с `dhcp-snooping vlan` в конфигах голов.
    """
    text = (cid or "").strip()
    if re.fullmatch(r"(?:[0-9A-Fa-f]{1,2}:){5}[0-9A-Fa-f]{1,2}", text) and mac_bytes(text):
        return {"onumac": mac_bytes(text)}
    # ZTE C320: `0 0/0/0:0.0 cc1a.fad1.2225/0/0/2/0/1/000000000000DD16E6043CF1 GP`
    # формат вендорский и не настраивается; в конце — серийник ONU, добитый нулями
    if text.endswith(" GP"):
        m = re.search(r"([0-9A-Za-z]{12,24})\s+GP$", text)
        if m:
            sn = m.group(1).upper()
            out = {"serial": sn[-12:] if len(sn) > 12 else sn}
            mac = re.search(r"\b([0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4})/", text)
            if mac:
                out["oltmac"] = mac.group(1).replace(".", "").lower()   # MAC головы — заменяет remote-id
            return out
        return None

    parts = text.split("/")
    if len(parts) < 2:
        return None
    try:
        vlan = int(parts[0])
    except ValueError:
        try:
            vlan = int(parts[0], 16)
        except ValueError:
            return None
    out: dict = {"vlan": vlan}
    rest = parts[1:]
    # MAC в circuit-id бывает только у 5-полевых форматов (vnt2/vnt3); у 4-полевых
    # четвёртое поле — номер ONU или серийник, даже если он выглядит как 12 hex-символов
    macs = [(i, t) for i, t in enumerate(rest)
            if len(parts) == 5 and (mac_bytes(t) or re.fullmatch(r"[0-9A-Fa-f]{12}", t))]
    if macs:
        i, t = macs[0]
        out["onumac"] = (mac_bytes(t) or re.sub(r"[^0-9a-f]", "", t.lower())).lower()
        uni = rest[i + 1] if i + 1 < len(rest) else ""
        if uni.isdigit():
            out["uni"] = int(uni)
        nums = [int(x) for x in rest[:i] if x.isdigit()]
    else:
        nums = [int(x) for x in rest if x.isdigit()]
        serial = [x for x in rest if not x.isdigit()]
        if serial:
            out["serial"] = serial[0].upper()
            j = rest.index(serial[0])
            nums = [int(x) for x in rest[:j] if x.isdigit()]      # слот, PON перед серийником
            tail = [int(x) for x in rest[j + 1:] if x.isdigit()]  # порт на терминале — после
            if tail:
                out["uni"] = tail[0]
    # серийник: перед ним слот и PON, после — порт терминала (если он вообще задан)
    if "serial" in out:
        if "uni" in out:                     # формат без слота: vlan/ponid/onusn/uniid
            if len(nums) >= 2:
                out["slot"], out["pon"] = nums[0], nums[1]
            elif len(nums) == 1:
                out["pon"] = nums[0]
        else:                                # старый формат со слотом: vlan/slot/ponid/onusn
            if len(nums) >= 2:
                out["slot"], out["pon"] = nums[0], nums[1]
            elif len(nums) == 1:
                out["slot"] = nums[0]
        return out
    # два расклада чисел: (слот, PON, ONU) или (PON, ONU) — если слот не задан
    if len(nums) >= 3:
        out["slot"], out["pon"], out["onuid"] = nums[0], nums[1], nums[2]
    elif len(nums) == 2:
        out["pon"], out["onuid"] = nums[0], nums[1]
    elif len(nums) == 1:
        out["onuid"] = nums[0]
    return out


def collect(verbose: bool = False) -> dict:
    """Снять аренды с BRAS и записать привязки MAC → ONU. Только чтение с BRAS."""
    with bras.open_bras() as api:
        rows = api.talk(["/ip/dhcp-server/lease/print", LEASE_SQL])

    conn = _connect()
    try:
        ensure_schema(conn)
        serials: dict[str, list[tuple[int, int]]] = {}
        places: dict[tuple[int, int], list[tuple[int, int]]] = {}   # (порт, ONU) → [(голова, индекс)]
        onumacs: dict[str, list[tuple[int, int]]] = {}
        state: dict[tuple[int, int], int | None] = {}               # (голова, индекс) → код состояния
        profiles = {d: p for d, p in conn.execute("select id, pon_profile from devices")}
        for dev, idx, sn, port, num, omac, st in conn.execute(
                "select device_id, onu_index, serial, pon_port, onu_no, onu_mac, status from onus"):
            state[(int(dev), int(idx))] = st
            if sn:
                serials.setdefault(sn.upper(), []).append((int(dev), int(idx)))
            if omac:
                onumacs.setdefault(mac_bytes(omac) or re.sub(r"[^0-9a-f]", "", omac.lower()),
                                   []).append((int(dev), int(idx)))
            pnum = re.findall(r"\d+", port or "")
            if pnum:
                places.setdefault((int(pnum[-1]), int(num)), []).append((int(dev), int(idx)))
        known = {rid: int(dev) for rid, dev in conn.execute("select rid, device_id from opt82_heads")}

        parsed, unknown_format, no_onu, ambiguous = [], 0, 0, 0
        for r in rows:
            cid = r.get("agent-circuit-id") or ""
            if not cid:
                continue
            hit = parse_cid(cid)
            if not hit:
                unknown_format += 1
                continue
            mac = (r.get("mac-address") or "").upper()
            if hit.get("serial"):
                cands = serials.get(hit["serial"], [])
            elif hit.get("onumac"):
                cands = onumacs.get(hit["onumac"], [])
            elif hit.get("pon") is not None and hit.get("onuid") is not None:
                cands = places.get((hit["pon"], hit["onuid"]), [])
            else:
                unknown_format += 1          # ни MAC, ни серийника, ни номера ONU
                continue
            if not cands:
                no_onu += 1
                continue
            # уточняем голову: сначала по remote-id, потом по MAC-таблицам голов
            if len(cands) > 1:
                dev_hint = known.get(_head_of(r, hit))
                same_head = [c for c in cands if c[0] == dev_hint]
                if same_head:
                    cands = same_head
                else:
                    seen = {(int(d), int(i)) for d, i in conn.execute(
                        "select device_id, if_index from mac_seen where upper(mac)=?", (mac,))}
                    narrowed = [c for c in cands if c in seen]
                    if narrowed:
                        cands = narrowed
                if len(cands) > 1:
                    # на голове бывает два ONU с одним серийником (переехал, старая запись осталась):
                    # берём тот, который сейчас в работе
                    up = [c for c in cands if state.get(c) in ONU_UP.get(profiles.get(c[0]), set())]
                    if len(up) == 1:
                        cands = up
                if len(cands) > 1:
                    ambiguous += 1
                    continue
            parsed.append((r, hit, cands))

        # голова для каждого remote-id: та, где нашлось больше всего её серийников
        votes: dict[str, dict[int, int]] = {}
        for r, hit, cands in parsed:
            rid = _head_of(r, hit)
            if not rid:
                continue
            for dev, _idx in cands:
                votes.setdefault(rid, {})
                votes[rid][dev] = votes[rid].get(dev, 0) + 1
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for rid, tally in votes.items():
            best = max(tally, key=tally.get)
            if known.get(rid) != best:
                conn.execute("insert into opt82_heads (rid, device_id, seen_at) values (?,?,?) "
                             "on conflict(rid) do update set device_id=excluded.device_id, "
                             "seen_at=excluded.seen_at", (rid, best, now))
                known[rid] = best

        written = 0
        for r, hit, cands in parsed:
            rid = _head_of(r, hit)
            dev = known.get(rid)
            match = [c for c in cands if c[0] == dev] if dev else []
            if not match and len(cands) == 1:
                match = cands
            if len(match) != 1:
                ambiguous += 1
                continue
            device_id, onu_index = match[0]
            conn.execute(
                "insert into lease82 (mac, ip, device_id, onu_index, serial, onuid, vlan, cid, "
                "hostname, seen_at) values (?,?,?,?,?,?,?,?,?,?) "
                "on conflict(mac) do update set ip=excluded.ip, device_id=excluded.device_id, "
                "onu_index=excluded.onu_index, serial=excluded.serial, onuid=excluded.onuid, "
                "vlan=excluded.vlan, cid=excluded.cid, hostname=excluded.hostname, "
                "seen_at=excluded.seen_at",
                ((r.get("mac-address") or "").upper(), r.get("address") or r.get("active-address"),
                 device_id, onu_index, hit.get("serial"), hit.get("onuid"), hit.get("vlan"),
                 r.get("agent-circuit-id"), r.get("host-name"), now))
            written += 1

        conn.execute("delete from lease82 where seen_at < datetime('now', '-3 days')")
        conn.commit()
        by_dev = dict(conn.execute("select device_id, count(*) from lease82 group by device_id"))

        stats = {
            "аренд всего": len(rows),
            "с circuit-id": sum(1 for r in rows if r.get("agent-circuit-id")),
            "записано": written,
            "непонятный формат": unknown_format,
            "ONU не нашлась": no_onu,
            "неоднозначно": ambiguous,
            "по головам": by_dev,
        }
        if verbose:
            for k, v in stats.items():
                print(f"  {k}: {v}")
        return stats
    finally:
        conn.close()


def by_ip(ip: str) -> dict | None:
    """Кто обслуживает этот адрес: голова, ONU, серийник (для поддержки)."""
    conn = _connect()
    try:
        ensure_schema(conn)
        row = conn.execute("select device_id, onu_index, serial, onuid, mac, seen_at "
                           "from lease82 where ip=?", (ip,)).fetchone()
    finally:
        conn.close()
    return dict(zip(("device_id", "onu_index", "serial", "onuid", "mac", "seen_at"), row)) if row else None


def main() -> int:
    try:
        stats = collect(verbose=True)
    except bras.RosError as exc:
        if "BRAS не заведён" in str(exc):
            print("BRAS не заведён — нечего собирать")
            return 0
        print(f"ошибка BRAS: {exc}")
        return 1
    print("итого:", stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
