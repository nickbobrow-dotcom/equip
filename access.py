#!/usr/bin/env python3
"""Доступ к оборудованию: логин/пароль/протокол и проверка входа.

Устройства — чужого железа нет: это парк ВН-Телеком, пары владелец задал сам.
Логика:
  * логин, протокол и пароль лежат в базе (`devices.access_login/access_proto/access_password`) —
    владелец решил хранить пароль прямо в базе, без отдельных файлов секретов;
  * `check()` пробует вход и возвращает понятный результат: ok / fail / blocked / noport / error.

Протоколы: telnet (по умолчанию), ssh (paramiko), web (Basic и типовые формы входа).
"""
from __future__ import annotations

import base64
import os
import re
import socket
import sqlite3
import ssl
import urllib.error
import urllib.parse
import urllib.request

PROTOS = [("telnet", "telnet — консоль, порт 23"),
          ("ssh", "ssh — консоль, порт 22"),
          ("web", "web — веб-интерфейс, порт 80/443/8080")]
PROTO_CODES = [p[0] for p in PROTOS]
DEFAULT_PROTO = "telnet"

# Порты, которые пробуем у протокола (первый открытый — рабочий)
PROTO_PORTS = {"telnet": [23], "ssh": [22], "web": [80, 443, 8080, 8000]}

# Пары, которые владелец попросил проверить по всему парку (порядок его).
# zte/zte владелец прислал отдельно 02.10.2026 — подходит на обеих ZTE C320 (192.168.88.150/151).
PAIRS = [("admin", ""), ("admin", "admin"), ("root", "admin"),
         ("admin", "140682"), ("admin", "140682aA"), ("zte", "zte")]


# ---------------------------------------------------------------- пароль устройства


