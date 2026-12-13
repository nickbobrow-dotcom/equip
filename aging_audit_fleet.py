#!/usr/bin/env python3
"""Аудит aging по всему парку: SNMP dot1dTpAgingTime с каждого устройства."""
import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor

OID = "1.3.6.1.2.1.17.4.2.0"
c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row
rows = c.execute("select ip, model, vendor, community from devices order by vendor, ip").fetchall()


def one(r):
    ip = r["ip"]
    comm = (r["community"] or "public")
    comm = comm.decode() if isinstance(comm, bytes) else comm
    for cm in (comm, "public"):
        if not cm:
            continue
        try:
            p = subprocess.run(["snmpget", "-v", "2c", "-c", cm, "-t", "2", "-r", "1", ip, OID],
                               capture_output=True, text=True, timeout=12)
        except Exception:
            break
        out = (p.stdout or "").strip()
        if "INTEGER:" in out:
            return {"ip": ip, "model": r["model"], "vendor": r["vendor"],
                    "aging": out.split("INTEGER:")[-1].strip()}
        if "No Such Object" in out or "noSuchName" in out.lower():
            return {"ip": ip, "model": r["model"], "vendor": r["vendor"], "aging": "нет OID"}
    return {"ip": ip, "model": r["model"], "vendor": r["vendor"], "aging": "нет ответа"}


res = []
with ThreadPoolExecutor(max_workers=24) as ex:
    for out in ex.map(one, rows):
        res.append(out)

from collections import Counter
print("всего опрошено:", len(res))
print("\naging по парку:")
for k, v in Counter(x["aging"] for x in res).most_common():
    print(f"   {k:<12}{v}")

print("\nпо вендорам:")
vend = {}
for x in res:
    vend.setdefault(x["vendor"], Counter())[x["aging"]] += 1
for v, cnt in vend.items():
    print(f"   {str(v)[:10]:<12}" + ", ".join(f"{k}={n}" for k, n in cnt.most_common()))

bad = [x for x in res if x["aging"] not in ("600", "1200")]
print(f"\nне на целевом ({len(bad)}):")
for x in bad:
    print(f"   {x['ip']:<15}{str(x['model'])[:24]:<26}{x['aging']}")

json.dump(res, open("/var/lib/equip/reports/aging_audit_fleet.json", "w"), ensure_ascii=False, indent=1)
