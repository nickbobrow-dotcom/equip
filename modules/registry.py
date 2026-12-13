#!/usr/bin/env python3
"""Реестр модулей: явная регистрация без автозагрузки стороннего кода."""
from __future__ import annotations

from .base import Module

_MODULES: dict[str, Module] = {}


def register(module: Module) -> Module:
    if module.code in _MODULES:
        raise ValueError(f"модуль уже зарегистрирован: {module.code}")
    _MODULES[module.code] = module
    return module


def get(code: str) -> Module | None:
    return _MODULES.get(code)


def all_modules() -> list[Module]:
    return sorted(_MODULES.values(), key=lambda m: (m.order, m.title))
