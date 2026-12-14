#!/usr/bin/env bash
# Установка equip на чистый Linux-сервер (bare metal, без Docker).
# Запуск: sudo ./deploy/install.sh [--cron|--systemd] [--prefix /equip]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${EQUIP_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
DATA="${EQUIP_DATA:-$ROOT/data}"
CONF="${EQUIP_CONFIG:-$ROOT/config}"
PYTHON="${PYTHON:-python3}"
SCHEDULER="${EQUIP_SCHEDULER:-systemd}"
PREFIX="${EQUIP_PREFIX:-}"
ADMIN_PASSWORD="${EQUIP_ADMIN_PASSWORD:-}"
HOST="${EQUIP_HOST:-127.0.0.1}"
PORT="${EQUIP_PORT:-9200}"
GROUP="${EQUIP_GROUP:-}"
NO_SERVICE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --cron) SCHEDULER=cron ;;
    --systemd) SCHEDULER=systemd ;;
    --prefix) PREFIX="${2:-}"; shift ;;
    --no-service) NO_SERVICE=1 ;;
    *) echo "неизвестный аргумент: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$(id -u)" != "0" ]; then
  echo "нужен root: sudo $0" >&2
  exit 1
fi
if [ -n "$GROUP" ] && ! getent group "$GROUP" >/dev/null 2>&1; then
  echo "группа не найдена: $GROUP (создайте её или не задавайте EQUIP_GROUP)" >&2
  exit 1
fi
if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "не найден $PYTHON (нужен Python 3.10+)" >&2
  exit 1
fi
"$PYTHON" - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("нужен Python 3.10+, найден %s" % sys.version.split()[0])
PY
if ! "$PYTHON" -c 'import ensurepip, venv' >/dev/null 2>&1; then
  echo "у $PYTHON нет модулей ensurepip/venv — установите пакет python3-venv (Debian/Ubuntu: apt-get install -y python3-venv)" >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "не найден curl — установите curl (Debian/Ubuntu: apt-get install -y curl)" >&2
  exit 1
fi

install -d -m 0750 "$DATA" "$DATA/bill" "$DATA/configs_backup" "$DATA/reports" "$DATA/backups"
install -d -m 0755 "$CONF"
if [ ! -d "$ROOT/.venv" ]; then
  "$PYTHON" -m venv "$ROOT/.venv"
fi
"$ROOT/.venv/bin/python" -m pip install --upgrade pip >/dev/null
"$ROOT/.venv/bin/pip" install -r "$ROOT/requirements.txt"

if [ ! -f "$ROOT/.env" ]; then
  cat > "$ROOT/.env" <<EOF
# Создано install.sh. Секреты и локальные пути — только здесь.
EQUIP_HOST=$HOST
EQUIP_PORT=$PORT
EQUIP_PREFIX=$PREFIX
EQUIP_DB=$DATA/equip.sqlite3
EQUIP_SCHEMA=$ROOT/schema.sql
EQUIP_SESSION_KEY=$CONF/session.key
EOF
  chmod 600 "$ROOT/.env"
fi
# --prefix должен сохраниться в .env, иначе после перезагрузки cron поднимет старый путь.
if [ -n "$PREFIX" ]; then
  PYTHONPATH="$ROOT" "$ROOT/.venv/bin/python" - "$ROOT/.env" "$PREFIX" <<'PY'
import sys
import config
config.update_env({"EQUIP_PREFIX": sys.argv[2]}, sys.argv[1])
PY
fi
# .env читает только Python (equipctl/config): source исполнял бы $(...) из значений.
DB="$("$ROOT/equipctl" env EQUIP_DB --default "$DATA/equip.sqlite3")"
SCHEMA="$("$ROOT/equipctl" env EQUIP_SCHEMA --default "$ROOT/schema.sql")"
HOST="$("$ROOT/equipctl" env EQUIP_HOST --default 127.0.0.1)"
PORT="$("$ROOT/equipctl" env EQUIP_PORT --default 9200)"
if [ -z "$PREFIX" ]; then
  PREFIX="$("$ROOT/equipctl" env EQUIP_PREFIX --default "")"
fi
DATA="$(dirname "$DB")"

if [ -n "$ADMIN_PASSWORD" ]; then
  EQUIP_ADMIN_PASSWORD="$ADMIN_PASSWORD" "$ROOT/equipctl" --db "$DB" init --schema "$SCHEMA"
else
  "$ROOT/equipctl" --db "$DB" init --schema "$SCHEMA"
fi
"$ROOT/equipctl" --db "$DB" migrate --root "$ROOT"
if [ -n "$GROUP" ]; then
  chgrp -R "$GROUP" "$ROOT" "$DATA" "$CONF"
fi

if [ "$NO_SERVICE" = 1 ]; then
  echo "сервис не устанавливался (--no-service)"
  exit 0
fi

if [ "$SCHEDULER" = systemd ] && command -v systemctl >/dev/null 2>&1; then
  "$ROOT/equipctl" schedule render --format systemd --root "$ROOT" \
    --python "$ROOT/.venv/bin/python" --data "$DATA" --prefix "$PREFIX" \
    --host "$HOST" --port "$PORT" --out /etc/systemd/system >/dev/null
  systemctl daemon-reload
  systemctl enable --now equip-web.service
  for timer in /etc/systemd/system/equip-*.timer; do
    systemctl enable --now "$(basename "$timer")"
  done
else
  tmp="$(mktemp)"
  "$ROOT/equipctl" schedule render --format cron --root "$ROOT" \
    --python "$ROOT/.venv/bin/python" --data "$DATA" --prefix "$PREFIX" \
    --host "$HOST" --port "$PORT" > "$tmp"
  install -m 0644 "$tmp" /etc/cron.d/equip
  rm -f "$tmp"
  (cd "$ROOT" && setsid env EQUIP_PREFIX="$PREFIX" "$ROOT/.venv/bin/python" web/app.py \
     >> "$DATA/web.log" 2>&1 &)
fi

ok=0
for _ in $(seq 1 60); do
  if curl -fsS -m 3 "http://$HOST:$PORT/healthz" >/dev/null 2>&1; then
    ok=1
    echo "веб отвечает: http://$HOST:$PORT/healthz"
    break
  fi
  sleep 2
done
if [ "$ok" != 1 ]; then
  echo "healthz не отвечает: http://$HOST:$PORT/healthz" >&2
  exit 1
fi

cat <<EOF

Установка завершена.
  проект: $ROOT
  данные: $DATA
  env:    $ROOT/.env
  запуск: $SCHEDULER

Nginx/TLS:
  пример — $ROOT/deploy/nginx/equip.conf.example
  скопируйте его в sites-available, замените домен и сертификаты.

Проверка:
  $ROOT/equipctl doctor
EOF
