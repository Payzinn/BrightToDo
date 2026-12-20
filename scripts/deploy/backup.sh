#!/usr/bin/env bash
# Ручной и плановый запуск резервного копирования BrightToDo на хосте.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

usage() {
    cat <<'EOF'
Использование: backup.sh [--retention-days N]

Создаёт и проверяет custom-дамп PostgreSQL через scripts/backup/backup.sh в
изолированном контейнере postgres образа, сохраняет его в BRIGHTTODO_BACKUP_DIR
с правами 600 и обновляет состояние deployment. По умолчанию срок хранения берётся
из BACKUP_RETENTION_DAYS (в production-конфигурации 14 дней; 0 отключает очистку).
Не допускает одновременную копию и обновление приложения. Секреты не печатает.
EOF
}

retention_arg=""
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --retention-days)
            [[ "$#" -ge 2 ]] || die "для --retention-days требуется целое число дней."
            retention_arg="$2"
            shift 2
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            die "неизвестный аргумент backup: $1"
            ;;
    esac
done
if [[ -n "$retention_arg" ]]; then
    validate_retention_days "$retention_arg"
fi

load_config
require_runtime_layout
check_utilities
check_docker_daemon
require_env POSTGRES_DB
require_env POSTGRES_USER
require_env POSTGRES_PASSWORD
acquire_backup_locks_for_manual

retention="$(backup_retention_value "$retention_arg")"
validate_retention_days "$retention"
run_backup_operation "$retention"
record_backup_in_state_if_present "$LAST_BACKUP_FILE_RESULT" "$LAST_BACKUP_AT_RESULT"
info "Резервное копирование завершено успешно: ${LAST_BACKUP_FILE_RESULT}"
