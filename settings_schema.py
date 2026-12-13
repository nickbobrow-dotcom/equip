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
    ("billing", "Биллинг", "Felix 3: адрес и таймаут мостика"),
    ("collect", "Сбор MAC и портов", "Коммутаторы и история адресов"),
    ("olt", "PON и шейпер", "Терминалы и ограничение скорости"),
)

SETTINGS: tuple[Setting, ...] = (
    Setting("billing.enabled", "Биллинг включён", "billing", "bool", "1",
            "Выключить — сбор из биллинга не выполняется."),
    Setting("billing.bridge_url", "Адрес мостика", "billing", "text",
            "http://bill.vn-tel.ru:81/felix.php?funct=",
            "База адреса; метод добавляется к нему при запросе."),
    Setting("billing.timeout", "Таймаут запроса, секунд", "billing", "int", "180",
            "Сколько ждать ответ мостика.", min=5, max=600),

    Setting("mac_keep_days", "Хранить историю MAC, дней", "collect", "int", "90",
            "Срок хранения изученных адресов; та же настройка на «Обслуживании».",
            min=1, max=3650),

    Setting("shaper.enabled", "Шейпер включён", "olt", "bool", "1",
            "Общий выключатель; головы с галочкой «ограничивать скорость»."),
    Setting("shaper.tftp_host", "Приёмник конфигов TFTP", "olt", "text", "91.233.47.133",
            "Куда голова выгружает saved-config."),
)

BY_KEY = {s.key: s for s in SETTINGS}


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
    spec = BY_KEY.get(key)
    if spec is None:
        return ""
    if spec.secret:
        return config.env_value(spec.env_key, spec.default)[0]
    value = db_value(conn, key)
    return spec.default if value in (None, "") else value


def source(conn: sqlite3.Connection, key: str) -> str:
    """Откуда взято значение — для подписи в интерфейсе."""
    spec = BY_KEY.get(key)
    if spec is None:
        return "default"
    if spec.secret:
        return config.env_value(spec.env_key, spec.default)[1]
    return "db" if db_value(conn, key) not in (None, "") else "default"


def secret_present(key: str) -> bool:
    spec = BY_KEY.get(key)
    return bool(spec and spec.secret and config.env_value(spec.env_key)[0])


def validate(spec: Setting, raw: str) -> tuple[bool, str, str]:
    """(ok, нормализованное, ошибка). Пустое значение допустимо только для text."""
    text = str(raw or "").strip()
    if spec.readonly:
        return False, text, "поле только для чтения"
    if spec.kind == "bool":
        return True, "1" if text in ("1", "on", "true", "да") else "0", ""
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
    if not text and not spec.secret:
        return True, "", ""
    return True, text, ""


def save(conn: sqlite3.Connection, key: str, raw: str) -> tuple[bool, str]:
    """Сохраняет настройку. Секрет уходит в .env, остальное — в settings."""
    spec = BY_KEY.get(key)
    if spec is None:
        return False, "неизвестная настройка"
    ok, value, err = validate(spec, raw)
    if not ok:
        return False, err
    if spec.secret:
        if value == "":
            return True, ""          # пустое поле = не менять
        try:
            config.update_env({spec.env_key: value})
        except OSError as exc:
            return False, f"не удалось записать .env: {exc}"
        return True, ""
    ensure_table(conn)
    conn.execute("INSERT INTO settings(key, value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()
    return True, ""


def masked(conn: sqlite3.Connection, key: str) -> str:
    spec = BY_KEY.get(key)
    if spec and spec.secret:
        return "***" if secret_present(key) else ""
    return effective(conn, key)


def grouped() -> list[tuple[str, str, str, list[Setting]]]:
    """[(код, название, пояснение, настройки)] в порядке GROUPS."""
    return [(code, label, note, [s for s in SETTINGS if s.group == code])
            for code, label, note in GROUPS]
