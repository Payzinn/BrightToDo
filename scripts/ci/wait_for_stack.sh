#!/usr/bin/env bash
set -euo pipefail

project="${1:?Укажите имя Compose-проекта}"
env_file="${2:?Укажите файл окружения production}"

compose() {
    docker compose --env-file "$env_file" -f compose.prod.yaml -p "$project" "$@"
}

dump_logs() {
    set +e
    compose ps -a
    compose logs --tail=100 migrate app postgres caddy
}

wait_for_postgres() {
    local attempt cid health
    for attempt in $(seq 1 60); do
        cid="$(compose ps -q postgres || true)"
        if [ -n "$cid" ]; then
            health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || true)"
            if [ "$health" = "healthy" ]; then
                return 0
            fi
        fi
        sleep 2
    done
    echo "PostgreSQL не стал healthy за отведённое время." >&2
    return 1
}

wait_for_migrate() {
    local attempt cid state exit_code
    for attempt in $(seq 1 60); do
        cid="$(compose ps -a -q migrate || true)"
        if [ -n "$cid" ]; then
            state="$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null || true)"
            if [ "$state" = "exited" ]; then
                exit_code="$(docker inspect --format '{{.State.ExitCode}}' "$cid" 2>/dev/null || true)"
                if [ "$exit_code" = "0" ]; then
                    return 0
                fi
                echo "Сервис migrate завершился с кодом ${exit_code}." >&2
                return 1
            fi
        fi
        sleep 2
    done
    echo "Сервис migrate не завершился за отведённое время." >&2
    return 1
}

wait_for_app() {
    local attempt cid state health
    for attempt in $(seq 1 60); do
        cid="$(compose ps -q app || true)"
        if [ -n "$cid" ]; then
            state="$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null || true)"
            health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid" 2>/dev/null || true)"
            if [ "$state" = "running" ] && [ "$health" = "healthy" ]; then
                return 0
            fi
            if [ "$state" = "exited" ] || [ "$state" = "dead" ]; then
                echo "Контейнер app остановился (${state})." >&2
                return 1
            fi
        fi
        sleep 2
    done
    echo "Приложение не стало healthy за отведённое время." >&2
    return 1
}

wait_for_caddy() {
    local attempt cid state
    for attempt in $(seq 1 60); do
        cid="$(compose ps -q caddy || true)"
        if [ -n "$cid" ]; then
            state="$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null || true)"
            if [ "$state" = "running" ]; then
                return 0
            fi
        fi
        sleep 2
    done
    echo "Caddy не запустился за отведённое время." >&2
    return 1
}

if ! wait_for_postgres || ! wait_for_migrate || ! wait_for_app || ! wait_for_caddy; then
    dump_logs
    exit 1
fi

echo "Production stack готов: postgres healthy, migrate завершился с кодом 0, app healthy, caddy запущен."