def password_of(row) -> str:
    """Пароль доступа устройства из базы.

    Отдельных файлов секретов нет: владелец решил хранить пароль прямо в `devices.access_password`.
    Строка sqlite и словарь читаются одинаково, поэтому функция одна на весь сервис.
    """
    try:
        return row["access_password"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


# ---------------------------------------------------------------- проверка портов


def port_open(ip: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def open_ports(ip: str, ports: list[int], timeout: float = 2.0) -> list[int]:
    return [p for p in ports if port_open(ip, p, timeout)]


def served_ip(ip: str) -> bool:
    """Быстрая проверка «устройство вообще живо» — пином TCP по 23/22/80."""
    return bool(open_ports(ip, [23, 22, 80], timeout=1.5))


# ---------------------------------------------------------------- telnet


BLOCKED_RE = re.compile(r"blocked|locked|too many|denied for|заблокир|попробуйте позже", re.I)
FAIL_RE = re.compile(r"fail|incorrect|invalid|denied|wrong|access denied|not permitted|"
                     r"отказ|неверн", re.I)
PROMPT_RE = re.compile(r"[\r\n][^\r\n]{0,40}[>#$]\s*$|\(config[^)]*\)#\s*$")
ASK_USER_RE = re.compile(r"(user\s*name|username|login|пользовател)", re.I)
# Устройство ПРЯМО СЕЙЧАС ждёт логина: строка заканчивается приглашением «Username:»/«login:».
# По этому признаку решаем, будить сессию пустой строкой или нет: там, где вопрос уже висит,
# пустая строка уйдёт как пустой логин (HPE V1910, SNR-S29xx) и вход сломается.
ASK_USER_TAIL_RE = re.compile(r"(user\s*name|username|login|пользовател)\s*[:>]\s*$", re.I)
ASK_PASS_RE = re.compile(r"password|пароль", re.I)
ASK_PASS_TAIL_RE = re.compile(r"(password|пароль)\s*[:>]\s*$", re.I)
# «Устройство спрашивает заново»: строка заканчивается приглашением ввести логин или пароль.
# Проверять только по концу сессии: слово «login» встречается и в списке команд CLI
# («login logout ping show…»), и по всему тексту давало ложный «отказ входа».
REASK_RE = re.compile(r"(user\s*name|username|login|password|пароль)\s*[:>]\s*$", re.I)


class _Telnet:
    def __init__(self, ip: str, port: int = 23, timeout: float = 6.0):
        self.sock = socket.create_connection((ip, port), timeout=timeout)
        self.sock.settimeout(0.7)
        self.buf = ""

    def read(self, seconds: float = 1.6) -> str:
        import time
        end = time.time() + seconds
        out = []
        while time.time() < end:
            try:
                data = self.sock.recv(65536)
                if not data:
                    break
                out.append(data.decode("utf-8", "replace"))
                end = time.time() + 0.5
            except socket.timeout:
                continue
            except OSError:
                break
        text = "".join(out)
        self.buf += text
        return text

    def send(self, line: str) -> None:
        self.sock.sendall(line.encode() + b"\r\n")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def check_telnet(ip: str, user: str, password: str, port: int = 23) -> tuple[str, str]:
    cli = None
    try:
        cli = _Telnet(ip, port)
        text = cli.read(1.5)
        # «Побудка» пустой строкой нужна не всем. C-Data 16xx без неё съедает первую команду
        # баннером, поэтому ей она нужна. А HPE V1910 и SNR-S29xx в этот же момент уже стоят
        # на «Username:»/«login:» — пустая строка уходит туда как пустой логин, и дальше имя
        # пользователя попадает в поле пароля: верная пара получает вердикт «отказ».
        # Поэтому будим только устройство, которое логина ещё не спросило.
        if not (ASK_USER_TAIL_RE.search(text) and not ASK_PASS_RE.search(text)):
            cli.send("")
            text += cli.read(1.0)
        asked_user, asked_pass = False, False
        if ASK_USER_RE.search(text) and not ASK_PASS_RE.search(text.split(":")[-1]):
            asked_user = True
            cli.send(user)
            text += cli.read(1.2)
        after = ""                          # ответ ИМЕННО на учётные данные (не на «побудку»)
        if ASK_PASS_RE.search(text) and ASK_PASS_TAIL_RE.search(text):
            asked_pass = True
            cli.send(password)              # пустой пароль — просто Enter
            after = cli.read(1.8)
            text += after
        # Судить только по ответу на учётные данные. Раньше смотрели весь текст сессии, и
        # C-Data 16xx считался отказом: на пустую строку «побудки» он отвечает
        # «% Please entry username!», а эта фраза оставалась в тексте, хотя пароль уже принят
        # и устройство отдало приглашение «FD1608S-B1>».
        tail = after or text[-200:]
        again = bool(REASK_RE.search(re.sub(r"\s+", " ", tail)[-100:]))
        if BLOCKED_RE.search(tail):
            return "blocked", "устройство отвечает про блокировку: " + _tail(text, secrets=(password,))
        if FAIL_RE.search(tail) or again:
            return "fail", "отказ входа (спрашивает заново): " + _tail(text, secrets=(password,))
        if PROMPT_RE.search(tail) and (asked_user or asked_pass):
            return "ok", f"вошли ({'логин+пароль' if asked_user and asked_pass else 'без пароля'})"
        if PROMPT_RE.search(tail) and not (asked_user or asked_pass):
            return "ok", "приглашение без запроса пароля"
        return "fail", "не увидели приглашения: " + _tail(text, secrets=(password,))
    except OSError as exc:
        return "error", f"сессия telnet не поднялась: {exc}"
    finally:
        if cli is not None:
            cli.close()


def _tail(text: str, n: int = 90, secrets: tuple = ()) -> str:
    """Хвост вывода устройства для примечания.

    Часть железа печатает введённый пароль открытым текстом (видели на SNR/QSW: «login:» и
    дальше сам пароль) — такие значения вычищаем. Маску из звёздочек укорачиваем до «***»:
    число звёздочек выдаёт длину пароля, а в примечаниях это лишнее.
    """
    for secret in secrets:
        if secret and len(secret) >= 3:
            text = re.sub(re.escape(secret), "***", text, flags=re.I)
    text = re.sub(r"(\*\s*){2,}", "***", text)
    return re.sub(r"\s+", " ", text)[-n:]


# ---------------------------------------------------------------- ssh


def check_ssh(ip: str, user: str, password: str, port: int = 22) -> tuple[str, str]:
    """Вход по ssh: сначала paramiko (новое железо), иначе системный ssh с устаревшими алгоритмами.

    Старые OLT (например C-Data с dropbear 2016 года) предлагают только
    diffie-hellman-group1/14-sha1 и ssh-rsa — в paramiko 5 эти алгоритмы вырезаны,
    а в системном OpenSSH они ещё есть, поэтому для такого железа зовём ssh.
    """
    try:
        import paramiko
    except ImportError:
        return _ssh_cli(ip, user, password, port, "нет paramiko")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(ip, port=port, username=user, password=password, timeout=6.0,
                       allow_agent=False, look_for_keys=False, banner_timeout=6.0,
                       auth_timeout=6.0)
        return "ok", "вход по ssh прошёл"
    except paramiko.AuthenticationException:
        return "fail", "ssh: неверный логин или пароль"
    except paramiko.ssh_exception.IncompatiblePeer as exc:
        return _ssh_cli(ip, user, password, port, f"paramiko не договорился ({str(exc)[:40]})")
    except paramiko.ssh_exception.SSHException as exc:
        msg = str(exc)
        if BLOCKED_RE.search(msg):
            return "blocked", f"ssh: {msg[:80]}"
        return _ssh_cli(ip, user, password, port, f"paramiko: {msg[:40]}")
    except OSError as exc:
        return "error", f"ssh: {exc}"
    finally:
        client.close()


def _ssh_cli(ip: str, user: str, password: str, port: int = 22, reason: str = "") -> tuple[str, str]:
    """Вход по ssh системным клиентом — для железа с устаревшими алгоритмами.

    Пароль передаём отдельным файлом-askpass (600) и удаляем сразу: в argv и в вывод
    он не попадает. Успех — код 0 от ssh.
    """
    import os
    import shutil
    import subprocess
    import tempfile

    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        return "error", f"ssh не проверить: нет клиента ssh ({reason})"
    fd, askpass = tempfile.mkstemp(prefix="askpass-", suffix=".sh")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\ncat <<'PASS_EOF'\n" + (password or "") + "\nPASS_EOF\n")
        os.chmod(askpass, 0o700)
        env = {**os.environ, "SSH_ASKPASS": askpass, "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": ":0"}
        cmd = [ssh_bin, "-p", str(port),
               "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
               "-o", "PreferredAuthentications=password", "-o", "PubkeyAuthentication=no",
               "-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1", "-o", "ConnectTimeout=6",
               "-o", "KexAlgorithms=+diffie-hellman-group1-sha1,diffie-hellman-group14-sha1,"
                     "diffie-hellman-group-exchange-sha1",
               "-o", "HostKeyAlgorithms=+ssh-rsa,ssh-dss",
               "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa",
               f"{user}@{ip}", "echo SSH-PROBE-4477"]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=25,
                              stdin=subprocess.DEVNULL)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode == 0 and "SSH-PROBE-4477" in out:
            return "ok", "вход по ssh прошёл (старые алгоритмы)" + (f", {reason}" if reason else "")
        if proc.returncode == 0 and not out:
            # Так ведут себя старые dropbear на OLT: транспорт пускает сессию с любым
            # логином/паролем и тут же закрывает её. Пара здесь не проверяется — говорим прямо.
            return "unclear", ("ssh: сессия открылась и сразу закрылась, ответа нет — "
                               "вход по ssh на этом устройстве пару не подтверждает")
        low = err.lower()
        if "permission denied" in low or "authentication failed" in low:
            return "fail", "ssh: неверный логин или пароль"
        if BLOCKED_RE.search(err):
            return "blocked", f"ssh: {err[:80]}"
        if not err:
            return "unclear", f"ssh: пустой ответ устройства ({reason})" if reason else "ssh: пустой ответ"
        return "error", f"ssh: {re.sub(chr(10), ' ', err)[:110]}"
    except subprocess.TimeoutExpired:
        return "error", "ssh: устройство не ответило за 25 с"
    except Exception as exc:  # noqa: BLE001
        return "error", f"ssh: {exc}"
    finally:
        try:
            os.unlink(askpass)
        except OSError:
            pass


# ---------------------------------------------------------------- web


FORM_FIELDS = [("username", "password"), ("user", "pass"), ("login", "password"),
               ("username", "passwd"), ("UserName", "PassWord"), ("name", "pwd"),
               ("login", "pass")]

# Веб-морды новых OLT — это JS-приложение (Vue/React): страница отдаётся, а вход идёт
# отдельным XHR-запросом к API, часто с хешированием пароля в браузере. Такой вход
# подбором формы не проверить: честнее сказать «порт открыт, вход не проверялся», чем
# показывать ложное «не подошло».
SPA_RE = re.compile(r"<div id=\"app\"></div>|chunk-vendors|enable JavaScript|window\.__NUXT__|"
                    r"webpackJsonp|/js/app\.", re.I)


def _http(url: str, data: bytes | None = None, headers: dict | None = None,
          timeout: float = 6.0) -> tuple[int, dict, str, str]:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, data=data, headers=headers or {"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read(40000).decode("utf-8", "replace")
            return resp.status, dict(resp.headers), body, resp.geturl()
    except urllib.error.HTTPError as exc:
        body = exc.read(40000).decode("utf-8", "replace")
        return exc.code, dict(exc.headers or {}), body, url
    except Exception as exc:  # noqa: BLE001
        return 0, {}, "", str(exc)


def _looks_logged_in(headers: dict, body: str, status: int) -> tuple[bool, str]:
    cookies = [k for k in headers if k.lower() == "set-cookie"]
    body_low = body.lower()
    has_pass_field = "type=\"password\"" in body_low or "type=password" in body_low
    has_logout = any(w in body_low for w in ("logout", "logoff", "выход", "exit_login", "mainframe"))
    if status == 200 and cookies and not has_pass_field and has_logout:
        return True, f"сессия выдана (cookie {len(cookies)}), страница без формы входа"
    if status in (301, 302, 303) and cookies:
        return True, "переадресация с cookie — похоже на успешный вход"
    if status == 200 and has_logout and not has_pass_field:
        return True, "страница без формы входа (есть выход)"
    return False, "остались на странице входа"


def check_web(ip: str, user: str, password: str, ports: list[int] | None = None,
              timeout: float = 6.0) -> tuple[str, str]:
    ports = ports or PROTO_PORTS["web"]
    port = None
    for p in ports:
        if port_open(ip, p, 2.0):
            port = p
            break
    if port is None:
        return "noport", "нет открытого веб-порта (80/443/8080)"
    scheme = "https" if port in (443, 8443) else "http"
    base = f"{scheme}://{ip}:{port}/"
    status, headers, body, _ = _http(base, timeout=timeout)
    # JS-приложение: форму входа в HTML нет, вход идёт через API — автоматически не проверить
    if status == 200 and SPA_RE.search(body):
        return "manual", (f"веб: порт {port} открыт, страница отдаётся (JS-приложение) — "
                          "вход через API, автопроверка невозможна")
    # 1) Basic
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    status, headers, body, _ = _http(base, headers={"User-Agent": "Mozilla/5.0",
                                                    "Authorization": f"Basic {token}"}, timeout=timeout)
    if status == 200:
        body_low = body.lower()
        if "authorization required" not in body_low:
            ok, why = _looks_logged_in(headers, body, status)
            if ok:
                return "ok", f"Basic-вход принят: {why}"
    if status == 401:
        basic_note = "Basic: 401"
    else:
        basic_note = f"Basic: код {status}"
    # 2) форма входа: пробуем типовые пути и имена полей
    for path in ("", "login", "cgi-bin/login.cgi", "cgi/login", "login.html", "index.asp"):
        for uf, pf in FORM_FIELDS:
            data = urllib.parse.urlencode({uf: user, pf: password}).encode()
            st, hd, bd, _ = _http(base + path, data=data,
                                  headers={"User-Agent": "Mozilla/5.0",
                                           "Content-Type": "application/x-www-form-urlencoded"},
                                  timeout=timeout)
            ok, why = _looks_logged_in(hd, bd, st)
            if ok:
                return "ok", f"вход через форму {path or '/'} ({uf}/{pf}): {why}"
            if BLOCKED_RE.search(bd):
                return "blocked", "веб-интерфейс пишет про блокировку"
    return "fail", f"вход не подтвердился ({basic_note}, формы входа не приняли пару)"


# ---------------------------------------------------------------- общий вход


def check(ip: str, proto: str, user: str, password: str) -> tuple[str, str]:
    proto = (proto or DEFAULT_PROTO).lower()
    if proto == "telnet":
        return check_telnet(ip, user, password)
    if proto == "ssh":
        return check_ssh(ip, user, password)
    if proto == "web":
        return check_web(ip, user, password)
    return "error", f"неизвестный протокол: {proto}"


# ---------------------------------------------------------------- проверка устройства и парка


# Протоколы, по которым проверяем вход автоматически. Web владелец решил не трогать
# (морды новых OLT — JS-приложение, вход через API), но в списке он остаётся: пару туда
# можно завести руками.
CHECK_PROTOS = ["telnet", "ssh"]


def _proto_order(current: str) -> list[str]:
    """Порядок протоколов для проверки: сначала выбранный у устройства, потом telnet и ssh.

    Web из автопроверки исключён по решению владельца — поэтому в этом списке его нет.
    """
    current = (current or DEFAULT_PROTO).lower()
    if current not in CHECK_PROTOS:
        current = ""
    rest = [p for p in CHECK_PROTOS if p != current]
    return ([current] if current else []) + rest


def serial_port(ip: str, proto: str) -> int | None:
    """Открытый порт протокола (или None, если портов нет)."""
    for p in PROTO_PORTS.get(proto, []):
        if port_open(ip, p, 2.0):
            return p
    return None


def probe_open_access(ip: str, proto: str) -> str | None:
    """Пускает ли устройство мусорную пару — и даёт ли при этом настоящий доступ.

    Возвращает:
      None     — мусорная пара отклонена, значит пароль на устройстве проверяется;
      'open'   — пускает кого угодно И отвечает на команды (доступа как такового нет);
      'blind'  — пускает, но сессия молчит: пару этим протоколом не подтвердить.
    """
    if proto == "telnet":
        code, _note = check_telnet(ip, "zz-nosuch-user", "zz-nosuch-pass-4477")
        if code != "ok":
            return None
        # Пустило — смотрим, отвечает ли CLI на команду: если да, доступ открыт всем.
        cli = _Telnet(ip, 23)
        try:
            text = cli.read(1.5)
            if not (ASK_USER_TAIL_RE.search(text) and not ASK_PASS_RE.search(text)):
                cli.send("")               # та же оговорка, что и во входе: где логин уже спрошен,
                text += cli.read(1.0)      # пустая строка уйдёт как пустой логин
            if ASK_USER_RE.search(text) and not ASK_PASS_RE.search(text.split(":")[-1]):
                cli.send("zz-nosuch-user")
                text += cli.read(1.2)
            if ASK_PASS_RE.search(text) and ASK_PASS_TAIL_RE.search(text):
                cli.send("zz-nosuch-pass-4477")
                text += cli.read(1.8)
            cli.send("?")
            out = cli.read(2.5)
            return "open" if len(out.strip()) > 40 else "blind"
        except OSError:
            return "blind"
        finally:
            cli.close()
    if proto == "ssh":
        code, _note = check_ssh(ip, "zz-nosuch-user", "zz-nosuch-pass-4477")
        # ssh: даже если мусор прошёл, выполнить команду мы не можем —
        # поэтому честно «не подтвердить», а не «доступ открыт».
        return "blind" if code == "ok" else None
    return None


def verify_device(conn, device_id: int, pairs: list | None = None, protos: list | None = None,
                  save: bool = True, pause: float = 0.8, log=print) -> dict:
    """Проверяет вход на устройство и (если save) записывает итог в базу.

    Возвращает {'code', 'note', 'proto', 'login', 'ports', 'tried'}: code — итог
    (ok / fail / blocked / unclear / noport / error), tried — что именно пробовали.
    Первая подошедшая пара сохраняется в устройство (протокол, логин, файл секрета).
    """
    import time

    row = conn.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
    if row is None:
        return {"code": "error", "note": "устройство не найдено", "tried": []}
    if not isinstance(row, sqlite3.Row):
        # Соединение могло прийти без row_factory (например, из скрипта): приводим к словарю,
        # иначе обращение по имени колонки падает с TypeError.
        cols = [c[1] for c in conn.execute("PRAGMA table_info(devices)")]
        row = dict(zip(cols, row))
    ip = row["ip"]
    pairs = pairs or PAIRS
    order = protos or _proto_order(row["access_proto"] or DEFAULT_PROTO)
    tried: list[str] = []
    ports: dict[str, int | None] = {}
    matched: list[str] = []   # все подошедшие пары (первая — основная, остальные — в примечание)
    blind: list[str] = []     # протоколы, которые пускают кого угодно — пару не подтвердить
    verdict = None            # (code, note, proto, login, password)
    stop_device = False       # устройство заблокировало вход — дальше не мучаем
    for proto in order:
        port = serial_port(ip, proto)
        ports[proto] = port
        if port is None:
            tried.append(f"{proto}: порт закрыт")
            if verdict is None:
                verdict = ("noport", f"{proto}: нет открытого порта", proto, "", "")
            continue
        for user, password in pairs:
            code, note = check(ip, proto, user, password)
            shown = f"{user}/{'—' if not password else '***'}"
            tried.append(f"{proto} {shown}: {code} — {note}")
            log(f"    {proto:6} {shown:22} → {code}: {note[:90]}")
            if code == "ok":
                probe = probe_open_access(ip, proto)
                if probe:
                    # Пара «подошла» только потому, что устройство не проверяет вход.
                    tried.append(f"{proto}: контрольная проба мусорной парой тоже прошла → {probe}")
                    log(f"    {proto:6} контрольная проба → {probe}")
                    blind.append(f"{proto}:{probe}")
                    if probe == "open":
                        note_here = (f"{proto}: пускает без проверки пароля и отвечает на команды — "
                                     "доступ открыт всякому, кто до него дотянется")
                    else:
                        note_here = (f"{proto}: устройство принимает любой логин и пароль, но сессия "
                                     "молчит — вход этим протоколом не проверяется")
                    new_code = "open" if probe == "open" else "unclear"
                    if verdict is None or verdict[0] in ("noport", "fail"):
                        verdict = (new_code, note_here, proto, "", "")
                    time.sleep(pause)
                    break
                matched.append(f"{proto} {shown}")
                if verdict is None or verdict[0] != "ok":
                    verdict = (code, note, proto, user, password)
                # Пары продолжаем перебирать: владелец просил в примечание и остальные
                # подошедшие — иначе не узнать, что устройство пускает и по другой паре.
            elif code == "blocked":
                verdict = (code, note, proto, user, password)
                stop_device = True
                break
            elif verdict is None or verdict[0] == "noport":
                verdict = (code, note, proto, user, password)
            time.sleep(pause)
        if stop_device or (verdict and verdict[0] == "ok"):
            break
    if verdict is None:
        verdict = ("fail", "ни одна пара не подошла", order[0] if order else DEFAULT_PROTO, "", "")
    code, note, proto, user, password = verdict
    if code == "ok":
        detail = "подошла пара " + matched[0]
        if len(matched) > 1:
            detail += "; подошли также: " + ", ".join(matched[1:])
    else:
        detail = "; ".join(tried[-6:]) if tried else note
    if save:
        sets = {"access_ok": 1 if code == "ok" else 0,
                "access_checked_at": _stamp_now(), "access_note": f"[{code}] {detail[:500]}",
                "access_proto": proto or row["access_proto"] or DEFAULT_PROTO}
        if code == "ok":
            sets["access_login"] = user or None
            sets["access_password"] = password or None
        conn.execute(f"UPDATE devices SET {', '.join(f'{k}=:{k}' for k in sets)} WHERE id=:did",
                     {**sets, "did": device_id})
        conn.commit()
    return {"code": code, "note": note, "proto": proto, "login": user, "ports": ports,
            "tried": tried, "detail": detail}


def _stamp_now() -> str:
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
