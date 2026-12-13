"""Дополнительные модули сервиса (телефония, CRM и т.п.)."""
from .base import Module
from .registry import all_modules, get, register

__all__ = ["Module", "register", "get", "all_modules"]
