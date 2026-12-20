#!/usr/bin/env bash
# shellcheck shell=bash
# Общие функции deployment-скриптов BrightToDo.
# Файл подключается через source; env-файл читается как данные и никогда не выполняется как shell.

umask 077

COMMON_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${BRIGHTTODO_APP_DIR:-$(cd "${COMMON_SCRIPT_DIR}/../.." && pwd)}"
CONFIG_DIR="${BRIGHTTODO_CONFIG_DIR:-/opt/brighttodo/config}"
ENV_FILE="${BRIGHTTODO_ENV_FILE:-${CONFIG_DIR}/.env.production}"
BRIGHTTODO_BACKUP_DIR="${BRIGHTTODO_BACKUP_DIR:-}"
BRIGHTTODO_STATE_DIR="${BRIGHTTODO_STATE_DIR:-}"
COMPOSE_PROJECT="${BRIGHTTODO_COMPOSE_PROJECT:-}"
STATE_FILE=""
DEPLOY_LOCK_FILE=""
BACKUP_LOCK_FILE=""
PUBLIC_URL=""
POSTGRES_IMAGE="postgres:17.12-alpine"
LAST_BACKUP_FILE_RESULT=""
LAST_BACKUP_AT_RESULT=""

declare -A ENV_VALUES=()
declare -A STATE_VALUES=()
STATE_KEYS=(
    STATE_VERSION
    COMPOSE_PROJECT
    INSTALLED
    CURRENT_SHA
    PREVIOUS_SHA
    CURRENT_IMAGE
    PREVIOUS_IMAGE
    CURRENT_SCHEMA_REV
    PREVIOUS_SCHEMA_REV
    INSTALLED_AT
    UPDATED_AT
    LAST_UPDATE_RESULT
    LAST_UPDATE_SHA
    LAST_UPDATE_AT
    LAST_BACKUP_FILE
    LAST_BACKUP_AT
    LAST_ROLLBACK_FROM_SHA
    LAST_ROLLBACK_AT
    LAST_ROLLBACK_RESULT
)

info() {
    printf '%s\n' "$*"
}

error() {
    printf 'Ошибка: %s\n' "$*" >&2
}

die() {
    error "$*"
    exit 1
}

now_utc() {
    date -u +%Y-%m-%dT%H:%M:%SZ
}

service_user_name() {
    if [[ -n "${BRIGHTTODO_SERVICE_USER:-}" ]]; then
        printf '%s' "$BRIGHTTODO_SERVICE_USER"
    else
        id -un
    fi
}

require_service_user() {
    local current_uid current_name expected_name recommended_user
    current_uid="$(id -u)"
    current_name="$(id -un)"
    expected_name="$(service_user_name)"
    if [[ "$current_uid" == "0" ]]; then
        recommended_user="${BRIGHTTODO_SERVICE_USER:-brighttodo}"
        die "скрипты обслуживания BrightToDo не запускаются от root. Запустите от пользователя обслуживания: sudo -iu ${recommended_user}."
    fi
    if [[ -n "${BRIGHTTODO_SERVICE_USER:-}" ]]; then
        if ! id -u "$expected_name" >/dev/null 2>&1; then
            die "пользователь обслуживания из BRIGHTTODO_SERVICE_USER не найден: ${expected_name}."
        fi
        if [[ "$current_name" != "$expected_name" ]]; then
            die "скрипт должен выполняться от пользователя обслуживания ${expected_name}, а запущен от ${current_name}. Используйте: sudo -iu ${expected_name}."
        fi
    fi
}

check_path_owner() {
    local path="$1"
    local label="$2"
    local current_uid owner_uid owner_name current_name
    current_uid="$(id -u)"
    current_name="$(id -un)"
    owner_uid="$(stat -c '%u' "$path" 2>/dev/null || true)"
    if [[ ! "$owner_uid" =~ ^[0-9]+$ ]]; then
        die "не удалось определить владельца ${label}: ${path}."
    fi
    if [[ "$owner_uid" != "$current_uid" ]]; then
        owner_name="$(stat -c '%U' "$path" 2>/dev/null || true)"
        if [[ -z "$owner_name" || "$owner_name" == "UNKNOWN" ]]; then
            owner_name="$owner_uid"
        fi
        die "${label} принадлежит пользователю ${owner_name}, а скрипт запущен от ${current_name}. Запустите обслуживание от ${owner_name}: sudo -iu ${owner_name}. Скрипты не меняют владельца и не выполняют рекурсивный chown."
    fi
}

require_cmd() {
    local name="$1"
    local hint="${2:-}"
    if ! command -v "$name" >/dev/null 2>&1; then
        if [[ -n "$hint" ]]; then
            die "не найдена утилита ${name}. ${hint}"
        fi
        die "не найдена обязательная утилита ${name}."
    fi
}

