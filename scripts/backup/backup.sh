#!/bin/sh
set -eu
umask 077

if [ "$#" -ne 0 ]; then
    echo "Использование: $0 (параметры задаются переменными окружения POSTGRES_HOST, POSTGRES_PORT, POSTGRES_DB, POSTGRES_USER, POSTGRES_PASSWORD, BACKUP_DIR, BACKUP_RETENTION_DAYS)" >&2
    exit 2
fi

db="${POSTGRES_DB:-}"
user="${POSTGRES_USER:-}"
password="${POSTGRES_PASSWORD:-}"
host="${POSTGRES_HOST:-postgres}"
port="${POSTGRES_PORT:-5432}"
dest_dir="${BACKUP_DIR:-/backups}"
retention_days="${BACKUP_RETENTION_DAYS:-0}"

if [ -z "$db" ] || [ -z "$user" ] || [ -z "$password" ]; then
    echo "Ошибка: задайте POSTGRES_DB, POSTGRES_USER и POSTGRES_PASSWORD." >&2
    exit 1
fi

case "$retention_days" in
    ''|*[!0-9]*)
        echo "Ошибка: BACKUP_RETENTION_DAYS должен быть неотрицательным целым числом." >&2
        exit 2
        ;;
esac

if [ ! -d "$dest_dir" ]; then
    mkdir -p "$dest_dir"
    chmod 700 "$dest_dir"
fi
if [ ! -w "$dest_dir" ]; then
    echo "Ошибка: каталог резервных копий недоступен для записи: $dest_dir" >&2
    exit 1
fi

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
target="${dest_dir}/${db}_backup_${timestamp}.dump"
if [ -e "$target" ]; then
    echo "Ошибка: файл резервной копии уже существует и не будет перезаписан: $target" >&2
    exit 1
fi

tmp="$(mktemp "${dest_dir}/.${db}_backup_${timestamp}.XXXXXX")"
chmod 600 "$tmp"

cleanup() {
    if [ -n "${tmp:-}" ] && [ -e "$tmp" ]; then
        rm -f -- "$tmp"
    fi
}
trap cleanup EXIT HUP INT TERM

PGPASSWORD="$password"
export PGPASSWORD

if ! pg_dump \
    --format=custom \
    --no-owner \
    --no-privileges \
    --no-password \
    --host="$host" \
    --port="$port" \
    --username="$user" \
    --dbname="$db" \
    --file="$tmp"; then
    echo "Ошибка: pg_dump завершился с ошибкой." >&2
    exit 1
fi

if [ ! -s "$tmp" ] || ! pg_restore --list "$tmp" >/dev/null 2>&1; then
    echo "Ошибка: созданный файл не является корректным custom-дампом PostgreSQL." >&2
    exit 1
fi

chmod 600 "$tmp"
if [ -e "$target" ]; then
    echo "Ошибка: файл резервной копии уже существует и не будет перезаписан: $target" >&2
    exit 1
fi
if ! ln "$tmp" "$target"; then
    echo "Ошибка: не удалось закрепить файл резервной копии: $target" >&2
    exit 1
fi
rm -f -- "$tmp"
tmp=""

if [ "$retention_days" -gt 0 ]; then
    find "$dest_dir" -type f -name "${db}_backup_*.dump" -mtime +"$retention_days" -exec rm -f -- {} \;
fi

echo "Создана резервная копия: $target"
