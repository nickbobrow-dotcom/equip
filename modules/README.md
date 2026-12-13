# Модули

Ядро `/var/www/equip` не должно знать про телефонию, CRM или склад. Для новых
функций есть реестр `modules/registry.py` и контракт `modules/base.py`.

## Как добавить модуль

1. Создать `modules/telephony.py`:

```python
from modules.base import Module
from modules.registry import register


def page_html(conn):
    rows = conn.execute("SELECT ... FROM telephony_numbers LIMIT 50").fetchall()
    return "<h2>Телефония</h2>..."


register(Module(
    code="telephony",
    title="Телефония",
    description="Номера, линии и привязка к абонентам",
    nav_label="Телефония",
    order=200,
    page=page_html,
))
```

2. Импортировать модуль один раз при старте приложения (в `modules/__init__.py`),
   чтобы регистрация случилась до отрисовки меню/страниц.

3. Страница будет доступна по `/module/telephony`, список — `/modules`.

## Что уже есть в контракте

- `page(conn)` — HTML страницы; соединение с БД передаёт ядро.
- `settings` — место для `settings_schema.Setting`; модуль сможет добавить свои
  параметры в общий экран настроек.
- `jobs` — место для `scheduler.Job`; задачи модуля попадут в тот же cron/systemd.
- `nav_label` и `order` — как модуль показывать в навигации, когда таких модулей
  станет несколько.

Правило: модуль не импортирует `web/app.py` и не правит чужие таблицы. Общие
данные (абоненты, устройства, адреса) читаются через `equip_core` и `modules`
контракты; свои таблицы модуль создаёт собственной идемпотентной миграцией.
