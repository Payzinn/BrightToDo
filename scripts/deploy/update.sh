#!/usr/bin/env bash
# Безопасное обновление BrightToDo до одобренного коммита origin/master с резервной копией.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

usage() {
    cat <<'EOF'
Использование: update.sh <полный-40-символьный-SHA>

Обновляет BrightToDo до коммита из подтверждённой origin/master:
проверяет блокировку, чистое дерево, отсутствие понижения версии, собирает новый
образ с отдельным тегом (прежний образ сохраняется), создаёт и проверяет резервную
копию, при необходимости останавливает старую версию перед несовместимой миграцией,
выполняет Alembic, запускает новую версию и проверяет /health и /ready. Состояние
установленной версии меняется только после успешной проверки.
EOF
}

if [[ "$#" -eq 1 && ( "$1" == "--help" || "$1" == "-h" ) ]]; then
    usage
    exit 0
fi
[[ "$#" -eq 1 ]] || {
    usage >&2
    die "укажите ровно один аргумент: полный SHA коммита."
}
target_sha="$1"
validate_full_sha "$target_sha"

load_config
require_runtime_layout
acquire_deploy_lock

if ! bash "${SCRIPT_DIR}/preflight.sh" --mode update; then
    exit 1
fi

state_require_installed
current_sha="$(state_get CURRENT_SHA)"
current_image="$(state_get CURRENT_IMAGE)"
installed_at_before="$(state_get INSTALLED_AT)"
[[ "$current_sha" =~ ^[0-9a-f]{40}$ && -n "$current_image" ]] || die "файл состояния содержит неполные сведения о текущей версии."

require_clean_worktree

if ! git -C "$APP_DIR" fetch --prune origin "+refs/heads/master:refs/remotes/origin/master" >/dev/null 2>&1; then
    die "не удалось получить origin/master из Git. Обновление остановлено."
fi
if ! git -C "$APP_DIR" cat-file -e "${target_sha}^{commit}" 2>/dev/null; then
    die "коммит ${target_sha} отсутствует в локальном репозитории после fetch."
fi
if ! git -C "$APP_DIR" merge-base --is-ancestor "$target_sha" refs/remotes/origin/master; then
    die "коммит ${target_sha} не входит в подтверждённую ветку origin/master; обновление запрещено."
fi
if [[ "$target_sha" == "$current_sha" ]]; then
    info "Версия ${target_sha} уже установлена; изменения не требуются."
    exit 0
fi
if git -C "$APP_DIR" merge-base --is-ancestor "$target_sha" "$current_sha"; then
    die "целевой коммит ${target_sha} старше установленного ${current_sha}: непредусмотренное понижение версии запрещено. Для возврата используйте rollback.sh."
fi
if ! git -C "$APP_DIR" merge-base --is-ancestor "$current_sha" "$target_sha"; then
    die "целевой коммит ${target_sha} не является продолжением установленного ${current_sha}; история разошлась, обновление остановлено."
fi

save_update_failure() {
    local result="$1"
    state_set LAST_UPDATE_RESULT "$result"
    state_set LAST_UPDATE_SHA "$target_sha"
    state_set LAST_UPDATE_AT "$(now_utc)"
    state_save
}

restore_worktree() {
    local sha="$1"
    if [[ "$(git -C "$APP_DIR" rev-parse --verify HEAD 2>/dev/null || true)" != "$sha" ]]; then
        git -C "$APP_DIR" switch --detach "$sha" >/dev/null 2>&1 || error "не удалось вернуть рабочее дерево на ${sha}; проверьте git status вручную."
    fi
}

image_alembic_head() {
    local image="$1"
    local output heads count
    output="$(docker run --rm --entrypoint python "$image" -m alembic heads 2>/dev/null || true)"
    heads="$(printf '%s\n' "$output" | awk 'NF && $1 ~ /^[A-Za-z0-9_]+$/ {print $1}' | sort -u)"
    count="$(printf '%s\n' "$heads" | awk 'NF {n++} END {print n+0}')"
    if [[ "$count" -ne 1 ]]; then
        return 1
    fi
    printf '%s' "$heads"
}

