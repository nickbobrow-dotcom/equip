#!/usr/bin/env python3
"""Второй проход: нормализация имён портов (Slot0/N, 1:N, N) + проверка без учёта регистра."""
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access

LOG = "/var/lib/equip/reports/lldp_off_pass2_20261029.log"
ONLY = [a for a in sys.argv[1:] if re.match(r"^\d+\.\d+\.\d+\.\d+$", a)]


def ranges(nums):
    nums = sorted(set(nums))
    out, start, prev = [], None, None
    for n in nums:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append((start, prev)); start = prev = n
    if start is not None:
        out.append((start, prev))
    return ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in out)


def portno(name):
    m = re.findall(r"\d+", name or "")
    return int(m[-1]) if m else None


def rd(cli, w=1.6):
    time.sleep(0.45)
    out = cli.read(w).replace("\r", "")
    n = 0
    while "--More--" in out and n < 6:
        cli.send(" "); time.sleep(0.3); out += cli.read(1.2).replace("\r", ""); n += 1
    return out


def send(cli, s, w=1.6):
    cli.send(s)
    return rd(cli, w)


def login(d, cr_only=False):
    cli = access._Telnet(d["ip"], 23, timeout=5.0)
    time.sleep(1.0); cli.read(1.8)
    cli.send(d["access_login"] or "admin"); time.sleep(0.55); cli.read(1.1)
    cli.send(access.password_of(d) or ""); time.sleep(0.9); cli.read(1.6)
    cli.send(""); time.sleep(0.4); cli.read(0.7)
    return cli


def work(row):
    d = dict(row)
    ip, model = d["ip"], d["model"]
    conn = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    pr = conn.execute("select if_name, usage from ports where device_id=? order by if_index", (d["id"],)).fetchall()
    conn.close()
    acc = [portno(r["if_name"]) for r in pr if r["usage"] == "abonent"]
    upl = [portno(r["if_name"]) for r in pr if r["usage"] == "uplink"]
    acc = [x for x in acc if x]
    if not acc:
        return ip, model, "нет абонентских портов"
    cli = None
    try:
        cli = login(d)
        chk = send(cli, f"show lldp ports {acc[0]}", 2.2).lower()
        if "admin status" in chk and "disabled" in chk:
            return ip, model, "уже выключен (проверено)"
        out = send(cli, f"config lldp ports {ranges(acc)} admin_status disable", 2.0)
        chk2 = send(cli, f"show lldp ports {acc[0]}", 2.2).lower()
        ok = "admin status" in chk2 and "disabled" in chk2
        sv = send(cli, "save", 3.5)
        return ip, model, ("выключен" if ok else "НЕ выключился") + f", save={'OK' if ('success' in sv.lower() or '[ok]' in sv.lower()) else '?'}"
    except Exception as e:
        return ip, model, f"ошибка {type(e).__name__}"
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass


q = "select * from devices where access_ok=1 and model like 'D-Link%'"
if ONLY:
    q += " and ip in (%s)" % ",".join("?" * len(ONLY))
rows = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
rows.row_factory = sqlite3.Row
devs = rows.execute(q + " order by ip", ONLY).fetchall()

log = open(LOG, "w")
res = []
with ThreadPoolExecutor(max_workers=4) as ex:
    for out in ex.map(work, devs):
        res.append(out)
        log.write(f"{out[0]:<15}{out[1][:22]:<24}{out[2]}\n"); log.flush()

from collections import Counter
print(dict(Counter(r[2].split(",")[0] for r in res)))
for r in res:
    if "НЕ выключ" in r[2] or "ошибка" in r[2] or "нет абон" in r[2]:
        print(f"   {r[0]:<15}{r[1][:22]:<24}{r[2]}")
log.close()
