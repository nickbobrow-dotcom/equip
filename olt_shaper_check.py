#!/usr/bin/env python3
"""Сверка головы с планом: что реально лежит в её конфиге против того, что собирается применяться.

Снимает с головы её конфиг (16-я серия — `show saved-config`, 12-я — `show current-config`) и сравнивает
привязки (`ont port car` у 16-й, `ont-srvprofile-id` в строке регистрации у 12-й)
с планом по этой же голове — одно чтение вместо обхода 200+ ONU. Заодно приводит состояние
(`shaper_state`) к тому, что реально стоит на голове: частая проверка в кроне сверяется с ним, и если
состояние не лечить, она будет считать чужие правки уже применёнными.

    olt_shaper_check.py                 # все головы с включённым шейпером
    olt_shaper_check.py --olt 132       # только одна
    olt_shaper_check.py --fix           # при расхождении дописать голову по плану (для крона)
    olt_shaper_check.py --olt 132 --keep /tmp/head132-config.txt   # сохранить снятый конфиг

Код возврата: 0 — всё совпало, 1 — есть расхождения, 2 — голову не удалось прочитать.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import olt_shaper as S  # noqa: E402

DB = S.DB


def enabled_heads() -> list[int]:
    """Головы, у которых в панели включена галочка «ограничивать скорость абонентов»."""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return [int(r[0]) for r in conn.execute("select id from devices where shaper=1 order by id")]
    finally:
        conn.close()


TODO: dict[int, dict[int, int]] = {}     # голова -> {индекс ONU: профиль}, что разошлось с планом
LIMITS: dict[int, list[int]] = {}        # голова -> профили, внутри которых нет ограничения
TFTP_OK = [True]                         # в этом проходе приёмник ещё может отдать конфиг


def check_head(dev: int, keep: str | None = None) -> int:
    """0 — совпало, 1 — расхождения, 2 — голову не прочитать."""
    S.OLT_ID = dev
    # Терминал-магистраль с лимитом — снимаем (общий шаг для всех семейств).
    ups = S.uplink_onus(dev)
    stale = [o for o in S.state_all(dev) if o in ups]
    if stale:
        cleared = S.clear_limits(dev, stale)
        S.state_forget(dev, cleared)
        if cleared:
            print(f"голова {dev}: снят лимит с {len(cleared)} терминалов-магистралей (метка в панели)")
        left = [o for o in stale if o not in cleared]
        if left:
            print(f"голова {dev}: у {len(left)} терминалов-магистралей лимит ещё стоит — "
                  f"снять на этом семействе движок не умеет, нужно вручную")
    if S.is_epon11(dev):                   # 11-я серия: свой движок и своя сверка
        import cdata_epon11
        return cdata_epon11.check(dev, keep)
    if S.is_bdcom(dev):                    # BDCOM P3310: своя сверка по running-config
        import bdcom_epon
        return bdcom_epon.check(dev, keep)
    if S.is_zte(dev):                      # ZTE C320: сверка по line-профилям в конфиге
        import zte_c320
        return zte_c320.check(dev, keep)
    plan = S.build_plan(quiet=True)
    places = S.onu_places(dev)
    planned = {places[onu]: pid for onu, pid in plan.items() if onu in places}
    up_places = {places[o] for o in S.uplink_onus(dev) if o in places}

    try:
        head = S.Head(dev)
        try:
            head.login()
            if head.epon:
                head.to_config()
            # TFTP быстрее и точнее экрана. Если файл не пришёл, не ждём 60 с на каждой голове:
            # сверка держит shaper.lock, а пятиминутка в это время пропускается.
            text = ""
            if TFTP_OK[0]:
                text = (S.config_from_tftp(head, dev, wait=20) or "").replace("\r", "")
                if "ont " not in text:
                    TFTP_OK[0] = False
                    print(f"   {head.row['ip']}: TFTP не отдал конфиг — дальше с экрана")
            if "ont " not in text:             # не пришёл — читаем с экрана, как раньше
                if head.epon:
                    text = S.de_term(head.cmd("show current-config").replace("\r", ""))
                else:
                    head.cmd("end")
                    head.cmd("end")
                    text = S.de_term(head.cmd("show saved-config").replace("\r", ""))
            # Мало привязать ONU к профилю: ограничение живёт ВНУТРИ сервисного профиля.
            # В снятом конфиге оно видно строкой `port eth 1 ds-policing N` — берём оттуда: и точно,
            # и не нужно читать с экрана каждый профиль по отдельности.
            got_limits = S.profile_limits(text) if head.epon else {}
            # Ожидаем не сам id сервис-профиля, а профиль полосы, на который мы его перевели
            # (201..220): привязанный профиль нельзя изменить, поэтому буфер живёт отдельным.
            want = {v: S.TRAFFIC_ID.get(S.mbit_of_pid(v), v) for v in planned.values()}
            limit_bad = (sorted(v for v, tid in want.items() if got_limits.get(v) != tid)
                         if head.epon else [])
            LIMITS[dev] = limit_bad
        finally:
            head.close()
    except Exception as exc:               # noqa: BLE001 — головы может не быть на связи
        print(f"голова {dev}: не удалось прочитать конфиг — {exc}")
        return 2

    lines = [l.rstrip() for l in text.split("\n")]
    if keep:
        with open(keep, "w") as f:
            f.write("\n".join(lines))
        print(f"голова {dev}: конфиг сохранён в {keep} ({len(lines)} строк)")

    in_config: dict[tuple[int, int], int] = {}
    for line in lines:
        m = re.match(r"\s*ont port car (\d+) (\d+) eth (\d+) outbound (\d+)", line)
        if not m:                          # EPON: привязка живёт в строке регистрации ONU
            m = re.search(r"^\s*ont add (\d+) (\d+) .*?ont-srvprofile-id (\d+)\s*$", line)
            if m:
                port, onu, pid = (int(x) for x in m.groups())
                in_config[(port, onu)] = pid
                continue
        if m:
            port, onu, _eth, pid = (int(x) for x in m.groups())
            in_config[(port, onu)] = pid

    # Расхождения в терминах индексов ONU — чтобы --fix дописывал только их, а не весь план.
    TODO[dev] = {onu: pid for onu, pid in plan.items()
                 if onu in places and in_config.get(places[onu]) != pid}

    missing = [(k, v) for k, v in planned.items() if k not in in_config]
    wrong = [(k, v, in_config[k]) for k, v in planned.items() if k in in_config and in_config[k] != v]
    extra = [k for k in in_config if k not in planned and k not in up_places]

    print(f"голова {dev}: в конфиге {len(in_config)} строк 'ont port car' — "
          + ", ".join(f"{p}: {c}" for p, c in sorted(Counter(in_config.values()).items())))
    print(f"          в плане {len(planned)} ONU — "
          + ", ".join(f"{p}: {c}" for p, c in sorted(Counter(planned.values()).items())))
    print(f"          не записано: {len(missing)} | профиль не совпал: {len(wrong)} | "
          f"лишних в конфиге: {len(extra)}")
    for k, v in missing[:10]:
        print(f"            НЕТ в конфиге: порт {k[0]}/ONU {k[1]} (ожидали профиль {v})")
    for k, v, got in wrong[:10]:
        print(f"            РАСХОЖДЕНИЕ: порт {k[0]}/ONU {k[1]} ожидали {v}, стоит {got}")
    for k in extra[:10]:
        print(f"            лишний в конфиге: порт {k[0]}/ONU {k[1]} профиль {in_config[k]}")
    for cls in limit_bad:
        print(f"            ПРОФИЛЬ БЕЗ ОГРАНИЧЕНИЯ: сервисный профиль {cls} (внутри Down-traffic Unconcern)")

    if missing or wrong or limit_bad:
        print(f"          ИТОГ по голове {dev}: расхождения (выше)")
        return 1
    # Голова совпала с планом — лечим состояние. Магистрали и профиль 1 не пишем:
    # пятиминутка сочла бы их лишними.
    by_place = {pl: idx for idx, pl in places.items()}
    S.state_save(dev, {by_place[(port, onu)]: pid for (port, onu), pid in in_config.items()
                       if (port, onu) in by_place and (port, onu) not in up_places
                       and not (head.epon and pid == S.NO_LIMIT_EPON)})
    print(f"          ИТОГ по голове {dev}: совпало с планом ✔ (состояние обновлено)")
    return 0


def main() -> int:
    if S.setting("shaper.enabled", "1") != "1":
        print("шейпер выключен в настройках (shaper.enabled=0)")
        return 0
    if S.setting("billing.enabled", "1") != "1":
        print("сбор из биллинга выключен в настройках (billing.enabled=0)")
        return 0
    keep = None
    if "--keep" in sys.argv:
        try:
            keep = sys.argv[sys.argv.index("--keep") + 1]
        except IndexError:
            print("нужен путь: --keep /tmp/файл")
            return 2
    if "--olt" in sys.argv:
        try:
            heads = [int(sys.argv[sys.argv.index("--olt") + 1])]
        except (IndexError, ValueError):
            print("нужен номер устройства: --olt 132")
            return 2
    else:
        heads = enabled_heads()
    if not heads:
        print("голов с включённым шейпером нет")
        return 0

    codes = [check_head(dev, keep) for dev in heads]
    print()
    worst = 2 if 2 in codes else (1 if 1 in codes else 0)
    # --fix: голова разошлась с планом (и уверенно прочиталась) — дописываем ТОЛЬКО расхождения.
    # Голова не прочиталась (2) — ничего не делаем: применять вслепую нельзя.
    if "--fix" in sys.argv and worst == 1:
        print("есть расхождения — дописываю только их…")
        for dev, code in zip(heads, codes):
            if code != 1:
                continue
            S.OLT_ID = dev
            if not S.shaper_enabled(dev):
                print(f"голова {dev}: шейпер выключен галочкой — не трогаю")
                continue
            if S.is_epon11(dev):               # 11-я серия дописывается своим движком
                import cdata_epon11
                cdata_epon11.fix(dev)
                continue
            if S.is_bdcom(dev):                # BDCOM P3310
                import bdcom_epon
                bdcom_epon.fix(dev)
                continue
            if S.is_zte(dev):                  # ZTE C320
                import zte_c320
                zte_c320.fix(dev)
                continue
            todo = TODO.get(dev) or {}
            bad_profiles = LIMITS.get(dev) or []
            if not todo and not bad_profiles:
                print(f"голова {dev}: расхождения не в привязках — не трогаю")
                continue
            if todo:
                applied = S.apply_plan(todo)
                print(f"голова {dev}: дописано {len(applied)} ONU из {len(todo)} разошедшихся")
            if bad_profiles:                   # привязка есть, а внутри профиля нет ограничения
                print(f"голова {dev}: в профилях {bad_profiles} нет ограничения — настраиваю")
                head = S.Head(dev)
                try:
                    head.login()
                    S.epon_ensure_profiles(head, bad_profiles)
                    head.save()
                finally:
                    head.close()
        # После дожима перечитываем головы и говорим по факту, а не по своим словам.
        print()
        codes = [check_head(dev, keep) for dev in heads]
        worst = 2 if 2 in codes else (1 if 1 in codes else 0)
    print("ИТОГ:", {0: "всё совпало ✔", 1: "есть расхождения", 2: "голову не прочитать"}[worst],
          f"(голов проверено: {len(heads)})")
    return worst


if __name__ == "__main__":
    raise SystemExit(main())
