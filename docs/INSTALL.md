# Установка equip

Требуется Linux с systemd или cron, Python 3.10+, root.

```bash
sudo mkdir -p /var/www
sudo git clone git@github.com:nickbobrow-dotcom/equip.git /var/www/equip
cd /var/www/equip
sudo ./deploy/install.sh --systemd
```

Репозиторий приватный: на новом сервере нужен SSH-ключ с доступом к
`nickbobrow-dotcom/equip` (deploy key или ключ пользователя GitHub).

Установщик:

- создаёт `.venv` и ставит `requirements.txt`;
- создаёт каталоги данных и конфигурации (по умолчанию `data/` и `config/`
  рядом с проектом; переопределяются `EQUIP_DATA` и `EQUIP_CONFIG`);
- создаёт `.env` из шаблона (существующий не перезаписывает);
- инициализирует базу и первого пользователя `admin` (пароль печатается один раз);
- раскладывает systemd-юниты либо `/etc/cron.d/equip`;
- запускает веб и проверяет `/healthz`.

Полезные варианты:

```bash
sudo ./deploy/install.sh --cron             # cron вместо systemd
sudo ./deploy/install.sh --prefix /equip    # панель под путём /equip/
sudo env EQUIP_ADMIN_PASSWORD='...' ./deploy/install.sh   # пароль не в аргументах процесса
```

После установки:

```bash
cd /var/www/equip
./equipctl doctor
./equipctl settings list
```

Nginx и TLS — пример `deploy/nginx/equip.conf.example`; сертификаты и домен
подставляются на месте. Установщик не правит nginx автоматически.

## Перенос путей

Bootstrap-пути меняются в панели: «Настройки» → «Пути установки». Значения
пишутся в `.env`, сервис перезапускается. При смене пути к базе создаётся копия
текущей базы, остальные каталоги не переносятся. Для cron расписание
перерисовывается автоматически; для systemd после смены каталога данных или
журналов выполните:

```bash
sudo ./deploy/update.sh
```

Там же меняются адрес, порт и URL-префикс. При смене порта или префикса
сначала обновите `proxy_pass` и `location` в nginx, иначе внешний адрес
перестанет открываться. Для systemd после смены порта/префикса выполните
`sudo ./deploy/update.sh` — он перерисует unit-файлы.

## Проверка

```bash
curl -fsS http://127.0.0.1:9200/healthz
```

Ожидается `{"ok": true, "db": "ok", ...}`. Вход — логин `admin` и пароль,
который вывел установщик.
