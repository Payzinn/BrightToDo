#!/usr/bin/env bash
# Восстановление дампа BrightToDo в отдельную пустую базу через scripts/backup/restore.sh.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

usage() {
    cat <<'EOF'
Использование: restore.sh <файл-дампа.dump> <имя-отдельной-базы>

Файл дампа должен находиться в BRIGHTTODO_BACKUP_DIR (допускается имя файла или
путь внутри этого каталога). Восстановление выполняется только в отдельную пустую
базу; поверх production-базы и системных баз скрипт откажется. Значения секретов не
печатаются. Восстановление в отдельную БД не меняет рабочую базу незаметно.
EOF
}

if [[ "$#" -eq 1 && ( "$1" == "--help" || "$1" == "-h" ) ]]; then
    usage
    exit 0
fi
[[ "$#" -eq 2 ]] || {
    usage >&2
    die "требуются имя файла дампа и имя отдельной целевой базы."
}

backup_arg="$1"
target_db="$2"
[[ "$target_db" =~ ^[A-Za-z0-9_]+$ ]] || die "имя целевой базы должно содержать только латинские буквы, цифры и подчёркивание."
[[ "$backup_arg" =~ ^[A-Za-z0-9_.-]+$ ]] || die "имя файла дампа должно содержать только латинские буквы, цифры, точку, подчёркивание или дефис."

load_config
require_runtime_layout
check_utilities
check_docker_daemon
require_env POSTGRES_DB
require_env POSTGRES_USER
require_env POSTGRES_PASSWORD
acquire_shared_deploy_lock_for_restore

backup_filename="$backup_arg"
backup_path="${BRIGHTTODO_BACKUP_DIR}/${backup_filename}"
[[ -f "$backup_path" && -r "$backup_path" && -s "$backup_path" ]] || die "файл резервной копии не найден или пуст в ${BRIGHTTODO_BACKUP_DIR}: ${backup_filename}."
check_path_owner "$backup_path" "Файл резервной копии"

postgres_cid="$(compose ps -q postgres 2>/dev/null || true)"
[[ -n "$postgres_cid" ]] || die "контейнер postgres не найден; восстановление в отдельную базу требует запущенного PostgreSQL."
[[ "$(docker inspect -f '{{.State.Status}}' "$postgres_cid" 2>/dev/null || true)" == "running" ]] || die "PostgreSQL не запущен; запустите существующий stack и повторите восстановление."

if ! docker run --rm --user "$(id -u):$(id -g)" \
    --network "${COMPOSE_PROJECT}_backend" \
    --env-file "$ENV_FILE" \
    -e POSTGRES_HOST=postgres -e POSTGRES_PORT=5432 \
    -e RESTORE_MAINTENANCE_DB=postgres \
    -v "${APP_DIR}/scripts/backup:/scripts:ro" \
    -v "${BRIGHTTODO_BACKUP_DIR}:/backups:ro" \
    --entrypoint sh "$POSTGRES_IMAGE" /scripts/restore.sh \
    "/backups/${backup_filename}" "$target_db"; then
    error "восстановление дампа в отдельную базу завершилось с ошибкой."
    exit 1
fi
info "Восстановление выполнено в отдельную базу: ${target_db}. Исходная production-база не изменялась."