new_image="${BRIGHTTODO_IMAGE_PREFIX:-brighttodo-app}:${target_sha}"
info "Переключение чистого рабочего дерева на ${target_sha} и сборка образа ${new_image}..."
if ! git -C "$APP_DIR" switch --detach "$target_sha" >/dev/null 2>&1; then
    save_update_failure failed_checkout
    die "не удалось переключить рабочее дерево на ${target_sha}; обновление отменено."
fi
if [[ "$(git_head)" != "$target_sha" ]]; then
    save_update_failure failed_checkout
    restore_worktree "$current_sha"
    die "после переключения HEAD не совпадает с целевым SHA; обновление отменено."
fi

if ! compose_image "$new_image" build app; then
    save_update_failure failed_build
    restore_worktree "$current_sha"
    die "не удалось собрать образ ${new_image}; установленная версия ${current_sha} не изменялась."
fi
docker image inspect "$new_image" >/dev/null 2>&1 || {
    save_update_failure failed_build
    restore_worktree "$current_sha"
    die "образ ${new_image} не найден после сборки; обновление отменено."
}

old_rev="$(db_revision)" || {
    save_update_failure failed_db_state
    restore_worktree "$current_sha"
    die "не удалось прочитать текущую ревизию Alembic; обновление отменено."
}
target_head="$(image_alembic_head "$new_image")" || {
    save_update_failure failed_image_check
    restore_worktree "$current_sha"
    die "не удалось однозначно определить head миграций Alembic в образе ${new_image}."
}
schema_changed=0
if [[ "$old_rev" != "$target_head" ]]; then
    schema_changed=1
fi

if ! try_acquire_backup_lock_for_update; then
    save_update_failure failed_backup_busy
    restore_worktree "$current_sha"
    die "уже выполняется плановая или ручная резервная копия; обновление отменено."
fi

old_app_stopped=0
restart_old_app_after_failed_backup() {
    if [[ "$old_app_stopped" -eq 1 ]]; then
        info "Возвращаю предыдущую версию ${current_sha}: схема БД ещё не изменялась."
        if compose_image "$current_image" up -d --no-deps --force-recreate app \
            && wait_service_healthy app "${BRIGHTTODO_READY_TIMEOUT:-120}" \
            && wait_public_ready "${BRIGHTTODO_READY_TIMEOUT:-120}"; then
            return 0
        fi
        return 1
    fi
    return 0
}

if [[ "$schema_changed" -eq 1 ]]; then
    old_app_stopped=1
    info "Обнаружено изменение схемы БД (${old_rev} -> ${target_head}); останавливаю старую версию приложения до резервной копии и миграций..."
    if ! compose stop app >/dev/null 2>&1; then
        save_update_failure failed_stop_old_app
        restore_worktree "$current_sha"
        die "не удалось остановить старую версию перед изменением схемы; обновление отменено."
    fi
fi

backup_name=""
backup_at=""
if ! run_backup_operation "$(backup_retention_value "")"; then
    if ! restart_old_app_after_failed_backup; then
        save_update_failure failed_backup_recovery_failed
        die "резервная копия не создана, и не удалось автоматически вернуть предыдущую версию; проверьте status.sh и восстановите работоспособность вручную."
    fi
    save_update_failure failed_backup
    restore_worktree "$current_sha"
    die "резервная копия не создана; обновление отменено, установленная версия ${current_sha} сохранена."
fi
backup_name="$LAST_BACKUP_FILE_RESULT"
backup_at="$LAST_BACKUP_AT_RESULT"
state_set LAST_BACKUP_FILE "$backup_name"
state_set LAST_BACKUP_AT "$backup_at"

info "Применение миграций Alembic версии ${target_sha}..."
if ! compose_image "$new_image" up -d --no-deps --force-recreate migrate; then
    save_update_failure failed_migration
    restore_worktree "$current_sha"
    die "не удалось запустить сервис migrate; установленная версия ${current_sha} не изменена, резервная копия: ${backup_name}."
