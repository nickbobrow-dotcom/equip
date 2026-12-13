#!/usr/bin/env python3
"""Контракт модуля сервиса.

Модуль — самостоятельная функция (телефония, CRM, склад и т.п.), которая
добавляет страницу, настройки и задачи, не меняя ядро `web/app.py`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class Module:
    code: str
    title: str
    description: str = ""
    nav_label: str = ""                 # пусто — только через /modules
    order: int = 100
    # Страница модуля: получает sqlite3.Connection, возвращает HTML.
    page: Callable[[Any], str] | None = None
    # Зарезервировано для следующего этапа: модуль сможет добавить свои
    # settings_schema.Setting и scheduler.Job.
    settings: tuple = field(default_factory=tuple)
    jobs: tuple = field(default_factory=tuple)

    def render(self, conn) -> str:
        if self.page is None:
            return '<div class="card small">Модуль не содержит страницы.</div>'
        return self.page(conn)
