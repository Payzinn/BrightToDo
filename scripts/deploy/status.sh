#!/usr/bin/env bash
# Безопасный просмотр состояния BrightToDo без вывода секретов и без изменения состояния.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

case "${1:-}" in
    --help|-h)
        cat <<'EOF'
Использование: status.sh

Показывает установленный и предыдущий SHA, контейнеры, PostgreSQL и ревизию
миграций, результаты /health и /ready, доступность HTTPS, диск, память, последнюю
резервную копию и состояние backup timer. Команда только читает сведения и не
выводит DATABASE_URL, пароли, CSRF_SECRET, содержимое env, cookie, токены и БД.
EOF
        exit 0
        ;;
    "")
        ;;
    *)
        printf 'Ошибка: status.sh не принимает аргументы (см. --help).\n' >&2
        exit 2
        ;;
esac

require_service_user

status_config_ok=0
status_config_error=""
if [[ ! -f "$ENV_FILE" ]]; then
    status_config_error="файл ${ENV_FILE} не найден"
else
    status_try_env() {
        local file="$1"
        local line key value
        ENV_VALUES=()
        [[ -r "$file" ]] || return 1
        while IFS= read -r line || [[ -n "$line" ]]; do
            line="${line%$'\r'}"
            if [[ -z "${line//[[:space:]]/}" || "$line" == \#* ]]; then
                continue
            fi
            [[ "$line" == *=* ]] || return 1
            key="$(trim_value "${line%%=*}")"
            value="${line#*=}"
            [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
            [[ -n "${ENV_VALUES[$key]+x}" ]] && return 1
            ENV_VALUES["$key"]="$value"
        done < "$file"
        return 0
    }
    # Отдельный безопасный разбор без завершения status при ошибке конфигурации.
    if status_try_env "$ENV_FILE" 2>/dev/null; then
        status_config_ok=1
    else
        status_config_error="не удалось безопасно прочитать ${ENV_FILE}"
    fi
fi

if [[ "$status_config_ok" -eq 1 ]]; then
    if [[ -z "$COMPOSE_PROJECT" ]]; then
        COMPOSE_PROJECT="$(env_get BRIGHTTODO_COMPOSE_PROJECT "brighttodo-prod")"
    fi
    if [[ -z "$BRIGHTTODO_STATE_DIR" ]]; then
        BRIGHTTODO_STATE_DIR="$(env_get BRIGHTTODO_STATE_DIR "/opt/brighttodo/state")"
    fi
    if [[ -z "$BRIGHTTODO_BACKUP_DIR" ]]; then
        BRIGHTTODO_BACKUP_DIR="$(env_get BRIGHTTODO_BACKUP_DIR "/opt/brighttodo/backups")"
    fi
    STATE_FILE="${BRIGHTTODO_STATE_DIR}/deployment.state"
    PUBLIC_URL="${BRIGHTTODO_PUBLIC_URL:-https://$(env_get DOMAIN)}"
else
    [[ -n "$COMPOSE_PROJECT" ]] || COMPOSE_PROJECT="неизвестно"
    [[ -n "$BRIGHTTODO_STATE_DIR" ]] || BRIGHTTODO_STATE_DIR="/opt/brighttodo/state"
    [[ -n "$BRIGHTTODO_BACKUP_DIR" ]] || BRIGHTTODO_BACKUP_DIR="/opt/brighttodo/backups"
    STATE_FILE="${BRIGHTTODO_STATE_DIR}/deployment.state"
    PUBLIC_URL="${BRIGHTTODO_PUBLIC_URL:-}"
fi

state_ok=0
if [[ -f "$STATE_FILE" ]]; then
    if state_load 2>/dev/null; then
        state_ok=1
    fi
fi

info "BrightToDo: состояние deployment"
info "Каталог приложения: ${APP_DIR}"
if [[ "$status_config_ok" -eq 1 ]]; then
    info "Compose-проект: ${COMPOSE_PROJECT}"
    info "Домен: $(env_get DOMAIN)"
else
    info "Конфигурация: ${status_config_error}"
fi

if [[ "$state_ok" -eq 1 ]]; then
    info "Установленный SHA: $(state_get CURRENT_SHA)"
    info "Предыдущий успешный SHA: $(state_get PREVIOUS_SHA)"
    info "Текущий образ: $(state_get CURRENT_IMAGE)"
    info "Предыдущий образ: $(state_get PREVIOUS_IMAGE)"
    info "Ревизия схемы (состояние): $(state_get CURRENT_SCHEMA_REV)"
    info "Дата установки: $(state_get INSTALLED_AT)"
    info "Последнее изменение: $(state_get UPDATED_AT)"
    info "Последнее обновление: $(state_get LAST_UPDATE_RESULT) ($(state_get LAST_UPDATE_SHA), $(state_get LAST_UPDATE_AT))"
    if [[ -n "$(state_get LAST_ROLLBACK_RESULT)" ]]; then
        info "Последний откат: $(state_get LAST_ROLLBACK_RESULT) (из $(state_get LAST_ROLLBACK_FROM_SHA), $(state_get LAST_ROLLBACK_AT))"
    fi
else
    info "Состояние deployment: файл ${STATE_FILE} не найден или повреждён"
fi

docker_ok=0
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    docker_ok=1
fi
if [[ "$docker_ok" -eq 1 && "$status_config_ok" -eq 1 ]]; then
    info "Контейнеры:"
    for service in postgres migrate app caddy; do
        cid="$(compose ps -a -q "$service" 2>/dev/null | head -n 1 || true)"
        if [[ -z "$cid" ]]; then
            info "  ${service}: не найден"
            continue
        fi
        state_name="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || true)"
        health_name="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || true)"
        exit_code="$(docker inspect -f '{{.State.ExitCode}}' "$cid" 2>/dev/null || true)"
        if [[ "$state_name" == "exited" ]]; then
            info "  ${service}: exited (код ${exit_code})"
        elif [[ "$health_name" != "none" ]]; then
            info "  ${service}: ${state_name:-unknown}, health=${health_name}"
        else
            info "  ${service}: ${state_name:-unknown}"
        fi
    done
else
    info "Контейнеры: Docker или конфигурация недоступны."
fi

if [[ "$docker_ok" -eq 1 && "$status_config_ok" -eq 1 ]]; then
    postgres_cid="$(compose ps -q postgres 2>/dev/null | head -n 1 || true)"
    if [[ -n "$postgres_cid" && "$(docker inspect -f '{{.State.Status}}' "$postgres_cid" 2>/dev/null || true)" == "running" ]]; then
        revision="$(db_revision 2>/dev/null || true)"
        if [[ -n "$revision" ]]; then
            info "PostgreSQL: доступен; ревизия Alembic: ${revision}"
        else
            info "PostgreSQL: контейнер запущен, ревизия Alembic недоступна"
        fi
    else
        info "PostgreSQL: контейнер не запущен или недоступен"
    fi
else
    info "PostgreSQL: состояние недоступно."
fi

if [[ "$status_config_ok" -eq 1 ]] && command -v curl >/dev/null 2>&1 && [[ -n "${PUBLIC_URL:-}" ]]; then
    health_code="$(public_http_code /health)"
    ready_code="$(public_http_code /ready)"
    info "/health: HTTP ${health_code:-нет ответа}"
    info "/ready: HTTP ${ready_code:-нет ответа}"
    if [[ "$health_code" == "200" && "$ready_code" == "200" ]]; then
        info "HTTPS ${PUBLIC_URL}: доступен (сертификат проверен)"
    else
        info "HTTPS ${PUBLIC_URL}: проверка не прошла"
    fi
else
    info "/health и /ready: проверка недоступна без конфигурации/curl."
fi

info "Диск:"
for path in "$APP_DIR" "$BRIGHTTODO_STATE_DIR" "$BRIGHTTODO_BACKUP_DIR"; do
    if [[ -d "$path" ]]; then
        disk_info="$(df -Pk "$path" 2>/dev/null | awk 'NR==2 {avail=$4/1024; used=$5; printf "%.0f МиБ свободно, использовано %s", avail, used}')"
        info "  ${path}: ${disk_info:-недоступно}"
    else
        info "  ${path}: каталог не найден"
    fi
done

if [[ -r /proc/meminfo ]]; then
    mem_info="$(awk '/^MemTotal:/ {total=$2} /^MemAvailable:/ {avail=$2; found=1} END {if (found) printf "всего %.0f МиБ, доступно %.0f МиБ", total/1024, avail/1024; else printf "всего %.0f МиБ", total/1024}' /proc/meminfo)"
    info "Память: ${mem_info:-недоступно}"
else
    info "Память: сведения недоступны."
fi

if [[ "$state_ok" -eq 1 ]]; then
    backup_name="$(state_get LAST_BACKUP_FILE)"
    backup_at="$(state_get LAST_BACKUP_AT)"
    if [[ -n "$backup_name" || -n "$backup_at" ]]; then
        if [[ -n "$backup_name" && -f "${BRIGHTTODO_BACKUP_DIR}/${backup_name}" ]]; then
            info "Последняя успешная резервная копия: ${backup_at:-время неизвестно}, ${backup_name} (файл найден)"
        else
            info "Последняя успешная резервная копия: ${backup_at:-время неизвестно}, ${backup_name:-файл не записан} (файл не найден)"
        fi
    else
        info "Последняя успешная резервная копия: сведений нет"
    fi
else
    info "Последняя успешная резервная копия: сведений нет"
fi

if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    timer_active="$(systemctl is-active brighttodo-backup.timer 2>/dev/null || true)"
    timer_enabled="$(systemctl is-enabled brighttodo-backup.timer 2>/dev/null || true)"
    if [[ -n "$timer_active" || -n "$timer_enabled" ]]; then
        info "Backup timer: active=${timer_active:-unknown}, enabled=${timer_enabled:-unknown}"
    else
        info "Backup timer: не установлен или недоступен"
    fi
else
    info "Backup timer: systemd в этом окружении недоступен (unit не проверялся)."
fi

exit 0