fi
if ! wait_migrate_success "${BRIGHTTODO_WAIT_TIMEOUT:-90}"; then
    save_update_failure failed_migration
    restore_worktree "$current_sha"
    if [[ "$old_app_stopped" -eq 1 ]]; then
        info "Миграция не завершилась; старая версия оставлена остановленной, так как совместимость схемы не подтверждена. Резервная копия: ${backup_name}."
    fi
    die "миграции Alembic не выполнены; новая версия не запускалась. Резервная копия: ${backup_name}."
fi
new_rev="$(db_revision)" || {
    save_update_failure failed_migration
    restore_worktree "$current_sha"
    die "не удалось прочитать ревизию Alembic после миграции; новая версия не запускалась. Резервная копия: ${backup_name}."
}
if [[ "$new_rev" != "$target_head" ]]; then
    save_update_failure failed_migration
    restore_worktree "$current_sha"
    die "ревизия БД ${new_rev} не совпадает с head миграций образа ${target_head}; новая версия не запускалась. Резервная копия: ${backup_name}."
fi

info "Запуск новой версии ${target_sha}..."
new_app_ok=1
if ! compose_image "$new_image" up -d --no-deps --force-recreate app; then
    new_app_ok=0
elif ! wait_service_healthy app "${BRIGHTTODO_READY_TIMEOUT:-120}"; then
    new_app_ok=0
elif ! wait_public_ready "${BRIGHTTODO_READY_TIMEOUT:-120}"; then
    new_app_ok=0
fi

if [[ "$new_app_ok" -ne 1 ]]; then
    if [[ "$schema_changed" -eq 0 ]]; then
        info "Новая версия не прошла проверку готовности; возвращаю предыдущий образ ${current_image} (схема БД не менялась)..."
        if compose_image "$current_image" up -d --no-deps --force-recreate app \
            && wait_service_healthy app "${BRIGHTTODO_READY_TIMEOUT:-120}" \
            && wait_public_ready "${BRIGHTTODO_READY_TIMEOUT:-120}"; then
            save_update_failure failed_readiness_recovered
            restore_worktree "$current_sha"
            die "новая версия ${target_sha} не прошла readiness; предыдущая версия ${current_sha} восстановлена. Резервная копия: ${backup_name}."
        fi
        save_update_failure failed_readiness_recovery_failed
        restore_worktree "$current_sha"
        die "новая версия ${target_sha} не прошла readiness, и не удалось вернуть предыдущую версию; проверьте status.sh. Резервная копия: ${backup_name}."
    fi
    compose stop app >/dev/null 2>&1 || true
    save_update_failure failed_readiness_schema_changed
    restore_worktree "$current_sha"
    info "Схема БД изменена; старая версия не запускается без подтверждения совместимости. Для восстановления используйте отдельную БД: ./scripts/deploy/restore.sh ${backup_name} <отдельная_база>, затем проверьте данные и выберите безопасный план переключения."
    die "новая версия ${target_sha} не прошла readiness после изменения схемы; приложение остановлено в безопасном состоянии. Резервная копия: ${backup_name}."
fi

now="$(now_utc)"
state_set COMPOSE_PROJECT "$COMPOSE_PROJECT"
state_set INSTALLED yes
state_set CURRENT_SHA "$target_sha"
state_set PREVIOUS_SHA "$current_sha"
state_set CURRENT_IMAGE "$new_image"
state_set PREVIOUS_IMAGE "$current_image"
state_set CURRENT_SCHEMA_REV "$new_rev"
state_set PREVIOUS_SCHEMA_REV "$old_rev"
state_set INSTALLED_AT "$installed_at_before"
state_set UPDATED_AT "$now"
state_set LAST_UPDATE_RESULT success
state_set LAST_UPDATE_SHA "$target_sha"
state_set LAST_UPDATE_AT "$now"
state_set LAST_BACKUP_FILE "$backup_name"
state_set LAST_BACKUP_AT "$backup_at"
state_save

info "Обновление успешно: SHA ${current_sha} -> ${target_sha}, образ ${new_image}, ревизия БД ${new_rev}, резервная копия ${backup_name}."
