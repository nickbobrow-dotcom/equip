#!/usr/bin/env python3
"""Движок 11-й серии C-Data (FD1108S) для общего шейпера.

Серия отличается всем: свой шелл `epon#`, вход пароль → Ctrl-C, лимит ставится не в профиле,
а командой на каждой ONU (`olt N → onu M → uni 1 → ctc egress-policing <кбит/с>`),
сохранение — `system save all`. Конфиг читается по TFTP: голова присылает ДВА архива
(плату и ONU), нужен второй — он определяется по наличию `link-*.cfg`.

Модуль не самодостаточен: план, места ONU, журнал и состояние берутся из `olt_shaper`.
Подключается из общего инструмента по `pon_profile == cdata_fd1108s`.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import tarfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import config  # noqa: E402
config.load_env()
sys.path.insert(0, os.path.join(config.data_dir(), "scripts"))
import olt_shaper as S  # noqa: E402

PROFILE = "cdata_fd1108s"
TFTP_IP = S.TFTP_IP
ARCH = config.data_file("configs_backup")      # лоток приёмника
SNAP = config.data_file("snapshots")           # снимки для ЧТЕНИЯ (не резервные копии)
TFTP_LOG = config.data_file("tftp.log")
PAGE = re.compile(r"Press any key|--More--|More:", re.I)
BAD = re.compile(r"Error|Bad command|Invalid parameter|Too many parameters|does not exist", re.I)
CLASS = {251: 300, 252: 400, 253: 500, 254: 800, 255: 1000}

TODO: dict[int, dict[int, int]] = {}        # голова -> {индекс ONU: кбит/с}, что разошлось
FAILS = config.data_file("epon11_fails.json")  # отсечка повторов: {индекс ONU: [время, счётчик]}
BACKOFF = 1800                              # не дёргать ONU чаще, чем раз в полчаса

# ONU, которые не принимают тарифное значение целиком («Bad value» на 102400):
# на голове стоит их максимум, сверка должна ждать то же самое.
CEILING = {(215, 6002): 100000}


def kbps_of(pid: int) -> int:
    """Класс (id профиля) -> кбит/с. В мануале FD1108S: <max-rate> 0-1000000(kbps)."""
    mbit = pid if pid <= 200 else CLASS.get(pid, 0)
    return min(1000000, mbit * 1024)


def pid_of(kbps: int) -> int | None:
    """Обратный перевод: значение с головы -> класс. Нужен, чтобы состояние жило в тех же
    единицах, что и у 12/16-й серии (класс профиля), иначе сверка плана со состоянием врёт."""
    for pid in list(range(1, 201)) + list(CLASS):
        if kbps_of(pid) == kbps:
            return pid
    return None


def _fails() -> dict[str, list]:
    """Отсечка повторов: какие ONU недавно не открывались."""
    try:
        with open(FAILS) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _fails_save(data: dict[str, list]) -> None:
    # старые записи не копим: сутки — и хватит
    cutoff = time.time() - 86400
    data = {k: v for k, v in data.items() if v and int(v[0]) > cutoff}
    try:
        with open(FAILS, "w") as fh:
            json.dump(data, fh)
    except OSError:
        pass


def live(device_id: int) -> set[int]:
    """Индексы ONU, которые SNMP видит в сервисе (status=3).

    Проверено на всех четырёх головах 11-й серии: у всех ONU, куда лимит реально записался,
    status=3, а те, в контекст которых голова не пускает, — status=2. Данные и так собираются
    раз в 15 минут (`olt.py --all`), поэтому нет причин дёргать голову вслепую.
    Пустой ответ — данных нет или признак другой: тогда фильтровать нельзя, пробуем как раньше.
    """
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select onu_index from onus where device_id=? and status=3 "
            "and last_seen > datetime('now', '-45 minutes')", (device_id,)).fetchall()
    finally:
        conn.close()
    return {r[0] for r in rows}


def is_head(device_id: int) -> bool:
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        row = conn.execute("select pon_profile from devices where id=?", (device_id,)).fetchone()
    finally:
        conn.close()
    return bool(row and row[0] == PROFILE)


def head_ip(device_id: int) -> str:
    conn = sqlite3.connect(f"file:{S.DB}?mode=ro", uri=True)
    try:
        row = conn.execute("select ip from devices where id=?", (device_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise SystemExit(f"нет устройства {device_id}")
    return row[0]


class Session:
    """telnet-сессия 11-й серии. Вход как в рабочем скрипте выгрузки: пароль, затем Ctrl-C.

    Ждём не «тишину», а возврат приглашения: голова отвечает за доли секунды, поэтому
    фиксированные паузы здесь не нужны и только растягивают прогон.
    """

    PROMPT = re.compile(r"epon(\([^)]*\))?#\s*$", re.M)

    def __init__(self, ip: str):
        from hpe1910_recon import clean, device_creds, strip_iac  # noqa: PLC0415
        self.clean, self.strip_iac = clean, strip_iac
        self.user, self.pw = device_creds(ip)
        self.s = socket.create_connection((ip, 23), timeout=10.0)
        self.s.settimeout(0.3)

    def login(self) -> None:
        self.read(1.5, 10)
        self.s.sendall(self.user.encode() + b"\r\n")
        time.sleep(2.0)
        self.read(1.0, 10)
        self.s.sendall(self.pw.encode() + b"\r\n")
        time.sleep(3.0)
        self.read(2.0, 15)
        self.s.sendall(b"\x03")
        time.sleep(0.8)
        self.s.sendall(b"\r\n")
        time.sleep(0.8)
        self.read(1.0, 8)

    def read(self, quiet: float = 0.6, cap: float = 30.0) -> str:
        out, last, start = b"", time.time(), time.time()
        while time.time() - start < cap:
            try:
                d = self.s.recv(65536)
                if not d:
                    break
                t, r = self.strip_iac(d)
                if r:
                    self.s.sendall(r)
                out += t
                last = time.time()
                if PAGE.search(t.decode("utf-8", "replace")[-120:]):
                    self.s.sendall(b" ")
            except socket.timeout:
                pass                      # данных пока нет — просто идём по кругу
            except OSError:
                break
            txt = out.decode("utf-8", "replace")
            if self.PROMPT.search(txt) and time.time() - last > 0.15:
                break                     # приглашение вернулось — команда обработана
            if time.time() - last > quiet:
                break
        return self.clean(out.decode("utf-8", "replace"))

    def cmd(self, line: str, wait: float = 0.35, quiet: float = 0.8, cap: float = 30.0) -> str:
        self.s.sendall(line.encode() + b"\r\n")
        time.sleep(wait)
        return self.read(quiet, cap)

    def sync(self) -> str:
        """Возврат на верхний уровень: Ctrl-C + Enter (так делает рабочий скрипт выгрузки)."""
        self.s.sendall(b"\x03")
        time.sleep(0.5)
        self.s.sendall(b"\r\n")
        time.sleep(0.5)
        return self.read(1.0, 12.0)

    def checked(self, line: str, expect: str, tries: int = 3, quiet: float = 2.5) -> str:
        """Подать команду и убедиться, что голова вошла именно в нужный контекст.

        Голова медленно отвечает на вход в контекст ONU (читает её состояние), поэтому
        сначала ждём ответ подольше и только потом трогаем сессию: Ctrl-C на живом
        контексте выбивает себя же.
        """
        out = ""
        for _ in range(tries):
            out = self.cmd(line, wait=0.4, quiet=quiet)
            if re.search(expect, out):
                return out
            out += self.read(2.0, 6.0)                # ответ может прийти позже
            if re.search(expect, out):
                return out
            S.log(f"   контекст не тот после «{line}», привожу сессию в порядок")
            time.sleep(0.5)
            self.sync()
        return out

    def close(self) -> None:
        try:
            self.s.close()
        except OSError:
            pass


# ----------------------------------------------------------------- план и состояние

def plan_for(device_id: int) -> dict[int, tuple[int, int, int]]:
    """{индекс ONU: (пон, номер ONU, кбит/с)} — только ONU этой головы."""
    S.OLT_ID = device_id          # build_plan/onu_by_mac/services фильтруют голову по этому global
    plan = S.build_plan(quiet=True)
    places = S.onu_places(device_id)
    out: dict[int, tuple[int, int, int]] = {}
    for onu, pid in plan.items():
        spot = places.get(onu)
        if spot:
            kbps = kbps_of(pid)
            cap = CEILING.get((device_id, onu))
            if cap and kbps > cap:
                kbps = cap
            out[onu] = (spot[0], spot[1], kbps)
    return out


def plan_pids(device_id: int) -> dict[int, int]:
    """{индекс ONU: класс} — план головы в тех же единицах, что и состояние 12/16-й серии."""
    S.OLT_ID = device_id
    return S.build_plan(quiet=True)


def pull_onu_config(ip: str, sess: Session) -> str | None:
    """Выгружает onu-конфигурации и возвращает путь к свежему архиву (или None).

    Голова посылает ДВА архива — плату (`olt_cfg_bak_*`) и ONU (`onu_cfg_bak_*`),
    оба называются .tar.gz, поэтому выбираем по содержимому: где есть link-*.cfg.
    Файл берём ИМЕННО тот, который назвал приёмник: у всех голов 11-й серии имя архива
    одинаковое, и «самый свежий по mtime» может оказаться снимком другой головы.
    """
    log_before = os.path.getsize(TFTP_LOG) if os.path.exists(TFTP_LOG) else 0
    for attempt in range(3):
        out = sess.cmd(f"system configurations backup onu {TFTP_IP}", wait=3.0, quiet=6.0, cap=240.0)
        if "Remote filename" in out:
            break
        S.log(f"   {ip}: выгрузка не принялась (попытка {attempt + 1}), привожу сессию в порядок")
        sess.sync()
    text = ""
    deadline = time.time() + 90
    while time.time() < deadline:
        if os.path.exists(TFTP_LOG) and os.path.getsize(TFTP_LOG) > log_before:
            with open(TFTP_LOG, "r", errors="replace") as fh:
                fh.seek(log_before)
                text = fh.read()
            if "убран в архив" in text:
                break
        time.sleep(3)
    for p in reversed(re.findall(r"убран в архив:\s*(\S+)", text)):
        try:
            with tarfile.open(p) as t:
                if not any(re.match(r"\./?link-", n) for n in t.getnames()):
                    continue
        except (tarfile.TarError, OSError, EOFError):   # недокачанный архив бывает после обрыва TFTP
            continue
        os.makedirs(SNAP, exist_ok=True)
        dst = os.path.join(SNAP, f"{ip.replace('.', '_')}_onu_config.tar.gz")
        shutil.copy2(p, dst)
        # и в архив, под своим именем: приведение к одному виду с 12/16-й серией
        day = os.path.basename(os.path.dirname(p)) or time.strftime("%Y%m%d")
        arch = os.path.join(ARCH, day)
        if os.path.isdir(arch):
            shutil.copy2(p, os.path.join(arch, f"cdata_11xx_{ip.replace('.', '_')}_onu_{day}.tar.gz"))
        S.log(f"   {ip}: сняли {p} -> {dst}")
        return dst
    S.log(f"   {ip}: приёмник не сообщил о новом архиве ONU — сверять не с чем")
    return None


def _parse_archive(path: str, ip: str) -> dict[tuple[int, int], int]:
    """{(пон, ONU): кбит/с} из архива выгрузки (только uni 1 — там и стоит лимит)."""
    found: dict[tuple[int, int], int] = {}
    try:
        with tarfile.open(path) as t:
            for name in t.getnames():
                m = re.match(r"\./?link-(\d+)-(\d+)-(\d+)-(\d+)\.cfg$", name)
                if not m:
                    continue
                pon, onu_no = int(m.group(2)), int(m.group(3))
                body = t.extractfile(name)
                text = body.read().decode("utf-8", "replace") if body else ""
                # внутри файла может быть несколько портов (uni 1, uni 2 …) — ставим и
                # сверяем только uni 1, поэтому и читаем только его
                cur_uni, lim = int(m.group(4)), None
                for line in text.split("\n"):
                    mu = re.match(r"\s*uni\s+(\d+)\s*$", line)
                    if mu:
                        cur_uni = int(mu.group(1))
                        continue
                    mm = re.search(r"ctc egress-policing\s+(\d+)", line)
                    if mm and cur_uni == 1:
                        lim = int(mm.group(1))
                if lim is not None:
                    found[(pon, onu_no)] = lim
    except (tarfile.TarError, OSError) as exc:
        S.log(f"11-я серия: {ip} — архив не разобрался: {exc}")
    return found


def _parse_running(text: str) -> dict[tuple[int, int], int]:
    """{(пон, ONU): кбит/с} из ТЕКУЩЕГО конфига головы (`show running-config all`).

    Раздел выглядит так:
        slot-1 olt-1 onu-4 configuration:
        olt 1
        onu 4
        uni 1
        ctc egress-policing 102400
    Берём только uni 1 — лимит стоит там. Постраничный маркер вырезаем: голова вставляет
    его прямо в поток вывода.
    """
    clean = re.sub(r"Press any key to continue \(Q to quit\)\s*", "", text.replace("\r", ""))
    found: dict[tuple[int, int], int] = {}
    pon = onu_no = None
    uni = None
    for line in clean.split("\n"):
        m = re.match(r"\s*slot-\d+ olt-(\d+) onu-(\d+) configuration:", line)
        if m:
            pon, onu_no, uni = int(m.group(1)), int(m.group(2)), None
            continue
        if pon is None:
            continue
        mu = re.match(r"\s*uni\s+(\d+)\s*$", line)
        if mu:
            uni = int(mu.group(1))
            continue
        mm = re.search(r"ctc egress-policing\s+(\d+)", line)
        if mm and uni == 1:
            found[(pon, onu_no)] = int(mm.group(1))
    return found


def state_from_head(device_id: int) -> dict[int, int]:
    """{индекс ONU: класс} — как у 12/16-й серии, чтобы общее состояние и сверка работали."""
    ip = head_ip(device_id)
    sess = Session(ip)
    try:
        sess.login()
        path = pull_onu_config(ip, sess)
    finally:
        sess.close()
    if not path:
        return {}
    found = _parse_archive(path, ip)
    by_place = {pl: idx for idx, pl in S.onu_places(device_id).items()}
    out: dict[int, int] = {}
    for spot, kbps in found.items():
        idx = by_place.get(spot)
        pid = pid_of(kbps)
        if idx is not None and pid is not None:
            out[idx] = pid
    return out


# ----------------------------------------------------------------- применение

def apply(device_id: int, todo: dict[int, int] | None = None) -> dict[int, int]:
    """Поставить лимиты. `todo` — {индекс ONU: класс}, по умолчанию весь план головы.

    Возвращает подтверждённое чтением с головы (это и есть новое состояние).
    """
    full = plan_for(device_id)
    targets = dict(full) if todo is None else {onu: full[onu] for onu in todo if onu in full}
    # Кого SNMP не видит в сервисе — не трогаем: голова такую ONU в контекст не пустит,
    # а попытка стоит ~20 секунд. Фильтр включаем, только если признак явно рабочий
    # (иначе — семантика status другая — пробуем вслепую, как раньше).
    seen = live(device_id)
    if seen and 2 * len(seen) >= len(targets):
        off = [onu for onu in targets if onu not in seen]
        for onu in off:
            targets.pop(onu, None)
        if off:
            S.log_repeat(f"11:{device_id}:snmp:{len(off)}",
                         f"11-я серия: голова {device_id} ({head_ip(device_id)}) — {len(off)} ONU не в сети, пропускаю")
    # Не дёргать ONU, которые только что не открывались: они офлайн, повтор — позже.
    now = time.time()
    fails = _fails()
    key = lambda o: f"{device_id}:{o}"            # noqa: E731 — индекс ONU уникален только внутри головы
    quiet = [onu for onu in targets
             if key(onu) in fails and now - int(fails[key(onu)][0]) < BACKOFF]
    for onu in quiet:
        targets.pop(onu, None)
    if quiet:
        S.log_repeat(f"11:{device_id}:backoff:{len(quiet)}",
                     f"11-я серия: голова {device_id} ({head_ip(device_id)}) — {len(quiet)} ONU недавно не открывались, повтор позже")
    if not targets:
        return {}

    ip = head_ip(device_id)
    wanted = todo if todo is not None else plan_pids(device_id)
    confirmed: dict[int, int] = {}
    by_port: dict[int, list[tuple[int, int, int]]] = {}
    for onu, (pon, onu_no, kbps) in targets.items():
        by_port.setdefault(pon, []).append((onu_no, kbps, onu))

    S.log(f"11-я серия: голова {device_id} ({ip}), портов {len(by_port)}, ONU {len(targets)}")
    sess = Session(ip)
    done = failed = 0
    try:
        sess.login()
        for pon in sorted(by_port):
            sess.checked(f"olt {pon}", rf"\(olt-{pon}\)#", quiet=1.5)
            done_port = failed_port = 0
            for onu_no, kbps, onu in sorted(by_port[pon]):
                out = sess.checked(f"onu {onu_no}", rf"onu-{onu_no}\)#", quiet=1.5)
                if not re.search(rf"onu-{onu_no}\)#", out):
                    S.log(f"   {ip}: olt {pon}/ONU {onu_no} — контекст не открылся (ONU не на связи?), пропуск")
                    fails[key(onu)] = [now, int((fails.get(key(onu)) or [0, 0])[1]) + 1]
                    failed_port += 1
                    continue
                fails.pop(key(onu), None)                  # открылась — отсечку снимаем
                sess.cmd("uni 1", quiet=1.5)
                out = sess.cmd(f"ctc egress-policing {kbps}", quiet=1.5)
                if BAD.search(out):                       # редкая путаница эха — один повтор
                    time.sleep(0.4)
                    out = sess.cmd(f"ctc egress-policing {kbps}", quiet=1.5)
                if BAD.search(out):
                    S.log(f"   {ip}: olt {pon}/ONU {onu_no} — ошибка на команде")
                    failed_port += 1
                else:
                    done_port += 1
                sess.cmd("exit")                          # из uni
                sess.cmd("exit")                          # из onu, назад в (olt-N)#
            sess.cmd("exit")                              # из olt, на верхний уровень
            done += done_port
            failed += failed_port
            S.log(f"   {ip}: порт {pon} пройден (поставлено {done_port}, сбоев {failed_port})")

        # Подтверждение — по ТЕКУЩЕМУ конфигу головы: `show running-config all` отдаётся за ~3 с,
        # а сохранённый конфиг тянется по TFTP минутами (он нужен только сверке). Сохраняем
        # в флеш лишь то, что реально появилось в конфиге: иначе на «принятых, но не вставших»
        # ONU каждая попытка заканчивалась записью впустую.
        running = _parse_running(sess.cmd("show running-config all", quiet=1.5, cap=120.0))
        confirmed = {onu: pid for onu, pid in wanted.items()
                     if onu in targets and full.get(onu)
                     and running.get(full[onu][:2]) == full[onu][2]}
        if confirmed:
            out = sess.cmd("system save all", wait=1.0, quiet=6.0, cap=420.0)
            saved = "Done" in out or "100%" in out
            S.log(f"11-я серия: {ip} — system save all: {'сохранено' if saved else 'НЕ ПОДТВЕРДИЛОСЬ'}")
            if not saved:
                S.log(f"   ответ головы: {' | '.join(x.strip() for x in out.splitlines() if x.strip())[-200:]}")
    finally:
        sess.close()
    # не подтвердилось с головы — тоже не дёргать полчаса (иначе пятиминутка ходит по кругу)
    fails = _fails()
    stamp = time.time()
    for onu in wanted:
        if onu in confirmed:
            fails.pop(key(onu), None)
        else:
            fails[key(onu)] = [stamp, int((fails.get(key(onu)) or [0, 0])[1]) + 1]
    _fails_save(fails)
    S.log(f"11-я серия: голова {device_id} — поставлено {done}, сбоев {failed}, "
          f"подтверждено чтением {len(confirmed)}")
    return confirmed


# ----------------------------------------------------------------- проверка

def check(device_id: int, keep: str | None = None) -> int:
    """0 — совпало (состояние вылечено), 1 — расхождения, 2 — голову не прочитать."""
    S.OLT_ID = device_id
    plan = plan_for(device_id)
    if not plan:
        print(f"голова {device_id}: план пуст — нечего сверять")
        return 0
    try:
        ip = head_ip(device_id)
        sess = Session(ip)
        try:
            sess.login()
            path = pull_onu_config(ip, sess)
        finally:
            sess.close()
        if not path:
            print(f"голова {device_id}: конфиг не пришёл по TFTP")
            return 2
        got = _parse_archive(path, ip)
    except Exception as exc:                     # noqa: BLE001 — головы может не быть на связи
        print(f"голова {device_id}: не удалось прочитать конфиг — {exc}")
        return 2

    if keep:
        with open(keep, "w") as f:
            for (pon, onu_no), kbps in sorted(got.items()):
                f.write(f"olt {pon} onu {onu_no} ctc egress-policing {kbps}\n")
        print(f"голова {device_id}: срез сохранён в {keep} ({len(got)} ONU)")

    seen = live(device_id)                       # кто вообще в сервисе по SNMP
    ok = wrong = missing = offline = 0
    diffs: dict[int, int] = {}
    for onu, (pon, onu_no, kbps) in plan.items():
        have = got.get((pon, onu_no))
        if have == kbps:
            ok += 1
            continue
        # ONU не в сервисе: голова в её контекст не пускает («Current ONU is not online»),
        # лимит поставить некуда. Это не расхождение и не повод для --fix: ждём, пока выйдет.
        if seen and onu not in seen:
            offline += 1
            print(f"            ОФЛАЙН: олт {pon}/ONU {onu_no} — не в сервисе, лимит встанет сам")
            continue
        diffs[onu] = kbps
        if have is None:
            missing += 1
            print(f"            НЕТ ЛИМИТА: олт {pon}/ONU {onu_no} (ждали {kbps})")
        else:
            wrong += 1
            print(f"            РАСХОЖДЕНИЕ: олт {pon}/ONU {onu_no} — на голове {have}, ждали {kbps}")
    TODO[device_id] = diffs

    print(f"голова {device_id}: в конфиге с лимитом {len(got)} ONU, в плане {len(plan)}")
    print(f"          совпало {ok} | нет лимита {missing} | не то значение {wrong} | офлайн {offline}")
    if diffs:
        print(f"          ИТОГ по голове {device_id}: расхождения (выше)")
        return 1
    # Голова совпала — значит ровно это на ней и стоит: лечим состояние.
    S.state_save(device_id, {onu: pid for onu, pid in plan_pids(device_id).items()
                             if onu in plan and got.get((plan[onu][0], plan[onu][1])) == plan[onu][2]})
    print(f"          ИТОГ по голове {device_id}: совпало с планом ✔ (состояние обновлено)")
    return 0


def fix(device_id: int) -> int:
    """Дописать только расхождения (для крона)."""
    todo = TODO.get(device_id) or {}
    if not todo:
        return 0
    applied = apply(device_id, todo)
    print(f"голова {device_id}: дописано {len(applied)} ONU из {len(todo)} разошедшихся")
    if applied:
        S.state_save(device_id, applied)
    return len(applied)
