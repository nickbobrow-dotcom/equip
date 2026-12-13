#!/usr/bin/env python3
"""Раскатка aging 1200 на парк D-Link.

Для каждого управляемого D-Link: выставить config fdb aging_time 1200,
прочитать обратно, сохранить в flash. Магистральные (сумма fdb_macs > 1500)
пропускаются. Результат — построчно в лог и итоговая сводка.
"""
import re
import sqlite3
import sys
import time

sys.path.insert(0, "/var/lib/equip/scripts")
sys.path.insert(0, "/var/www/equip")
import access

TARGET = "1200"
SKIP_FDB = 1500
LOG = "/var/lib/equip/reports/aging_rollout_20261029.log"

c = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
c.row_factory = sqlite3.Row

rows = c.execute("""
    select d.id, d.ip, d.model, coalesce(sum(p.fdb_macs),0) as fdb
    from devices d left join ports p on p.device_id=d.id
    where d.model like 'D-Link%' and d.access_ok=1
    group by d.id order by d.ip
""").fetchall()

log = open(LOG, "w")
ok, saved, skipped, failed = [], [], [], []


def send(cli, cmd, wait=1.6):
    cli.send(cmd)
    return cli.read(wait).replace("\r", "")


for r in rows:
    ip = r["ip"]
    if r["fdb"] > SKIP_FDB:
        skipped.append((ip, r["model"], r["fdb"]))
        log.write(f"{ip:<15} ПРОПУСК магистральный fdb={r['fdb']}\n")
        continue
    cli = None
    try:
        d = dict(c.execute("select * from devices where ip=?", (ip,)).fetchone())
        cli = access._Telnet(ip, 23, timeout=4.0)
        time.sleep(0.9)
        cli.read(1.6)
        cli.send(d["access_login"] or "admin")
        cli.read(1.1)
        cli.send(access.password_of(d) or "")
        cli.read(1.5)
        cli.send("")
        cli.read(0.8)

        send(cli, f"config fdb aging_time {TARGET}")
        out = send(cli, "show fdb aging_time", 1.8)
        m = re.search(r"=\s*(\d+)", out)
        got = m.group(1) if m else "?"
        if got != TARGET:
            failed.append((ip, r["model"], f"значение {got}"))
            log.write(f"{ip:<15} {r['model'][:24]:<26} НЕ ПРИНЯТО (aging={got})\n")
            continue
        ok.append((ip, r["model"]))
        out_save = send(cli, "save", 3.0)
        done = "Done" in out_save or "done" in out_save or "Saving" in out_save
        saved.append((ip, r["model"], done))
        log.write(f"{ip:<15} {r['model'][:24]:<26} aging={got} save={'да' if done else 'нет ответа'}\n")
        log.flush()
    except Exception as e:
        failed.append((ip, r["model"], type(e).__name__))
        log.write(f"{ip:<15} {r['model'][:24]:<26} ОШИБКА {type(e).__name__}\n")
        log.flush()
    finally:
        if cli:
            try:
                cli.close()
            except Exception:
                pass

print(f"всего устройств: {len(rows)}")
print(f"выставлено и сохранено: {len(saved)}")
print(f"пропущено магистральных: {len(skipped)}")
print(f"ошибок: {len(failed)}")
for ip, model, why in failed:
    print(f"   ошибка: {ip} {model} — {why}")
for ip, model, fdb in skipped:
    print(f"   пропуск: {ip} {model} fdb={fdb}")
log.write(f"\nИТОГО: выставлено {len(saved)}, пропущено {len(skipped)}, ошибок {len(failed)}\n")
log.close()
