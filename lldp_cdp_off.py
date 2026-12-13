#!/usr/bin/env python3
"""Снять LLDP с абонентских портов на D-Link и CDP на Cisco (аплинки не трогаем).

D-Link: config lldp ports <список> admin_status disable  + save
Cisco : interface range <список> → no cdp enable        + write memory
"""
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access

LOG = "/var/lib/equip/reports/lldp_cdp_off_20261029.log"
ONLY = [a for a in sys.argv[1:] if re.match(r"^\d+\.\d+\.\d+\.\d+$", a)]

c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row


def ranges(nums):
    nums = sorted(set(nums))
    out, start, prev = [], None, None
    for n in nums:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append((start, prev))
            start = prev = n
    if start is not None:
        out.append((start, prev))
    return ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in out)


def ports_of(conn, dev_id):
    rows = conn.execute("select if_name, usage from ports where device_id=? order by if_index", (dev_id,)).fetchall()
    acc, upl = [], []
    for r in rows:
        name = (r["if_name"] or "").strip()
        (acc if r["usage"] == "abonent" else upl if r["usage"] == "uplink" else []).append(name)
    return acc, upl


def rd(cli, w=1.6):
    time.sleep(0.5)
    out = cli.read(w).replace("\r", "")
    n = 0
    while "--More--" in out and n < 6:
        cli.send(" ")
        time.sleep(0.3)
        out += cli.read(1.2).replace("\r", "")
        n += 1
    return out


def send(cli, s, w=1.6):
    cli.send(s)
    return rd(cli, w)


def login(d):
    cli = access._Telnet(d["ip"], 23, timeout=5.0)
    time.sleep(1.0)
    cli.read(1.8)
    cli.send(d["access_login"] or "admin"); time.sleep(0.55); cli.read(1.1)
    cli.send(access.password_of(d) or ""); time.sleep(0.9); cli.read(1.6)
    cli.send(""); time.sleep(0.4); cli.read(0.7)
    return cli


def work(row):
    d = dict(row)
    ip, model = d["ip"], d["model"]
    conn = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    acc, upl = ports_of(conn, d["id"])
    conn.close()
    cli = None
    try:
        if model.startswith("D-Link"):
            nums = []
            for n in acc:
                m = re.match(r"1/(\d+)$", n)
                if not m:
                    return ip, model, "пропуск: нестандартный порт " + n
                nums.append(int(m.group(1)))
            if not nums:
                return ip, model, "нет абонентских портов в базе"
            cli = login(d)
            plist = ranges(nums)
            out = send(cli, f"config lldp ports {plist} admin_status disable", 2.0)
            if "Success" not in out:
                return ip, model, "команда не принята: " + " ".join(out.split())[-60:]
            chk = send(cli, f"show lldp ports {nums[0]}", 2.2)
            if "Disabled" not in chk:
                return ip, model, f"порт {nums[0]} не выключился"
            up = ""
            if upl:
                m = re.match(r"1/(\d+)$", upl[0])
                if m:
                    upo = send(cli, f"show lldp ports {m.group(1)}", 2.2)
                    up = "Disabled" if "Disabled" in upo else "жив"
            sv = send(cli, "save", 3.5)
            ok = "Success" in sv or "OK" in sv
            return ip, model, f"LLDP off на {len(nums)} портах, аплинк {up or '—'}, save={'OK' if ok else '?'}"
        if model.startswith("Cisco"):
            if not acc:
                return ip, model, "нет абонентских портов в базе"
            cli = login(d)
            send(cli, "enable", 1.2)
            send(cli, "configure terminal", 1.2)
            by_prefix = {}
            for n in acc:
                m = re.match(r"([A-Za-z]+)(\d+)/(\d+)$", n)
                if not m:
                    continue
                by_prefix.setdefault(m.group(1), []).append(int(m.group(3)))
            for pref, nums in by_prefix.items():
                send(cli, f"interface range {pref}0/{ranges(nums)}", 1.4)
                send(cli, "no cdp enable", 1.4)
            send(cli, "end", 1.2)
            chk = send(cli, "show cdp interface", 2.2)
            left = re.findall(r"Fa0/\d+", chk)
            sv = send(cli, "write memory", 3.5)
            return ip, model, f"CDP off, осталось в show cdp interface: {len(left)}, save={'OK' if '[OK]' in sv else '?'}"
        return ip, model, "не наш вендор"
    except Exception as e:
        return ip, model, f"ошибка {type(e).__name__}"
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass


q = """select * from devices where access_ok=1 and (model like 'D-Link%' or model like 'Cisco%')"""
if ONLY:
    q += " and ip in (%s)" % ",".join("?" * len(ONLY))
rows = c.execute(q + " order by model, ip", ONLY).fetchall()

log = open(LOG, "a")
with ThreadPoolExecutor(max_workers=4) as ex:
    for out in ex.map(work, rows):
        line = f"{out[0]:<15}{out[1][:20]:<22}{out[2]}"
        print(line)
        log.write(line + "\n")
        log.flush()
log.close()