trim_value() {
    local value="$1"
    value="${value#"${value%%[![:space:]]*}"}"
    value="${value%"${value##*[![:space:]]}"}"
    printf '%s' "$value"
}

parse_env_file() {
    local file="$1"
    ENV_VALUES=()
    [[ -f "$file" ]] || die "не найден файл production-конфигурации: $file"
    [[ -r "$file" ]] || die "файл production-конфигурации недоступен для чтения: $file"
    local line key value lineno=0
    while IFS= read -r line || [[ -n "$line" ]]; do
        lineno=$((lineno + 1))
        line="${line%$'\r'}"
        if [[ -z "${line//[[:space:]]/}" ]]; then
            continue
        fi
        if [[ "$line" =~ ^[[:space:]]*# ]]; then
            continue
        fi
        if [[ "$line" != *=* ]]; then
            die "строка ${lineno} в ${file} не содержит '='; ожидается KEY=VALUE."
        fi
        key="${line%%=*}"
        value="${line#*=}"
        key="$(trim_value "$key")"
        if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            die "недопустимое имя переменной в ${file}, строка ${lineno}."
        fi
        if [[ -n "${ENV_VALUES[$key]+x}" ]]; then
            die "переменная ${key} задана в ${file} дважды."
        fi
        ENV_VALUES["$key"]="$value"
    done < "$file"
}

env_get() {
    local key="$1"
    local default_value="${2:-}"
    if [[ -n "${ENV_VALUES[$key]+x}" ]]; then
        printf '%s' "${ENV_VALUES[$key]}"
    else
        printf '%s' "$default_value"
    fi
}

require_env() {
    local key="$1"
    if [[ -z "${ENV_VALUES[$key]+x}" || -z "${ENV_VALUES[$key]}" ]]; then
        die "не задана обязательная переменная ${key} в ${ENV_FILE}."
    fi
}

validate_env_security() {
    local key value
    for key in APP_ENV APP_DEBUG SESSION_COOKIE_SECURE DOMAIN ACME_EMAIL POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD CSRF_SECRET ALLOWED_ORIGINS FORWARDED_ALLOW_IPS; do
        require_env "$key"
    done

    [[ "$(env_get APP_ENV)" == "production" ]] || die "APP_ENV должен быть production."
    [[ "$(env_get APP_DEBUG)" == "false" ]] || die "APP_DEBUG должен быть false."
    [[ "$(env_get SESSION_COOKIE_SECURE)" == "true" ]] || die "SESSION_COOKIE_SECURE должен быть true."

    value="$(env_get DOMAIN)"
    if [[ ! "$value" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; then
        die "DOMAIN должен содержать только имя хоста без схемы, порта и пути."
    fi
    if [[ "$value" == "example.com" || "$value" == "localhost.example" ]]; then
        die "DOMAIN содержит пример-заглушку; укажите реальный домен."
    fi

    value="$(env_get ACME_EMAIL)"
    if [[ ! "$value" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]]; then
        die "ACME_EMAIL должен быть корректным email."
    fi
    if [[ "$value" == "admin@example.com" ]]; then
        die "ACME_EMAIL содержит пример-заглушку; укажите реальный ящик."
    fi

    value="$(env_get POSTGRES_DB)"
    [[ "$value" =~ ^[A-Za-z0-9_]+$ ]] || die "POSTGRES_DB должен содержать только латинские буквы, цифры и подчёркивание."
    [[ "$value" != "postgres" && "$value" != "template0" && "$value" != "template1" ]] || die "POSTGRES_DB не может быть системной базой."

    value="$(env_get POSTGRES_USER)"
    [[ "$value" =~ ^[A-Za-z0-9_]+$ ]] || die "POSTGRES_USER должен содержать только латинские буквы, цифры и подчёркивание."

    value="$(env_get POSTGRES_PASSWORD)"
    if [[ "${#value}" -lt 16 ]]; then
        die "POSTGRES_PASSWORD слишком короткий: требуется не менее 16 URL-безопасных символов."
    fi
    if [[ ! "$value" =~ ^[A-Za-z0-9._~-]+$ ]]; then
        die "POSTGRES_PASSWORD должен содержать только URL-безопасные символы (A-Z a-z 0-9 . _ ~ -), иначе DATABASE_URL будет некорректным."
    fi

    value="$(env_get CSRF_SECRET)"
    if [[ "${#value}" -lt 32 ]]; then
        die "CSRF_SECRET должен быть не короче 32 символов."
    fi
    if [[ "$value" =~ [[:space:]] ]]; then
        die "CSRF_SECRET не должен содержать пробелы и переводы строк."
    fi

    value="$(env_get ALLOWED_ORIGINS)"
    local origin expected_origin origin_ok=0
    expected_origin="https://$(env_get DOMAIN)"
    local -a origins=()
    IFS=',' read -r -a origins <<< "$value"
    for origin in "${origins[@]}"; do
        origin="$(trim_value "$origin")"
        if [[ ! "$origin" =~ ^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]]; then
            die "ALLOWED_ORIGINS должен содержать HTTPS-origin(ы) через запятую без путей и шаблонов."
        fi
        if [[ "$origin" == "$expected_origin" ]]; then
            origin_ok=1
        fi
    done
    if [[ "$origin_ok" -ne 1 ]]; then
        die "ALLOWED_ORIGINS должен содержать публичный origin https://${DOMAIN}."
    fi

    value="$(env_get FORWARDED_ALLOW_IPS)"
    if [[ "$value" == "*" || "$value" == *"*"* || "$value" == *"0.0.0.0/0"* ]]; then
        die "FORWARDED_ALLOW_IPS не должен разрешать произвольные адреса; укажите адрес Caddy 172.30.0.10."
    fi
    local -a ips=()
    local ip
    IFS=',' read -r -a ips <<< "$value"
    for ip in "${ips[@]}"; do
        ip="$(trim_value "$ip")"
        if [[ ! "$ip" =~ ^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$ ]]; then
            die "FORWARDED_ALLOW_IPS содержит некорректный адрес или сеть."
        fi
    done
}

load_config() {
    require_service_user
    parse_env_file "$ENV_FILE"
    if [[ -z "$COMPOSE_PROJECT" ]]; then
        COMPOSE_PROJECT="$(env_get BRIGHTTODO_COMPOSE_PROJECT "brighttodo-prod")"
    fi
    if [[ ! "$COMPOSE_PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
        die "Имя Compose-проекта должно содержать строчные латинские буквы, цифры, дефис или подчёркивание."
    fi
    if [[ -z "$BRIGHTTODO_BACKUP_DIR" ]]; then
        BRIGHTTODO_BACKUP_DIR="$(env_get BRIGHTTODO_BACKUP_DIR "/opt/brighttodo/backups")"
    fi
    if [[ -z "$BRIGHTTODO_STATE_DIR" ]]; then
        BRIGHTTODO_STATE_DIR="$(env_get BRIGHTTODO_STATE_DIR "/opt/brighttodo/state")"
    fi
    STATE_FILE="${BRIGHTTODO_STATE_DIR}/deployment.state"
    DEPLOY_LOCK_FILE="${BRIGHTTODO_STATE_DIR}/deploy.lock"
    BACKUP_LOCK_FILE="${BRIGHTTODO_STATE_DIR}/backup.lock"
    PUBLIC_URL="${BRIGHTTODO_PUBLIC_URL:-https://$(env_get DOMAIN)}"
    export BRIGHTTODO_APP_DIR="$APP_DIR"
    export BRIGHTTODO_CONFIG_DIR="$CONFIG_DIR"
    export BRIGHTTODO_ENV_FILE="$ENV_FILE"
    export BRIGHTTODO_BACKUP_DIR
    export BRIGHTTODO_STATE_DIR
    export BRIGHTTODO_COMPOSE_PROJECT="$COMPOSE_PROJECT"
}

check_env_file_permissions() {
    [[ -f "$ENV_FILE" && -r "$ENV_FILE" ]] || die "файл production-конфигурации недоступен: $ENV_FILE"
    check_path_owner "$ENV_FILE" "Файл production-конфигурации"
    local mode
    mode="$(stat -c '%a' "$ENV_FILE")"
    if (( 8#$mode & 8#077 )); then
        die "права файла ${ENV_FILE} должны исключать доступ группы и других пользователей (chmod 600)."
    fi
}

check_private_directory() {
    local path="$1"
    local label="$2"
    local require_write="${3:-1}"
    [[ -d "$path" ]] || die "каталог ${label} не найден: ${path}."
    check_path_owner "$path" "Каталог ${label}"
    if [[ ! -r "$path" || ! -x "$path" ]]; then
        die "каталог ${label} недоступен для чтения или перехода: ${path}. Проверьте права и владельца; запускайте от $(id -un) и не используйте root."
    fi
    if [[ "$require_write" == "1" && ! -w "$path" ]]; then
        die "каталог ${label} недоступен для записи: ${path}. Проверьте права и владельца; запускайте от $(id -un). Скрипты не меняют владельца и не выполняют рекурсивный chown."
    fi
    local mode
    mode="$(stat -c '%a' "$path")"
    if (( 8#$mode & 8#022 )); then
        die "каталог ${label} доступен для записи группе или другим пользователям; установите chmod 700: ${path}."
    fi
}

check_runtime_state_paths() {
    local path label
    for spec in \
        "${STATE_FILE}|Файл состояния deployment" \
        "${DEPLOY_LOCK_FILE}|Lock-файл deployment" \
        "${BACKUP_LOCK_FILE}|Lock-файл резервной копии"; do
        IFS='|' read -r path label <<< "$spec"
        if [[ -e "$path" ]]; then
            [[ -f "$path" ]] || die "${label} должен быть обычным файлом: ${path}."
            check_path_owner "$path" "$label"
            if [[ ! -r "$path" || ! -w "$path" ]]; then
                die "${label} недоступен для чтения или записи: ${path}. Проверьте владельца и права; запускайте от $(id -un) без root."
            fi
            local lock_mode
            lock_mode="$(stat -c '%a' "$path")"
            if (( 8#$lock_mode & 8#022 )); then
                die "права ${label} должны исключать запись группой и другими пользователями (chmod 600): ${path}."
            fi
        fi
    done
}

require_runtime_layout() {
    require_service_user
    [[ -d "$CONFIG_DIR" ]] || die "каталог конфигурации не найден: ${CONFIG_DIR}."
    check_private_directory "$CONFIG_DIR" "конфигурации" 0
    [[ -f "$ENV_FILE" ]] || die "не найден файл production-конфигурации: ${ENV_FILE}."
    check_env_file_permissions
    check_private_directory "$BRIGHTTODO_BACKUP_DIR" "резервных копий" 1
    check_private_directory "$BRIGHTTODO_STATE_DIR" "состояния deployment" 1
    check_runtime_state_paths
}

check_utilities() {
    local cmd
    for cmd in docker git flock curl ss stat df python3 awk sed grep find tr id uname mktemp; do
        require_cmd "$cmd"
    done
}

check_architecture() {
    local arch
    arch="$(uname -m)"
    if [[ "$arch" != "x86_64" ]]; then
        die "поддерживается архитектура x86_64, обнаружена ${arch}."
    fi
}

check_docker_daemon() {
    require_cmd docker "Установите Docker Engine."
    docker info >/dev/null 2>&1 || die "Docker daemon недоступен. Проверьте службу docker и права пользователя (группа docker)."
    require_cmd flock
}

check_compose_plugin() {
    if ! docker compose version --short >/dev/null 2>&1; then
        die "плагин Docker Compose v2 не найден (команда docker compose)."
    fi
    local version major
    version="$(docker compose version --short 2>/dev/null || true)"
    major="${version%%.*}"
    if [[ ! "$major" =~ ^[0-9]+$ ]] || [[ "$major" -lt 2 ]]; then
        die "требуется Docker Compose v2 или новее, обнаружена версия ${version:-неизвестно}."
    fi
}

check_disk_space() {
    local path="$1"
    local min_mb="$2"
    local label="$3"
    local available_kb available_mb
    available_kb="$(df -Pk "$path" | awk 'NR==2 {print $4}')"
    if [[ ! "$available_kb" =~ ^[0-9]+$ ]]; then
        die "не удалось определить свободное место для ${label} (${path})."
    fi
    available_mb=$((available_kb / 1024))
    if [[ "$available_mb" -lt "$min_mb" ]]; then
        die "недостаточно свободного места для ${label} (${path}): доступно ${available_mb} МиБ, требуется не менее ${min_mb} МиБ."
    fi
}

check_memory() {
    local min_mb="${BRIGHTTODO_MIN_MEMORY_MB:-512}"
    local available_kb
    available_kb="$(awk '/^MemAvailable:/ {print $2; exit}' /proc/meminfo 2>/dev/null || true)"
    if [[ -z "$available_kb" ]]; then
        available_kb="$(awk '/^MemFree:/ {print $2; exit}' /proc/meminfo 2>/dev/null || true)"
    fi
    if [[ ! "$available_kb" =~ ^[0-9]+$ ]]; then
        die "не удалось определить доступную память."
    fi
    if [[ $((available_kb / 1024)) -lt "$min_mb" ]]; then
        die "недостаточно доступной памяти: доступно $((available_kb / 1024)) МиБ, требуется не менее ${min_mb} МиБ."
    fi
}

compose() {
    docker compose \
        --project-directory "$APP_DIR" \
        --env-file "$ENV_FILE" \
        -f "${APP_DIR}/compose.prod.yaml" \
        -p "$COMPOSE_PROJECT" \
        "$@"
}

compose_image() {
    local image="$1"
    shift
    APP_IMAGE="$image" docker compose \
        --project-directory "$APP_DIR" \
        --env-file "$ENV_FILE" \
        -f "${APP_DIR}/compose.prod.yaml" \
        -p "$COMPOSE_PROJECT" \
        "$@"
}

check_compose_configuration() {
    if ! compose config --quiet >/dev/null 2>&1; then
        die "production-конфигурация Compose некорректна или не содержит обязательных переменных; исправьте ${ENV_FILE} (содержимое не выводится)."
    fi
    local services
    services="$(compose config --services 2>/dev/null || true)"
    local expected
    for expected in postgres migrate app caddy; do
        if ! printf '%s\n' "$services" | grep -qx "$expected"; then
            die "в compose.prod.yaml отсутствует ожидаемый сервис ${expected}."
        fi
    done
}

check_ports() {
    local allow_own="$1"
    if [[ "$allow_own" == "1" ]] && own_caddy_running; then
        return 0
    fi
    local port
    for port in 80 443; do
        if [[ -n "$(docker ps --filter "publish=${port}" -q 2>/dev/null || true)" ]]; then
            die "порт ${port}/tcp уже опубликован другим работающим контейнером. Остановите посторонний контейнер вручную; скрипт его не изменяет."
        fi
        if ss -H -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]${port}$"; then
            die "порт ${port}/tcp уже занят процессом на хосте. Остановите посторонний процесс вручную; скрипт его не изменяет."
        fi
    done
    if ss -H -lun 2>/dev/null | awk '{print $4}' | grep -Eq '[:.]443$'; then
        die "порт 443/udp уже занят процессом на хосте. Остановите посторонний процесс вручную."
    fi
}

own_caddy_running() {
    local cid
    cid="$(compose ps -q caddy 2>/dev/null || true)"
    [[ -n "$cid" ]] || return 1
    [[ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null || true)" == "true" ]]
}

check_docker_subnets() {
    local tmp
    tmp="$(mktemp)"
    local ids
    ids="$(docker network ls -q 2>/dev/null || true)"
    if [[ -z "$ids" ]]; then
        rm -f -- "$tmp"
        return 0
    fi
    # shellcheck disable=SC2086
    if ! docker network inspect $ids >"$tmp" 2>/dev/null; then
        rm -f -- "$tmp"
        die "не удалось проверить существующие Docker-сети."
    fi
    if ! python3 - "$COMPOSE_PROJECT" "$tmp" <<'PY'
import ipaddress
import json
import sys

project, path = sys.argv[1], sys.argv[2]
targets = (ipaddress.ip_network("172.30.0.0/24"), ipaddress.ip_network("172.31.0.0/24"))
conflicts = []
with open(path, encoding="utf-8") as handle:
    networks = json.load(handle)
for network in networks:
    name = network.get("Name", "")
    labels = network.get("Labels") or {}
    if name in (f"{project}_proxy", f"{project}_backend"):
        continue
    if labels.get("com.docker.compose.project") == project:
        continue
    for config in (network.get("IPAM") or {}).get("Config") or []:
        subnet = config.get("Subnet")
        if not subnet:
            continue
        try:
            candidate = ipaddress.ip_network(subnet, strict=False)
        except ValueError:
            continue
        for target in targets:
            if candidate.version == target.version and candidate.overlaps(target):
                conflicts.append(f"{name} ({candidate})")
if conflicts:
    print(
        "Конфликт Docker-подсетей: " + ", ".join(conflicts)
        + ". Освободите сеть или измените подсети compose.prod.yaml и FORWARDED_ALLOW_IPS вручную.",
        file=sys.stderr,
    )
    sys.exit(1)
PY
    then
        rm -f -- "$tmp"
        die "обнаружен конфликт Docker-подсетей с сетями BrightToDo 172.30.0.0/24 или 172.31.0.0/24. Скрипт не изменяет существующие сети."
    fi
    rm -f -- "$tmp"
}

parse_state_file() {
    local file="$1"
    STATE_VALUES=()
    local key
    for key in "${STATE_KEYS[@]}"; do
        STATE_VALUES["$key"]=""
    done
    [[ -f "$file" ]] || return 1
    local line lineno=0
    while IFS= read -r line || [[ -n "$line" ]]; do
        lineno=$((lineno + 1))
        line="${line%$'\r'}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        if [[ "$line" != *=* ]]; then
            error "повреждён файл состояния ${file}: строка ${lineno} не содержит '='."
            return 1
        fi
        key="${line%%=*}"
        if [[ " ${STATE_KEYS[*]} " != *" ${key} "* ]]; then
            continue
        fi
        STATE_VALUES["$key"]="${line#*=}"
    done < "$file"
    return 0
}

state_exists() {
    [[ -f "$STATE_FILE" ]]
}

state_load() {
    state_exists || return 1
    parse_state_file "$STATE_FILE" || return 1
    return 0
}

state_get() {
    local key="$1"
    printf '%s' "${STATE_VALUES[$key]:-}"
}

state_set() {
    local key="$1"
    local value="$2"
    STATE_VALUES["$key"]="$value"
}

state_save() {
    [[ -d "$BRIGHTTODO_STATE_DIR" ]] || die "каталог состояния deployment не найден: ${BRIGHTTODO_STATE_DIR}."
    local tmp
    tmp="$(mktemp "${BRIGHTTODO_STATE_DIR}/.deployment.state.XXXXXX")"
    chmod 600 "$tmp"
    local key value content=""
    for key in "${STATE_KEYS[@]}"; do
        value="${STATE_VALUES[$key]:-}"
        if [[ "$value" == *$'\n'* || "$value" == *$'\r'* ]]; then
            rm -f -- "$tmp"
            die "недопустимое значение поля состояния ${key}."
        fi
        content+="${key}=${value}"$'\n'
    done
    printf '%s' "$content" >"$tmp"
    mv -f -- "$tmp" "$STATE_FILE"
    chmod 600 "$STATE_FILE"
}

state_init_empty() {
    STATE_VALUES=()
    local key
    for key in "${STATE_KEYS[@]}"; do
        STATE_VALUES["$key"]=""
    done
    state_set STATE_VERSION 1
    state_set INSTALLED no
}

state_require_installed() {
    state_load || die "файл состояния deployment не найден: ${STATE_FILE}. Сначала выполните deploy.sh."
    [[ "$(state_get INSTALLED)" == "yes" ]] || die "приложение ещё не установлено успешно; выполните deploy.sh."
    [[ "$(state_get COMPOSE_PROJECT)" == "$COMPOSE_PROJECT" ]] || die "имя Compose-проекта в состоянии не совпадает с конфигурацией; не запускаю новую базу с тем же/другим проектом. Восстановите прежнее BRIGHTTODO_COMPOSE_PROJECT."
}

existing_project_resources() {
    local containers volumes
    containers="$(docker ps -a --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" -q 2>/dev/null || true)"
    if [[ -n "$containers" ]]; then
        return 0
    fi
    volumes="$(docker volume ls --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" -q 2>/dev/null || true)"
    if [[ -n "$volumes" ]]; then
        return 0
    fi
    if docker volume inspect "${COMPOSE_PROJECT}_postgres_data" >/dev/null 2>&1; then
        return 0
    fi
    return 1
}

container_state() {
    local service="$1"
    local cid
    cid="$(compose ps -a -q "$service" 2>/dev/null || true)"
    if [[ -z "$cid" ]]; then
        printf 'absent'
        return 0
    fi
    local state health
    state="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || true)"
    health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || true)"
    printf '%s/%s' "${state:-unknown}" "${health:-none}"
}

wait_service_healthy() {
    local service="$1"
    local timeout="${2:-120}"
    local deadline cid state health
    deadline=$(($(date +%s) + timeout))
    while true; do
        cid="$(compose ps -q "$service" 2>/dev/null || true)"
        if [[ -n "$cid" ]]; then
            state="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || true)"
            health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || true)"
            if [[ "$state" == "running" && "$health" == "healthy" ]]; then
                return 0
            fi
            if [[ "$state" == "exited" || "$state" == "dead" ]]; then
                error "контейнер ${service} остановился (${state}); проверьте безопасные логи: ./scripts/deploy/status.sh и docker compose логи."
                return 1
            fi
        fi
        if [[ "$(date +%s)" -ge "$deadline" ]]; then
            error "сервис ${service} не стал healthy за ${timeout} с."
            return 1
        fi
        sleep 2
    done
}

wait_service_running() {
    local service="$1"
    local timeout="${2:-60}"
    local deadline cid state
    deadline=$(($(date +%s) + timeout))
    while true; do
        cid="$(compose ps -q "$service" 2>/dev/null || true)"
        if [[ -n "$cid" ]]; then
            state="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || true)"
            if [[ "$state" == "running" ]]; then
                return 0
            fi
        fi
        if [[ "$(date +%s)" -ge "$deadline" ]]; then
            error "сервис ${service} не запустился за ${timeout} с."
            return 1
        fi
        sleep 2
    done
}

wait_migrate_success() {
    local timeout="${1:-90}"
    local deadline cid state exit_code
    deadline=$(($(date +%s) + timeout))
    while true; do
        cid="$(compose ps -a -q migrate 2>/dev/null || true)"
        if [[ -n "$cid" ]]; then
            state="$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || true)"
            if [[ "$state" == "exited" ]]; then
                exit_code="$(docker inspect -f '{{.State.ExitCode}}' "$cid" 2>/dev/null || true)"
                if [[ "$exit_code" == "0" ]]; then
                    return 0
                fi
                error "миграция Alembic завершилась с кодом ${exit_code}; приложение не запускалось."
                return 1
            fi
        fi
        if [[ "$(date +%s)" -ge "$deadline" ]]; then
            error "сервис migrate не завершился за ${timeout} с."
            return 1
        fi
        sleep 2
    done
}

psql_query() {
    local query="$1"
    compose exec -T postgres psql --no-psqlrc -v ON_ERROR_STOP=1 \
        -U "$(env_get POSTGRES_USER)" -d "$(env_get POSTGRES_DB)" -tAc "$query"
}

db_revision() {
    local revision
    revision="$(psql_query "SELECT version_num FROM alembic_version LIMIT 1" 2>/dev/null | tr -d '[:space:]' || true)"
    [[ "$revision" =~ ^[A-Za-z0-9_]+$ ]] || return 1
    printf '%s' "$revision"
}

ensure_local_ca_if_configured() {
    local ca_file="${BRIGHTTODO_CA_FILE:-}"
    [[ -n "$ca_file" ]] || return 0
    if [[ -s "$ca_file" ]]; then
        return 0
    fi
    local attempt=1 tmp
    while [[ "$attempt" -le 30 ]]; do
        if compose exec -T caddy test -f /data/caddy/pki/authorities/local/root.crt >/dev/null 2>&1; then
            mkdir -p "$(dirname "$ca_file")"
            tmp="$(mktemp "$(dirname "$ca_file")/caddy-ca.XXXXXX")"
            if compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt >"$tmp" 2>/dev/null && [[ -s "$tmp" ]]; then
                chmod 644 "$tmp"
                mv -f -- "$tmp" "$ca_file"
                return 0
            fi
            rm -f -- "$tmp"
        fi
        attempt=$((attempt + 1))
        sleep 1
    done
    error "не удалось получить локальный CA Caddy в ${ca_file}."
    return 1
}

public_http_code() {
    local path="$1"
    local -a args=(-sS --max-time 10 --connect-timeout 5 -o /dev/null -w '%{http_code}')
    if [[ -n "${BRIGHTTODO_CA_FILE:-}" ]]; then
        args+=(--cacert "$BRIGHTTODO_CA_FILE")
    fi
    curl "${args[@]}" "${PUBLIC_URL}${path}" 2>/dev/null || true
}

wait_public_ready() {
    local timeout="${1:-120}"
    local deadline code_health code_ready
    if ! ensure_local_ca_if_configured; then
        return 1
    fi
    deadline=$(($(date +%s) + timeout))
    while true; do
        code_health="$(public_http_code /health)"
        code_ready="$(public_http_code /ready)"
        if [[ "$code_health" == "200" && "$code_ready" == "200" ]]; then
            return 0
        fi
        if [[ "$(date +%s)" -ge "$deadline" ]]; then
            error "публичные проверки https://${DOMAIN}/health (${code_health:-нет ответа}) и /ready (${code_ready:-нет ответа}) не прошли за ${timeout} с."
            return 1
        fi
        sleep 2
    done
}

require_clean_worktree() {
    local status
    status="$(git -C "$APP_DIR" status --porcelain 2>/dev/null || true)"
    if [[ -n "$status" ]]; then
        die "рабочее дерево ${APP_DIR} содержит незакоммиченные изменения; обновление и запуск выполняются только из чистой версии."
    fi
}

git_head() {
    local sha
    sha="$(git -C "$APP_DIR" rev-parse --verify HEAD 2>/dev/null || true)"
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "не удалось определить полный SHA текущего коммита в ${APP_DIR}."
    printf '%s' "$sha"
}

validate_full_sha() {
    local sha="${1:-}"
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "укажите полный 40-символьный SHA коммита (только строчные hex-символы)."
}

acquire_deploy_lock() {
    [[ -d "$BRIGHTTODO_STATE_DIR" ]] || die "каталог состояния deployment не найден: ${BRIGHTTODO_STATE_DIR}."
    exec 9>"$DEPLOY_LOCK_FILE"
    if ! flock -n 9; then
        die "уже выполняется другой deployment/update/rollback (блокировка ${DEPLOY_LOCK_FILE} занята). Повторите позже."
    fi
}

acquire_backup_locks_for_manual() {
    [[ -d "$BRIGHTTODO_STATE_DIR" ]] || die "каталог состояния deployment не найден: ${BRIGHTTODO_STATE_DIR}."
    exec 8>"$BACKUP_LOCK_FILE"
    if ! flock -n 8; then
        die "уже выполняется другая резервная копия; повторите позже."
    fi
    exec 7>"$DEPLOY_LOCK_FILE"
    if ! flock -n -s 7; then
        die "выполняется обновление или откат приложения; резервная копия отложена. Повторите после завершения deployment."
    fi
}

acquire_backup_lock_for_update() {
    [[ -d "$BRIGHTTODO_STATE_DIR" ]] || die "каталог состояния deployment не найден: ${BRIGHTTODO_STATE_DIR}."
    exec 8>"$BACKUP_LOCK_FILE"
    if ! flock -n 8; then
        die "уже выполняется плановая или ручная резервная копия; обновление остановлено до её завершения."
    fi
}

try_acquire_backup_lock_for_update() {
    [[ -d "$BRIGHTTODO_STATE_DIR" ]] || return 1
    exec 8>"$BACKUP_LOCK_FILE"
    flock -n 8
}

acquire_shared_deploy_lock_for_restore() {
    [[ -d "$BRIGHTTODO_STATE_DIR" ]] || die "каталог состояния deployment не найден: ${BRIGHTTODO_STATE_DIR}."
    exec 7>"$DEPLOY_LOCK_FILE"
    if ! flock -n -s 7; then
        die "выполняется обновление или откат приложения; восстановление в отдельную БД отложено."
    fi
}

backup_retention_value() {
    local explicit="${1:-}"
    if [[ -n "$explicit" ]]; then
        printf '%s' "$explicit"
        return 0
    fi
    if [[ -n "${BACKUP_RETENTION_DAYS:-}" ]]; then
        printf '%s' "$BACKUP_RETENTION_DAYS"
        return 0
    fi
    local from_config
    from_config="$(env_get BACKUP_RETENTION_DAYS 14)"
    printf '%s' "$from_config"
}

validate_retention_days() {
    local value="$1"
    if [[ ! "$value" =~ ^[0-9]+$ ]]; then
        die "срок хранения резервных копий должен быть неотрицательным целым числом."
    fi
}

run_backup_operation() {
    local retention="$1"
    validate_retention_days "$retention"
    require_env POSTGRES_DB
    require_env POSTGRES_USER
    require_env POSTGRES_PASSWORD
    local postgres_cid
    postgres_cid="$(compose ps -q postgres 2>/dev/null || true)"
    [[ -n "$postgres_cid" ]] || die "контейнер postgres не найден; резервная копия невозможна."
    [[ "$(docker inspect -f '{{.State.Status}}' "$postgres_cid" 2>/dev/null || true)" == "running" ]] || die "PostgreSQL не запущен; резервная копия невозможна."

    local output backup_name backup_path mode backup_uid backup_gid
    if ! output="$(docker run --rm --user "$(id -u):$(id -g)" \
        --network "${COMPOSE_PROJECT}_backend" \
        --env-file "$ENV_FILE" \
        -e POSTGRES_HOST=postgres -e POSTGRES_PORT=5432 \
        -e BACKUP_DIR=/backups -e BACKUP_RETENTION_DAYS="$retention" \
        -v "${APP_DIR}/scripts/backup:/scripts:ro" \
        -v "${BRIGHTTODO_BACKUP_DIR}:/backups" \
        --entrypoint sh "$POSTGRES_IMAGE" /scripts/backup.sh 2>&1)"; then
        error "резервное копирование завершилось с ошибкой. Старые копии не удалялись."
        return 1
    fi
    backup_name="$(printf '%s\n' "$output" | sed -n 's#^Создана резервная копия: /backups/##p' | tail -n 1)"
    if [[ ! "$backup_name" =~ ^[A-Za-z0-9_.-]+$ ]]; then
        error "не удалось определить имя созданной резервной копии."
        return 1
    fi
    backup_path="${BRIGHTTODO_BACKUP_DIR}/${backup_name}"
    if [[ ! -s "$backup_path" ]]; then
        error "файл резервной копии не создан или пуст: ${backup_path}."
        return 1
    fi
    backup_uid="$(stat -c '%u' "$backup_path")"
    backup_gid="$(stat -c '%g' "$backup_path")"
    if [[ "$backup_uid" != "$(id -u)" || "$backup_gid" != "$(id -g)" ]]; then
        error "файл резервной копии создан не от пользователя обслуживания $(id -un) (UID $(id -u), GID $(id -g)): ${backup_path}. Запускайте backup.sh без root; проверьте владельца ${BRIGHTTODO_BACKUP_DIR}."
        return 1
    fi
    mode="$(stat -c '%a' "$backup_path")"
    if [[ "$mode" != "600" && "$mode" != "400" ]]; then
        error "права файла резервной копии должны быть 600 или 400."
        return 1
    fi
    if ! docker run --rm --user "$(id -u):$(id -g)" --entrypoint pg_restore \
        -v "${BRIGHTTODO_BACKUP_DIR}:/backups:ro" "$POSTGRES_IMAGE" \
        --list "/backups/${backup_name}" >/dev/null 2>&1; then
        error "проверка созданной резервной копии через pg_restore --list не прошла от UID $(id -u):$(id -g)."
        return 1
    fi
    # shellcheck disable=SC2034
    LAST_BACKUP_FILE_RESULT="$backup_name"
    # shellcheck disable=SC2034
    LAST_BACKUP_AT_RESULT="$(now_utc)"
    info "Резервная копия создана и проверена: ${backup_path}"
}

record_backup_in_state_if_present() {
    local backup_name="$1"
    local backup_at="$2"
    if state_exists; then
        state_load || return 0
        state_set LAST_BACKUP_FILE "$backup_name"
        state_set LAST_BACKUP_AT "$backup_at"
        state_save
    fi
}

export_app_paths_for_children() {
    export BRIGHTTODO_APP_DIR="$APP_DIR"
    export BRIGHTTODO_CONFIG_DIR="$CONFIG_DIR"
    export BRIGHTTODO_ENV_FILE="$ENV_FILE"
    export BRIGHTTODO_BACKUP_DIR
    export BRIGHTTODO_STATE_DIR
    export BRIGHTTODO_COMPOSE_PROJECT="$COMPOSE_PROJECT"
}
