#!/usr/bin/env bash
# Безопасный возврат BrightToDo к предыдущей успешной версии без разрушительного отката БД.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

usage() {
    cat <<'EOF'
Использование: rollback.sh [--confirm-schema-compatible]

Возвращает предыдущий сохранённый образ приложения без автоматического alembic
downgrade и без восстановления дампа поверх рабочей базы. Если ревизия БД совпадает
с сохранённой для предыдущей версии, возврат выполняется сразу. Если схема изменена
или совместимость не подтверждена, скрипт останавливается в безопасном состоянии и
показывает инструкцию восстановления в отдельную БД. Флаг --confirm-schema-compatible
разрешает запуск предыдущего образа только при явном подтверждении владельцем
обратной совместимости схемы (без изменения схемы).
EOF
}

confirm_schema=0
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --confirm-schema-compatible)
            confirm_schema=1
            shift
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            usage >&2
            die "неизвестный аргумент rollback: $1"
            ;;
    esac
done

load_config
require_runtime_layout
acquire_deploy_lock

if ! bash "${SCRIPT_DIR}/preflight.sh" --mode rollback; then
    exit 1
fi

state_require_installed
current_sha="$(state_get CURRENT_SHA)"
current_image="$(state_get CURRENT_IMAGE)"
previous_sha="$(state_get PREVIOUS_SHA)"
previous_image="$(state_get PREVIOUS_IMAGE)"
previous_schema_rev="$(state_get PREVIOUS_SCHEMA_REV)"
[[ "$current_sha" =~ ^[0-9a-f]{40}$ && "$previous_sha" =~ ^[0-9a-f]{40}$ && -n "$current_image" && -n "$previous_image" ]] || die "файл состояния содержит неполные сведения для отката."
require_clean_worktree

db_rev="$(db_revision)" || die "не удалось прочитать текущую ревизию Alembic; откат остановлен в безопасном состоянии."
if [[ "$db_rev" != "$previous_schema_rev" && "$confirm_schema" -ne 1 ]]; then
    now="$(now_utc)"
    state_set LAST_ROLLBACK_FROM_SHA "$current_sha"
    state_set LAST_ROLLBACK_AT "$now"
    state_set LAST_ROLLBACK_RESULT refused_schema
    state_save
    cat >&2 <<EOF
Откат остановлен: текущая ревизия схемы БД (${db_rev}) не совпадает с сохранённой ревизией предыдущей версии (${previous_schema_rev:-неизвестно}).
Автоматический alembic downgrade и восстановление дампа поверх рабочей БД не выполняются; версия ${current_sha} оставлена без изменений.
Безопасный порядок восстановления данных:
  1. Создайте резервную копию текущей БД: ./scripts/deploy/backup.sh
  2. Восстановите нужный дамп в отдельную пустую БД: ./scripts/deploy/restore.sh <имя-дампа.dump> <отдельная_база>
  3. Проверьте восстановленную БД и приложение, не удаляя исходные данные.
  4. Переключение на проверенную БД и версию выполняйте по согласованному плану.
Если предыдущая версия подтверждённо совместима с текущей схемой БД, запустите:
  ./scripts/deploy/rollback.sh --confirm-schema-compatible
EOF
    exit 1
fi

if ! git -C "$APP_DIR" cat-file -e "${previous_sha}^{commit}" 2>/dev/null; then
    die "коммит предыдущей версии ${previous_sha} отсутствует в локальном Git; откат остановлен без изменения приложения."
fi
info "Переключение чистого рабочего дерева на предыдущую версию ${previous_sha}..."
if ! git -C "$APP_DIR" switch --detach "$previous_sha" >/dev/null 2>&1; then
    die "не удалось переключить рабочее дерево на ${previous_sha}; откат остановлен."
fi

restore_current_after_failed_rollback() {
    local result="$1"
    local now
    now="$(now_utc)"
    if compose_image "$current_image" up -d --no-deps --force-recreate app \
        && wait_service_healthy app "${BRIGHTTODO_READY_TIMEOUT:-120}" \
        && wait_public_ready "${BRIGHTTODO_READY_TIMEOUT:-120}"; then
        git -C "$APP_DIR" switch --detach "$current_sha" >/dev/null 2>&1 || true
        state_set LAST_ROLLBACK_FROM_SHA "$current_sha"
        state_set LAST_ROLLBACK_AT "$now"
        state_set LAST_ROLLBACK_RESULT "$result"
        state_save
        error "откат не удался; установленная версия ${current_sha} восстановлена и работает."
        exit 1
    fi
    state_set LAST_ROLLBACK_FROM_SHA "$current_sha"
    state_set LAST_ROLLBACK_AT "$now"
    state_set LAST_ROLLBACK_RESULT "${result}_recovery_failed"
    state_save
    die "откат не удался, и не удалось автоматически вернуть версию ${current_sha}; проверьте status.sh и восстановите работоспособность вручную."
}

info "Запуск предыдущего образа ${previous_image}..."
if ! compose_image "$previous_image" up -d --no-deps --force-recreate app; then
    restore_current_after_failed_rollback failed_start
fi
if ! wait_service_healthy app "${BRIGHTTODO_READY_TIMEOUT:-120}"; then
    restore_current_after_failed_rollback failed_readiness
fi
if ! wait_public_ready "${BRIGHTTODO_READY_TIMEOUT:-120}"; then
    restore_current_after_failed_rollback failed_public_ready
fi

now="$(now_utc)"
state_set COMPOSE_PROJECT "$COMPOSE_PROJECT"
state_set INSTALLED yes
state_set CURRENT_SHA "$previous_sha"
state_set PREVIOUS_SHA "$current_sha"
state_set CURRENT_IMAGE "$previous_image"
state_set PREVIOUS_IMAGE "$current_image"
state_set CURRENT_SCHEMA_REV "$db_rev"
state_set PREVIOUS_SCHEMA_REV "$db_rev"
state_set UPDATED_AT "$now"
state_set LAST_ROLLBACK_FROM_SHA "$current_sha"
state_set LAST_ROLLBACK_AT "$now"
state_set LAST_ROLLBACK_RESULT success
state_save
info "Откат выполнен успешно: SHA ${current_sha} -> ${previous_sha}, образ ${previous_image}; схема БД не откатывалась (${db_rev})."
