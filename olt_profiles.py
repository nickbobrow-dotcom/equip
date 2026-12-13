#!/usr/bin/env python3
"""Заводит на голове набор профилей скорости, как на эталонной голове 132.

Идемпотентно: сначала читает, что уже есть, и создаёт только отсутствующие.
В конце — сохранение конфига (у 16-й и 12-й серии это `save`; у 11-й — другое, туда не ходим).

Запуск: make_profiles.py 122 [179 ...]
"""
from __future__ import annotations

import re
import sys

sys.path.insert(0, "/var/www/equip")
import olt_shaper as S  # noqa: E402

# Эталонный набор с головы 132: id = Мбит, для 300 и выше — 251..255.
SET = [(1, 1), (10, 10), (15, 15), (20, 20), (25, 25), (30, 30), (50, 50), (75, 75),
       (100, 100), (200, 200), (251, 300), (252, 400), (253, 500), (254, 800), (255, 1000)]


def existing(dev: int) -> set[int]:
    head = S.Head(dev)
    try:
        head.login()
        head.cmd("end")
        head.cmd("end")
        out = head.cmd("show traffic-profile all").replace("\r", "")
    finally:
        head.close()
    if "There is no profile" in out:
        return set()
    return {int(m.group(1)) for m in re.finditer(r"^\s*(\d+)\s+speed_\d+m\b", out, re.M)}


def make(dev: int) -> int:
    have = existing(dev)
    todo = [(pid, mbit) for pid, mbit in SET if pid not in have]
    print(f"голова {dev}: профилей уже {len(have)}, завести {len(todo)}")
    if not todo:
        return 0
    head = S.Head(dev)
    ok, bad = 0, []
    try:
        head.login()
        head.cmd("end")
        head.cmd("end")
        head.cmd("config")
        for pid, mbit in todo:
            out = head.cmd(f"traffic-profile profile-id {pid} profile-name speed_{mbit}m "
                           f"cir {mbit * 1000} pir {mbit * 1000}")
            if re.search(r"error|unknown|% ", out, re.I):
                bad.append((pid, " ".join(out.split())[-80:]))
            else:
                ok += 1
        print(f"   создано {ok} из {len(todo)}")
        for pid, err in bad:
            print(f"   ОШИБКА профиля {pid}: {err}")
        if ok:
            out = head.cmd("save").replace("\r", "")
            print("   save:", " ".join(out.split())[-120:])
    finally:
        head.close()
    after = existing(dev)
    print(f"   сейчас на голове профилей: {len(after)} → {sorted(after)}")
    return 0 if not bad else 1


if __name__ == "__main__":
    rc = 0
    for d in (int(x) for x in sys.argv[1:]):
        rc |= make(d)
    raise SystemExit(rc)
