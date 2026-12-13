#!/usr/bin/env python3
"""Конфигурация установки: bootstrap-значения и секреты из .env.

Runtime-настройки живут в базе и правятся в панели; этот модуль отвечает только
за то, что нужно прочитать до подключения к базе, и за секреты, которые в базе
не храним. Приоритет: окружение процесса, затем .env, затем значение по умолчанию.
"""
from __future__ import annotations

import os
import re
import tempfile

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ENV_FILE = os.path.join(PROJECT_DIR, ".env")
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_./:@?&=+%*,~-]*$")


def env_path(path: str | None = None) -> str:
    """Путь к .env: аргумент, EQUIP_ENV_FILE или файл рядом с проектом."""
    if path:
        return os.path.abspath(path)
    raw = os.environ.get("EQUIP_ENV_FILE") or DEFAULT_ENV_FILE
    if not os.path.isabs(raw):
        raw = os.path.join(PROJECT_DIR, raw)
    return os.path.abspath(raw)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        body = value[1:-1]
        return (body.replace("\\n", "\n").replace('\\"', '"')
                .replace("\\\\", "\\"))
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def read_env(path: str | None = None) -> dict[str, str]:
    """KEY=VALUE из .env. Комментарии и пустые строки пропускаются."""
    out: dict[str, str] = {}
    try:
        with open(env_path(path), encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                if key:
                    out[key] = _unquote(val)
    except OSError:
        pass
    return out


def load_env(path: str | None = None) -> None:
    """Загружает .env в окружение, не перебивая уже заданные переменные."""
    for key, value in read_env(path).items():
        os.environ.setdefault(key, value)


def env_value(key: str, default: str = "") -> tuple[str, str]:
    """(значение, источник): env — переменная процесса, .env — файл, default — нет."""
    if key in os.environ and os.environ.get(key) not in (None, ""):
        return os.environ[key], "env"
    value = read_env().get(key)
    if value not in (None, ""):
        return value, ".env"
    return default, "default"


def _format_value(value: str) -> str:
    value = str(value)
    if _SAFE_VALUE.match(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def update_env(values: dict[str, str], path: str | None = None) -> str:
    """Атомарно обновляет ключи в .env, сохраняя остальные строки и комментарии.

    Файл создаётся с правами 600: в нём лежат пароли биллинга и доступов.
    """
    target = env_path(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    try:
        with open(target, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        lines = []
    pending = dict(values)
    result: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in pending:
                result.append(f"{key}={_format_value(pending.pop(key))}")
                continue
        result.append(line)
    for key, value in pending.items():
        result.append(f"{key}={_format_value(value)}")
    fd, tmp = tempfile.mkstemp(prefix=".env.", dir=directory, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(result).rstrip("\n") + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    for key, value in values.items():
        os.environ[key] = value
    return target
