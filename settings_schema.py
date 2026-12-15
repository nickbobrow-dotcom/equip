#!/usr/bin/env python3
"""Реестр настроек сервиса: типы, значения по умолчанию и хранение.

Один список описывает и страницу «Настройки», и `equipctl settings`, и чтение
значений задачами. Секреты в базе не хранятся: для них задан ключ .env.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

import config

CRON_RE = re.compile(r"^\S+\s+\S+\s+\S+\s+\S+\s+\S+$")


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    group: str
    kind: str = "text"          # text | int | bool | choice | path | cron
    default: str = ""
    help: str = ""
    choices: tuple[str, ...] = ()
    min: int | None = None
    max: int | None = None
    secret: bool = False
    env_key: str = ""
    readonly: bool = False


GROUPS: tuple[tuple[str, str, str], ...] = (
    ("general", "Сервис", "Название и общие параметры"),
    ("billing", "Биллинг", "Felix 3: адрес и таймаут мостика"),
    ("collect", "История MAC", "Коммутаторы и срок хранения адресов"),
    ("olt", "PON и шейпер", "Терминалы и ограничение скорости"),
)

SETTINGS: tuple[Setting, ...] = (
    Setting("site.name", "Название сервиса", "general", "text", "ВН-Телеком",
            "Показывается в шапке, заголовке страниц и на входе."),
    Setting("billing.enabled", "Биллинг включён", "billing", "bool", "1",
            "Выключить — сбор из биллинга не выполняется."),
    Setting("billing.bridge_url", "Адрес мостика", "billing", "text",
            "http://bill.vn-tel.ru:81/felix.php?funct=",
            "База адреса; метод добавляется к нему при запросе."),
    Setting("billing.timeout", "Таймаут запроса, секунд", "billing", "int", "180",
            "Сколько ждать ответ мостика.", min=5, max=600),
    Setting("billing.felix_url", "Адрес Felix", "billing", "text", "https://bill.vn-tel.ru",
            "Вход в биллинг для справочника адресов."),
    Setting("billing.login", "Логин Felix", "billing", "text", "",
            "Учётная запись для API справочника адресов."),
    Setting("billing.password", "Пароль Felix", "billing", "text", "",
            "Хранится только в .env; пустое поле — не менять.", secret=True, env_key="FELIX_PASSWORD"),
    Setting("billing.insecure_tls", "Не проверять TLS Felix", "billing", "bool", "0",
            "Включать только если у биллинга самоподписанный сертификат."),

    Setting("mac_keep_days", "Хранить историю MAC, дней", "collect", "int", "90",
            "Срок хранения изученных адресов.", min=1, max=3650),

    Setting("shaper.enabled", "Шейпер включён", "olt", "bool", "1",
            "Общий выключатель; головы с галочкой «ограничивать скорость»."),
    Setting("shaper.tftp_host", "Приёмник конфигов TFTP", "olt", "text", "91.233.47.133",
            "Куда голова выгружает saved-config."),
    Setting("shaper.ftp_host", "Приёмник конфигов FTP", "olt", "text", "",
            "Куда голова ZTE выгружает конфиг; пусто — как TFTP."),
    Setting("shaper.ftp_creds", "Файл доступа FTP", "olt", "text", "",
            "Путь к файлу с логином и паролем приёмника."),
    Setting("shaper.log_path", "Журнал шейпера", "olt", "text", "",
            "Файл журнала; пусто — в каталоге данных."),
)

BY_KEY = {s.key: s for s in SETTINGS}


def module_settings() -> list[tuple[object, Setting]]:
    """Настройки зарегистрированных модулей: [(модуль, Setting)]."""
    try:
        import modules.registry as modreg  # noqa: PLC0415 — реестр может быть ещё не импортирован
    except ImportError:
        return []
    out: list[tuple[object, Setting]] = []
    for module in modreg.all_modules():
        for spec in module.settings:
            if isinstance(spec, Setting):
                out.append((module, spec))
    return out


def all_settings() -> list[Setting]:
    return list(SETTINGS) + [spec for _module, spec in module_settings()]


def spec_for(key: str) -> Setting | None:
    spec = BY_KEY.get(key)
    if spec is not None:
        return spec
    for _module, candidate in module_settings():
        if candidate.key == key:
            return candidate
    return None


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")


def db_value(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return None if row is None or row[0] is None else str(row[0])


def effective(conn: sqlite3.Connection, key: str) -> str:
    """Действующее значение: для секрета — .env/окружение, иначе база или default."""
    spec = spec_for(key)
    if spec is None:
        return ""
    if spec.secret:
        return config.env_value(spec.env_key, spec.default)[0]
    value = db_value(conn, key)
    return spec.default if value in (None, "") else value


def source(conn: sqlite3.Connection, key: str) -> str:
    """Откуда взято значение — для подписи в интерфейсе."""
    spec = spec_for(key)
    if spec is None:
        return "default"
    if spec.secret:
        return config.env_value(spec.env_key, spec.default)[1]
    return "db" if db_value(conn, key) not in (None, "") else "default"


def secret_present(key: str) -> bool:
    spec = spec_for(key)
    return bool(spec and spec.secret and config.env_value(spec.env_key)[0])


def validate(spec: Setting, raw: str) -> tuple[bool, str, str]:
    """(ok, нормализованное, ошибка). Пустое значение допустимо только для text."""
    text = str(raw or "").strip()
    if spec.readonly:
        return False, text, "поле только для чтения"
    if spec.kind == "bool":
        if text in ("1", "on", "true", "да"):
            return True, "1", ""
        if text in ("", "0", "off", "false", "нет"):
            return True, "0", ""
        return False, text, "нужно да или нет"
    if spec.kind == "int":
        if not text:
            return False, text, "нужно число"
        try:
            num = int(text)
        except ValueError:
            return False, text, "нужно целое число"
        if spec.min is not None and num < spec.min:
            return False, text, f"минимум {spec.min}"
        if spec.max is not None and num > spec.max:
            return False, text, f"максимум {spec.max}"
        return True, str(num), ""
    if spec.kind == "cron":
        if not CRON_RE.match(text):
            return False, text, "нужно пять полей cron"
    if spec.kind == "choice" and text not in spec.choices:
        return False, text, "значение не из списка"
    if spec.kind == "path" and not text:
        return False, text, "путь не указан"
    if spec.key == "billing.bridge_url" and text and not re.match(r"^https?://", text):
        return False, text, "нужен адрес http:// или https://"
    if not text and not spec.secret:
        return True, "", ""
    return True, text, ""


def save_many(conn: sqlite3.Connection, values: dict[str, str]) -> tuple[bool, list[str], list[str]]:
    """Проверяет все поля и пишет одной транзакцией; при ошибке не меняет ничего."""
    prepared: list[tuple[Setting, str]] = []
    errors: list[str] = []
    for key, raw in values.items():
        spec = spec_for(key)
        if spec is None:
            errors.append(f"{key}: неизвестная настройка")
            continue
        ok, value, err = validate(spec, raw)
        if not ok:
            errors.append(f"{spec.label}: {err}")
            continue
        prepared.append((spec, value))
    if errors:
        return False, errors, []
    ensure_table(conn)
    try:
        for spec, value in prepared:
            if spec.secret:
                if value == "":
                    continue
                config.update_env({spec.env_key: value})
            else:
                conn.execute("INSERT INTO settings(key, value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (spec.key, value))
        conn.commit()
    except (OSError, sqlite3.Error) as exc:
        conn.rollback()
        return False, [f"не удалось сохранить: {exc}"], []
    return True, [], [spec.key for spec, _value in prepared]


def save(conn: sqlite3.Connection, key: str, raw: str) -> tuple[bool, str]:
    """Сохраняет одну настройку; общий путь — save_many."""
    ok, errors, _keys = save_many(conn, {key: raw})
    return ok, ("; ".join(errors) if errors else "")


def masked(conn: sqlite3.Connection, key: str) -> str:
    spec = spec_for(key)
    if spec and spec.secret:
        return "***" if secret_present(key) else ""
    return effective(conn, key)


def grouped() -> list[tuple[str, str, str, list[Setting]]]:
    """[(код, название, пояснение, настройки)] в порядке GROUPS и модулей."""
    groups = list(GROUPS)
    known = {code for code, _label, _note in groups}
    for module, spec in module_settings():
        code = spec.group or getattr(module, "code", "")
        if code and code not in known:
            groups.append((code, getattr(module, "title", code),
                           getattr(module, "description", "")))
            known.add(code)
    items = all_settings()
    return [(code, label, note, [s for s in items if s.group == code])
            for code, label, note in groups]
