#!/usr/bin/env bash
# Первоначальный запуск BrightToDo или безопасная проверка уже установленной версии.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

usage() {
    cat <<'EOF'
Использование: deploy.sh

Выполняет первоначальный запуск BrightToDo из текущего чистого коммита приложения:
проверяет сервер, собирает образ с тегом по SHA, запускает PostgreSQL, применяет
миграции Alembic, запускает приложение и Caddy, проверяет /health и /ready и
записывает установленную версию в состояние. Повторный запуск для уже установленного
SHA безопасно проверяет/поднимает существующий stack и не пересоздаёт секреты и
PostgreSQL volume. Для обновления используйте update.sh <полный-SHA>.
EOF
}

if [[ "$#" -gt 0 ]]; then
    case "$1" in
        --help|-h)
            usage
            exit 0
            ;;
        *)
            usage >&2
            die "deploy.sh не принимает аргументы; для обновления используйте update.sh <полный-SHA>."
            ;;
    esac
fi

load_config
require_runtime_layout
acquire_deploy_lock

if ! bash "${SCRIPT_DIR}/preflight.sh" --mode initial; then
    exit 1
fi

if state_exists; then
    state_load || die "не удалось прочитать файл состояния ${STATE_FILE}."
fi

if [[ "$(state_get INSTALLED)" == "yes" ]]; then
    head_sha="$(git_head)"
    require_clean_worktree
    current_sha="$(state_get CURRENT_SHA)"
    current_image="$(state_get CURRENT_IMAGE)"
    if [[ "$head_sha" != "$current_sha" ]]; then
        die "установлена версия ${current_sha}, текущий коммит ${head_sha}. Для смены версии используйте update.sh ${head_sha}."
    fi
    [[ -n "$current_image" ]] || die "в состоянии не записан образ текущей версии."
    docker image inspect "$current_image" >/dev/null 2>&1 || die "образ текущей версии ${current_image} отсутствует локально."
    compose_image "$current_image" up -d || die "не удалось запустить существующий production Compose stack."
    wait_service_healthy postgres "${BRIGHTTODO_WAIT_TIMEOUT:-60}" || die "PostgreSQL не готов."
    wait_migrate_success "${BRIGHTTODO_WAIT_TIMEOUT:-90}" || die "сервис migrate завершился с ошибкой."
    wait_service_healthy app "${BRIGHTTODO_READY_TIMEOUT:-120}" || die "приложение не стало healthy."
    wait_service_running caddy "${BRIGHTTODO_WAIT_TIMEOUT:-60}" || die "Caddy не запущен."
    wait_public_ready "${BRIGHTTODO_READY_TIMEOUT:-120}" || die "публичные проверки /health и /ready не прошли."
    db_revision >/dev/null || die "не удалось прочитать ревизию Alembic из PostgreSQL."
    info "BrightToDo уже установлен (SHA ${current_sha}); stack проверен, данные и секреты не изменялись."
    exit 0
fi

head_sha="$(git_head)"
require_clean_worktree

if ! state_exists; then
    state_init_empty
    state_set COMPOSE_PROJECT "$COMPOSE_PROJECT"
    state_save
fi
state_set COMPOSE_PROJECT "$COMPOSE_PROJECT"
state_set INSTALLED no
state_save

image="${BRIGHTTODO_IMAGE_PREFIX:-brighttodo-app}:${head_sha}"
info "Сборка production-образа ${image} из коммита ${head_sha}..."
if ! compose_image "$image" build app; then
    die "не удалось собрать образ приложения ${image}."
fi
docker image inspect "$image" >/dev/null 2>&1 || die "образ ${image} не найден после сборки."

info "Запуск PostgreSQL..."
compose_image "$image" up -d --no-deps postgres || die "не удалось запустить PostgreSQL."
wait_service_healthy postgres "${BRIGHTTODO_WAIT_TIMEOUT:-60}" || die "PostgreSQL не стал healthy."

info "Применение миграций Alembic..."
compose_image "$image" up -d --no-deps migrate || die "не удалось запустить сервис migrate."
if ! wait_migrate_success "${BRIGHTTODO_WAIT_TIMEOUT:-90}"; then
    die "миграции Alembic не выполнены; приложение не запускалось. PostgreSQL volume сохранён."
fi

info "Запуск приложения..."
compose_image "$image" up -d --no-deps app || die "не удалось запустить приложение."
wait_service_healthy app "${BRIGHTTODO_READY_TIMEOUT:-120}" || die "приложение не стало healthy; проверьте безопасные логи и повторите deploy.sh после устранения причины."
info "Запуск Caddy..."
compose_image "$image" up -d --no-deps caddy || die "не удалось запустить Caddy."
wait_service_running caddy "${BRIGHTTODO_WAIT_TIMEOUT:-60}" || die "Caddy не запустился."
wait_public_ready "${BRIGHTTODO_READY_TIMEOUT:-120}" || die "публичные проверки /health и /ready не прошли."

revision="$(db_revision)" || die "не удалось прочитать ревизию Alembic после миграций."
now="$(now_utc)"
state_set COMPOSE_PROJECT "$COMPOSE_PROJECT"
state_set INSTALLED yes
state_set CURRENT_SHA "$head_sha"
state_set PREVIOUS_SHA ""
state_set CURRENT_IMAGE "$image"
state_set PREVIOUS_IMAGE ""
state_set CURRENT_SCHEMA_REV "$revision"
state_set PREVIOUS_SCHEMA_REV ""
state_set INSTALLED_AT "$now"
state_set UPDATED_AT "$now"
state_set LAST_UPDATE_RESULT initial
state_set LAST_UPDATE_SHA "$head_sha"
state_set LAST_UPDATE_AT "$now"
state_set LAST_ROLLBACK_FROM_SHA ""
state_set LAST_ROLLBACK_AT ""
state_set LAST_ROLLBACK_RESULT ""
state_save

info "BrightToDo установлен и готов: SHA=${head_sha}, образ=${image}, ревизия=${revision}, домен=https://$(env_get DOMAIN)."
