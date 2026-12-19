#!/bin/sh
set -eu
umask 077

usage() {
    echo "Использование: $0 <файл-резервной-копии.dump> <имя-целевой-базы>" >&2
    echo "Параметры подключения: POSTGRES_HOST, POSTGRES_PORT, POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB (имя production-базы для защиты от перезаписи)." >&2
}

if [ "$#" -ne 2 ]; then
    usage
    exit 2
fi

backup_file="$1"
target_db="$2"
host="${POSTGRES_HOST:-postgres}"
port="${POSTGRES_PORT:-5432}"
user="${POSTGRES_USER:-}"
password="${POSTGRES_PASSWORD:-}"
production_db="${POSTGRES_DB:-}"
maintenance_db="${RESTORE_MAINTENANCE_DB:-postgres}"

case "$target_db" in
    ""|*[!A-Za-z0-9_]*)
        echo "Ошибка: имя целевой базы должно содержать только латинские буквы, цифры и подчёркивание." >&2
        exit 2
        ;;
    postgres|template0|template1)
        echo "Ошибка: восстановление в системную базу $target_db запрещено." >&2
        exit 1
        ;;
esac

if [ -z "$user" ] || [ -z "$password" ] || [ -z "$production_db" ]; then
    echo "Ошибка: задайте POSTGRES_USER, POSTGRES_PASSWORD и POSTGRES_DB." >&2
    exit 1
fi

if [ "$target_db" = "$production_db" ]; then
    echo "Ошибка: восстановление поверх production-базы $production_db запрещено. Укажите отдельную пустую базу." >&2
    exit 1
fi

if [ ! -f "$backup_file" ]; then
    echo "Ошибка: файл резервной копии не найден: $backup_file" >&2
    exit 1
fi
if [ ! -r "$backup_file" ] || [ ! -s "$backup_file" ]; then
    echo "Ошибка: файл резервной копии недоступен для чтения или пуст." >&2
    exit 1
fi

PGPASSWORD="$password"
export PGPASSWORD

if ! pg_restore --list "$backup_file" >/dev/null 2>&1; then
    echo "Ошибка: файл не является корректным custom-дампом PostgreSQL." >&2
    exit 1
fi

psql_base() {
    psql --no-password --host="$host" --port="$port" --username="$user" "$@"
}

exists="$(psql_base --dbname="$maintenance_db" -tAc "SELECT 1 FROM pg_database WHERE datname = '${target_db}'" | tr -d '[:space:]')"
created=0
if [ "$exists" != "1" ]; then
    if ! psql_base --dbname="$maintenance_db" -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"${target_db}\"" >/dev/null; then
        echo "Ошибка: не удалось создать целевую базу $target_db." >&2
        exit 1
    fi
    created=1
else
    table_count="$(psql_base --dbname="$target_db" -tAc "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')" | tr -d '[:space:]')"
    if [ "$table_count" != "0" ]; then
        echo "Ошибка: целевая база $target_db не пуста. Восстановление возможно только в отдельную пустую базу." >&2
        exit 1
    fi
fi

if ! pg_restore \
    --no-password \
    --host="$host" \
    --port="$port" \
    --username="$user" \
    --dbname="$target_db" \
    --no-owner \
    --no-privileges \
    --exit-on-error \
    --single-transaction \
    "$backup_file" >/dev/null; then
    echo "Ошибка: pg_restore завершился с ошибкой." >&2
    if [ "$created" = "1" ]; then
        psql_base --dbname="$maintenance_db" -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"${target_db}\"" >/dev/null 2>&1 || true
    fi
    exit 1
fi

echo "Резервная копия восстановлена в отдельную базу: $target_db"
