#!/usr/bin/env bash
# Безопасное создание production env-файла с генерацией секретов.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/common.sh"

usage() {
    cat <<'EOF'
Использование: init-config.sh --domain <домен> --email <email>

Создаёт production env-файл из .env.production.example (по умолчанию
/opt/brighttodo/config/.env.production, путь можно задать BRIGHTTODO_ENV_FILE),
генерирует URL-безопасный POSTGRES_PASSWORD и CSRF_SECRET, выставляет права 600.
Если файл уже существует, не изменяет его и не перезаписывает секреты.
Значения секретов не печатаются.
EOF
}

domain=""
email=""
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --domain)
            [[ "$#" -ge 2 ]] || die "для --domain требуется домен."
            domain="$2"
            shift 2
            ;;
        --email)
            [[ "$#" -ge 2 ]] || die "для --email требуется email."
            email="$2"
            shift 2
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            die "неизвестный аргумент init-config: $1"
            ;;
    esac
done
if [[ -z "$domain" || -z "$email" ]]; then
    usage >&2
    die "укажите --domain и --email (см. --help)."
fi
[[ "$domain" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || die "домен должен быть именем хоста без схемы и пути."
[[ "$email" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]] || die "email имеет некорректный формат."
[[ "$domain" != "example.com" ]] || die "укажите реальный домен вместо example.com."
[[ "$email" != "admin@example.com" ]] || die "укажите реальный email вместо admin@example.com."

require_service_user

example_file="${APP_DIR}/.env.production.example"
[[ -f "$example_file" ]] || die "не найден шаблон ${example_file}."

config_dir="$(dirname "$ENV_FILE")"
if [[ -f "$ENV_FILE" ]]; then
    if [[ -d "$config_dir" ]]; then
        check_private_directory "$config_dir" "конфигурации" 0
    fi
    check_env_file_permissions
    info "Файл ${ENV_FILE} уже существует: существующие секреты не изменяются."
    exit 0
fi

if [[ -d "$config_dir" ]]; then
    check_private_directory "$config_dir" "конфигурации" 1
else
    parent_dir="$(dirname "$config_dir")"
    if [[ ! -d "$parent_dir" || ! -w "$parent_dir" || ! -x "$parent_dir" ]]; then
        die "не удалось создать каталог конфигурации ${config_dir}: родительский каталог ${parent_dir} недоступен для записи пользователю $(id -un). Каталоги /opt/brighttodo/config, /opt/brighttodo/backups и /opt/brighttodo/state должны быть заранее созданы владельцем сервера с владельцем $(id -un); скрипт не использует root и не выполняет chown."
    fi
    mkdir -p "$config_dir"
    chmod 700 "$config_dir"
    check_path_owner "$config_dir" "Каталог конфигурации"
fi

python3 - "$example_file" "$ENV_FILE" "$domain" "$email" <<'PY'
import os
import secrets
import sys
import tempfile

example_path, output_path, domain, email = sys.argv[1:5]
replacements = {
    "DOMAIN": domain,
    "ACME_EMAIL": email,
    "ALLOWED_ORIGINS": f"https://{domain}",
    "POSTGRES_PASSWORD": secrets.token_hex(24),
    "CSRF_SECRET": secrets.token_hex(32),
}
seen = set()
lines = []
with open(example_path, encoding="utf-8") as handle:
    for raw in handle:
        line = raw.rstrip("\n")
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in replacements and key not in seen:
                lines.append(f"{key}={replacements[key]}")
                seen.add(key)
                continue
        lines.append(line)
for key, value in replacements.items():
    if key not in seen:
        lines.append(f"{key}={value}")
directory = os.path.dirname(os.path.abspath(output_path)) or "."
fd, temp_path = tempfile.mkstemp(prefix=".env.production.", dir=directory)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))
        if lines and not lines[-1].endswith("\n"):
            handle.write("\n")
    os.replace(temp_path, output_path)
except BaseException:
    try:
        os.unlink(temp_path)
    except FileNotFoundError:
        pass
    raise
PY
chmod 600 "$ENV_FILE"
info "Создан production env-файл: ${ENV_FILE} (права 600, секреты сгенерированы)."
info "Проверьте DOMAIN, ACME_EMAIL и ALLOWED_ORIGINS, затем выполните scripts/deploy/deploy.sh."
