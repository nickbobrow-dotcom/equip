#!/usr/bin/env python3
"""Удаление мёртвых дублей ONU на ZTE C320.

Дубль — один серийник, зарегистрированный на голове дважды (ONU переехал,
авторегистрация добавила вторую запись, старая осталась). Удаляем ту запись,
которая не в работе и не имеет ни MAC в таблицах, ни аренд, при условии что
вторая запись того же серийника живая.

    python3 zte_dedup.py 112            # показать, что будет удалено
    python3 zte_dedup.py 112 --apply    # удалить и записать конфиг
"""
import re
import shutil
import sys
import time

sys.path.insert(0, "/var/www/equip")
import zte_c320 as Z

UP = {"zte_c320": {3}}
LOG = "/var/lib/equip/zte_dedup.log"


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line, flush=True)
    with open(LOG, "a") as fh:
        fh.write(line + "\n")


def registrations(text: str) -> dict[str, list[tuple[str, int]]]:
    """{серийник: [(порт вида 1/2/5, номер ONU)]} из сохранённого конфига."""
    out: dict[str, list[tuple[str, int]]] = {}
    port = None
    for line in text.split("\n"):
        m = re.match(r"interface gpon-olt_(\S+)", line.strip())
        if m:
            port = m.group(1)
            continue
        m = re.match(r"\s*onu (\d+) type \S+ sn (\S+)", line)
        if m and port:
            out.setdefault(m.group(2).upper(), []).append((port, int(m.group(1))))
    return out


def ghosts(dev: int, regs: dict[str, list[tuple[str, int]]]) -> list[tuple[str, str, int]]:
    """[(серийник, порт, номер)] — регистрации, у которых есть живой дубль."""
    import sqlite3
    conn = sqlite3.connect("file:/var/lib/equip/equip.sqlite3?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select upper(serial), pon_port, onu_no, status,"
            " (select count(*) from mac_seen m where m.device_id=o.device_id and m.if_index=o.onu_index),"
            " (select count(*) from lease82 l where l.device_id=o.device_id and l.onu_index=o.onu_index)"
            " from onus o where device_id=? and serial is not null", (dev,)).fetchall()
    finally:
        conn.close()
    dead: list[tuple[str, str, int]] = []
    for sn, port, num, status, macs, leases in rows:
        if len(regs.get(sn, [])) < 2:
            continue
        if status in UP["zte_c320"] or macs or leases:
            continue
        if not port or not num:
            continue
        twin_live = False
        for other_port, other_num in regs[sn]:
            if (other_port, other_num) == (port.replace("gpon_", ""), num):
                continue
            for sn2, p2, n2, st2, m2, l2 in rows:
                if sn2 == sn and (p2 or "").replace("gpon_", "") == other_port and n2 == other_num:
                    twin_live = twin_live or st2 == 3
        if twin_live:
            dead.append((sn, port.replace("gpon_", ""), num))
    return dead


def main() -> int:
    dev = int(sys.argv[1])
    apply = "--apply" in sys.argv
    ip = Z._ip(dev)
    s = Z.Session(ip)
    try:
        s.login()
        text = (Z.config_via_ftp(s, ip) or "").replace("\r", "")
    finally:
        s.close()
    regs = registrations(text)
    todo = ghosts(dev, regs)
    log(f"ZTE {ip}: ONU в конфиге {sum(len(v) for v in regs.values())}, "
        f"серийников дважды {sum(1 for v in regs.values() if len(v) > 1)}, мёртвых дублей {len(todo)}")
    for sn, port, num in todo[:60]:
        log(f"   снести {sn} — gpon-olt_{port} onu {num}")
    if not apply or not todo:
        return 0

    snapdir = f"/var/lib/equip/configs_backup/{time.strftime('%Y%m%d')}"
    import os
    os.makedirs(snapdir, exist_ok=True)
    path = f"{snapdir}/zte-{ip}-before-dedup-{time.strftime('%H%M%S')}.txt"
    open(path, "w").write(text)
    log(f"   снимок конфига: {path}")

    s = Z.Session(ip)
    done = 0
    try:
        s.login()
        s.cmd("configure terminal", quiet=1.2, cap=10.0)
        for sn, port, num in todo:
            s.cmd(f"interface gpon-olt_{port}", quiet=1.2, cap=12.0)
            out = s.cmd(f"no onu {num}", quiet=1.2, cap=15.0)
            s.cmd("exit", quiet=0.9, cap=10.0)
            if "Error" in out or "Invalid" in out:
                log(f"   не удалось {sn} onu {num}: {out.strip().splitlines()[-1][:60]}")
            else:
                done += 1
        s.cmd("exit", quiet=1.0, cap=10.0)
        log(f"   удалено {done} из {len(todo)}")
        if done:
            log("   write: " + " ".join(s.cmd("write", quiet=1.5, cap=90.0).split())[:60])
    finally:
        s.close()

    s2 = Z.Session(ip)
    try:
        s2.login()
        after = (Z.config_via_ftp(s2, ip) or "").replace("\r", "")
    finally:
        s2.close()
    regs2 = registrations(after)
    log(f"   после чистки: ONU {sum(len(v) for v in regs2.values())}, "
        f"серийников дважды {sum(1 for v in regs2.values() if len(v) > 1)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
