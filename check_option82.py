#!/usr/bin/env python3
"""Проверка: где на самом деле включены dhcp-snooping и option82.

Читает сохранённый конфиг каждой головы под шейпером и выводит строки, относящиеся к DHCP.
Только чтение.
"""
import json
import sys

sys.path.insert(0, "/var/www/equip")
import olt_shaper as S

OUT = "/var/lib/equip/option82_state.json"


def _db(sql: str):
    import sqlite3
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def device_ip(dev: int) -> str:
    return _db(f"select ip from devices where id={int(dev)}")[0][0]


def config_text(dev: int, fam: str) -> tuple[str, str]:
    """(текст конфига, источник) для головы любого семейства."""
    if fam == "cdata_fd1108s":
        import cdata_epon11 as E
        s = E.Session(device_ip(dev))
        try:
            s.login()
            return s.cmd("show running-config all", wait=0.5, quiet=1.0, cap=120.0).replace("\r", ""), "cli"
        finally:
            s.close()
    if fam == "zte_c320":
        import zte_c320 as Z
        s = Z.Session(device_ip(dev))
        try:
            s.login()
            return (Z.config_via_ftp(s, device_ip(dev)) or "").replace("\r", ""), "ftp"
        finally:
            s.close()
    if fam == "bdcom_epon":
        import bdcom_epon as B
        s = B.Session(device_ip(dev))
        try:
            s.login()
            return s.cmd("show running-config").replace("\r", ""), "cli"
        finally:
            s.close()
    head = S.Head(dev)
    try:
        head.login()
        return (S.config_from_tftp(head, dev) or "").replace("\r", ""), "tftp"
    finally:
        head.close()


def main() -> int:
    rows = []
    for dev, ip, fam in _db("select id, ip, pon_profile from devices where shaper=1 order by id"):
        try:
            text, src = config_text(dev, fam)
        except Exception as exc:  # noqa: BLE001
            rows.append({"id": dev, "ip": ip, "family": fam, "error": str(exc)[:120]})
            print(f"{ip:<16} {fam:<14} ОШИБКА: {str(exc)[:80]}", flush=True)
            continue
        lines = [l.strip() for l in text.split("\n")
                 if "dhcp-snooping" in l.lower() or "dhcp-option82" in l.lower()
                 or "option82" in l.lower() or "dhcp snooping" in l.lower()]
        snoop = any(l.lower().startswith(("dhcp-snooping enable", "ip dhcp snooping enable",
                                          "ip dhcp-relay snooping", "dhcp-option82 enable"))
                    for l in lines)
        opt82 = any("option82" in l.lower() and "enable" in l.lower() for l in lines)
        rows.append({"id": dev, "ip": ip, "family": fam, "source": src,
                     "snooping": snoop, "option82": opt82, "lines": lines[:8]})
        print(f"{ip:<16} {fam:<14} snooping={'да' if snoop else 'нет'} option82={'да' if opt82 else 'нет'} "
              f"строк={len(lines)} ({src})", flush=True)
    with open(OUT, "w") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)
    print("сохранено:", OUT, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
