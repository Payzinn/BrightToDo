#!/usr/bin/env bash
# Предварительная проверка сервера BrightToDo перед запуском, обновлением или откатом.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

usage() {
    cat <<'EOF'
Использование: preflight.sh [--mode initial|update|rollback]

Проверяет Docker/Compose, утилиты, production-конфигурацию, права секретов,
каталоги, диск, память, архитектуру, Docker-подсети, порты 80/443 и состояние
BrightToDo. Не изменяет контейнеры, сети, firewall и данные. Значения секретов
не выводит.
EOF
}

mode="initial"
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --mode)
            [[ "$#" -ge 2 ]] || die "для --mode требуется значение initial, update или rollback."
            mode="$2"
            shift 2
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            die "неизвестный аргумент preflight: $1"
            ;;
    esac
done
case "$mode" in
    initial|update|rollback) ;;
    *) die "неизвестный режим preflight: ${mode}. Допустимы initial, update, rollback." ;;
esac

load_config
require_runtime_layout
validate_env_security
check_utilities
check_architecture
check_docker_daemon
check_compose_plugin
check_compose_configuration

min_free_mb="${BRIGHTTODO_MIN_FREE_MB:-}"
if [[ -z "$min_free_mb" ]]; then
    case "$mode" in
        initial) min_free_mb=1024 ;;
        update) min_free_mb=2048 ;;
        rollback) min_free_mb=512 ;;
    esac
fi
check_disk_space "$BRIGHTTODO_STATE_DIR" "$min_free_mb" "состояния deployment"
check_disk_space "$BRIGHTTODO_BACKUP_DIR" "$min_free_mb" "резервных копий"
check_memory
check_docker_subnets

state_loaded=0
allow_own_caddy=0
if state_exists; then
    state_load || die "не удалось прочитать файл состояния ${STATE_FILE}."
    state_loaded=1
    allow_own_caddy=1
    if [[ "$(state_get COMPOSE_PROJECT)" != "$COMPOSE_PROJECT" ]]; then
        die "имя Compose-проекта в состоянии ($(state_get COMPOSE_PROJECT)) не совпадает с BRIGHTTODO_COMPOSE_PROJECT=${COMPOSE_PROJECT}; это могло бы создать новые volumes. Восстановите прежнее имя проекта."
    fi
fi

case "$mode" in
    initial)
        if [[ "$state_loaded" -eq 0 ]] && existing_project_resources; then
            die "обнаружены существующие контейнеры или volumes Compose-проекта ${COMPOSE_PROJECT} без файла состояния. Не запускаю новую пустую PostgreSQL; восстановите state или укажите новый BRIGHTTODO_COMPOSE_PROJECT после проверки."
        fi
        check_ports "$allow_own_caddy"
        ;;
    update)
        [[ "$state_loaded" -eq 1 ]] || die "файл состояния deployment не найден: ${STATE_FILE}. Сначала выполните deploy.sh."
        state_require_installed
        current_image="$(state_get CURRENT_IMAGE)"
        [[ -n "$(state_get CURRENT_SHA)" && -n "$current_image" ]] || die "в состоянии не записаны текущий SHA или образ; обновление остановлено."
        docker image inspect "$current_image" >/dev/null 2>&1 || die "текущий образ ${current_image} отсутствует локально; обновление остановлено, чтобы не потерять возможность отката."
        docker volume inspect "${COMPOSE_PROJECT}_postgres_data" >/dev/null 2>&1 || die "volume PostgreSQL ${COMPOSE_PROJECT}_postgres_data не найден; проверьте состояние BrightToDo."

        postgres_cid="$(compose ps -q postgres 2>/dev/null || true)"
        [[ -n "$postgres_cid" ]] || die "контейнер postgres не найден; обновление возможно только при работающем PostgreSQL."
        [[ "$(docker inspect -f '{{.State.Status}}' "$postgres_cid" 2>/dev/null || true)" == "running" ]] || die "PostgreSQL не запущен; запустите существующий stack и повторите обновление."
        postgres_health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$postgres_cid" 2>/dev/null || true)"
        [[ "$postgres_health" == "healthy" ]] || die "PostgreSQL не находится в состоянии healthy (${postgres_health:-unknown}); обновление остановлено."

        app_cid="$(compose ps -q app 2>/dev/null || true)"
        [[ -n "$app_cid" ]] || die "контейнер app не найден; обновление возможно только при работающем приложении."
        app_health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$app_cid" 2>/dev/null || true)"
        [[ "$app_health" == "healthy" ]] || die "текущее приложение app не healthy (${app_health:-unknown}); обновление остановлено."
        caddy_cid="$(compose ps -q caddy 2>/dev/null || true)"
        [[ -n "$caddy_cid" && "$(docker inspect -f '{{.State.Status}}' "$caddy_cid" 2>/dev/null || true)" == "running" ]] || die "Caddy не запущен; обновление остановлено."
        db_revision >/dev/null || die "не удалось прочитать ревизию Alembic из PostgreSQL; проверьте состояние базы."
        wait_public_ready "${BRIGHTTODO_PREFLIGHT_READY_TIMEOUT:-20}" || die "текущее приложение не отвечает /health и /ready через HTTPS; обновление остановлено."
        check_ports 1
        ;;
    rollback)
        [[ "$state_loaded" -eq 1 ]] || die "файл состояния deployment не найден: ${STATE_FILE}. Откат невозможен."
        state_require_installed
        previous_sha="$(state_get PREVIOUS_SHA)"
        previous_image="$(state_get PREVIOUS_IMAGE)"
        [[ -n "$previous_sha" && -n "$previous_image" ]] || die "в состоянии нет сведений о предыдущей успешной версии; автоматический откат невозможен."
        [[ "$previous_sha" =~ ^[0-9a-f]{40}$ ]] || die "некорректный SHA предыдущей версии в состоянии."
        docker image inspect "$previous_image" >/dev/null 2>&1 || die "предыдущий образ ${previous_image} отсутствует локально; безопасный откат образом невозможен."
        docker volume inspect "${COMPOSE_PROJECT}_postgres_data" >/dev/null 2>&1 || die "volume PostgreSQL ${COMPOSE_PROJECT}_postgres_data не найден; проверьте состояние BrightToDo."

        postgres_cid="$(compose ps -q postgres 2>/dev/null || true)"
        [[ -n "$postgres_cid" ]] || die "контейнер postgres не найден; откат невозможен без работающего PostgreSQL."
        [[ "$(docker inspect -f '{{.State.Status}}' "$postgres_cid" 2>/dev/null || true)" == "running" ]] || die "PostgreSQL не запущен; запустите существующий stack и повторите откат."
        postgres_health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$postgres_cid" 2>/dev/null || true)"
        [[ "$postgres_health" == "healthy" ]] || die "PostgreSQL не находится в состоянии healthy (${postgres_health:-unknown}); откат остановлен."
        db_revision >/dev/null || die "не удалось прочитать ревизию Alembic из PostgreSQL; откат остановлен."
        check_ports 1
        ;;
esac

info "Предварительная проверка пройдена: режим=${mode}, проект=${COMPOSE_PROJECT}, домен=$(env_get DOMAIN), архитектура=$(uname -m)."
