#!/usr/bin/env python3
"""Воспроизводимые deployment-сценарии BrightToDo на изолированном Linux Docker Compose стенде.

Запускается в GitHub Actions (ubuntu-24.04) и создаёт временный Git-репозиторий
с тестовыми коммитами версий A/B только во временном каталоге. Реальные коммиты
master и внешние адреса не используются. Секреты генерируются на время запуска,
маскируются и проверяются на отсутствие в диагностическом выводе.
"""

from __future__ import annotations

import getpass
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

WORKSPACE = Path(__file__).resolve().parents[2]
RUNNER_TEMP = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
ROOT = Path(tempfile.mkdtemp(prefix="brighttodo-deploy-", dir=str(RUNNER_TEMP)))
os.chmod(ROOT, 0o700)

PROJECT = os.environ.get(
    "DEPLOY_TEST_PROJECT",
    f"brighttodo-e2e-{os.getpid()}",
)
APP_DIR = ROOT / "app"
ORIGIN_DIR = ROOT / "origin.git"
BUILDER_DIR = ROOT / "builder"
CONFIG_DIR = ROOT / "config"
BACKUP_DIR = ROOT / "backups"
STATE_DIR = ROOT / "state"
ENV_FILE = CONFIG_DIR / ".env.production"
CA_FILE = ROOT / "caddy-root.crt"
SMOKE_STATE_FILE = ROOT / "smoke-state.json"
ELSEWHERE_DIR = ROOT / "elsewhere"
POSTGRES_IMAGE = "postgres:17.12-alpine"
PG_USER = "brighttodo"
PG_DB = "brighttodo"

POSTGRES_PASSWORD = secrets.token_hex(24)
CSRF_SECRET = secrets.token_hex(32)
SMOKE_PASSWORD = "Deploy-" + secrets.token_urlsafe(18)
BAD_SPECIAL_PASSWORD = "Bad@" + secrets.token_hex(12)
SECRET_VALUES = [POSTGRES_PASSWORD, CSRF_SECRET, SMOKE_PASSWORD, BAD_SPECIAL_PASSWORD]

OUTPUTS: list[tuple[str, str]] = []
REAL_DOCKER = shutil.which("docker") or "docker"
FOREIGN_CONTAINER: str | None = None


def redact(text: str) -> str:
    for secret in SECRET_VALUES:
        if secret:
            text = text.replace(secret, "***")
    return text


def tail(text: str, limit: int = 3500) -> str:
    return redact(text)[-limit:]


def run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | str = ROOT,
    timeout: float = 600,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged.update(BASE_ENV)
    if env:
        merged.update(env)
    result = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=merged,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    combined = (result.stdout or "") + (result.stderr or "")
    OUTPUTS.append((" ".join(cmd[:3]), combined))
    if check and result.returncode != 0:
        raise AssertionError(
            f"Команда завершилась с кодом {result.returncode}: {' '.join(cmd[:3])}\n"
            f"{tail(combined)}"
        )
    return result


def expect_ok(result: subprocess.CompletedProcess[str], context: str) -> None:
    if result.returncode != 0:
        raise AssertionError(
            f"{context}: ожидался код 0, получен {result.returncode}\n"
            f"{tail((result.stdout or '') + (result.stderr or ''))}"
        )


def expect_fail(
    result: subprocess.CompletedProcess[str],
    context: str,
    *,
    contains: tuple[str, ...] = (),
) -> None:
    if result.returncode == 0:
        raise AssertionError(f"{context}: ожидался отказ, но код 0")
    combined = (result.stdout or "") + (result.stderr or "")
    for fragment in contains:
        if fragment.lower() not in combined.lower():
            raise AssertionError(f"{context}: в выводе нет фразы {fragment!r}\n{tail(combined)}")


def step(title: str) -> None:
    print(f"[deployment-tests] {title}", flush=True)


def write_file_mode(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.parent.is_dir():
        raise RuntimeError(f"каталог для временного файла недоступен: {path.parent}")
    fd, temp_name = tempfile.mkstemp(prefix=".tmp.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def parse_kv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value
    return values


def update_env_file(path: Path, updates: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    output: list[str] = []
    for line in lines:
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in updates:
                output.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        output.append(line)
    for key, value in updates.items():
        if key not in seen:
            output.append(f"{key}={value}")
    write_file_mode(path, "\n".join(output) + "\n", 0o600)


def compose_base() -> list[str]:
    return [
        "docker",
        "compose",
        "--project-directory",
        str(APP_DIR),
        "--env-file",
        str(ENV_FILE),
        "-f",
        str(APP_DIR / "compose.prod.yaml"),
        "-p",
        PROJECT,
    ]


def service_user_name() -> str:
    try:
        import pwd
    except ImportError:
        return getpass.getuser()
    return pwd.getpwuid(os.getuid()).pw_name


def test_env() -> dict[str, str]:
    return {
        "BRIGHTTODO_APP_DIR": str(APP_DIR),
        "BRIGHTTODO_CONFIG_DIR": str(CONFIG_DIR),
        "BRIGHTTODO_ENV_FILE": str(ENV_FILE),
        "BRIGHTTODO_BACKUP_DIR": str(BACKUP_DIR),
        "BRIGHTTODO_STATE_DIR": str(STATE_DIR),
        "BRIGHTTODO_COMPOSE_PROJECT": PROJECT,
        "BRIGHTTODO_CA_FILE": str(CA_FILE),
        "BRIGHTTODO_SERVICE_USER": service_user_name(),
        "BRIGHTTODO_READY_TIMEOUT": "40",
        "BRIGHTTODO_WAIT_TIMEOUT": "60",
        "BRIGHTTODO_PREFLIGHT_READY_TIMEOUT": "20",
    }


BASE_ENV: dict[str, str] = {}


def script(name: str) -> str:
    return str(APP_DIR / "scripts" / "deploy" / name)


def read_state() -> dict[str, str]:
    return parse_kv(STATE_DIR / "deployment.state")


def psql(sql: str, database: str = PG_DB) -> str:
    result = run(
        [
            *compose_base(),
            "exec",
            "-T",
            "postgres",
            "psql",
            "--no-psqlrc",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            PG_USER,
            "-d",
            database,
            "-tAc",
            sql,
        ],
        timeout=60,
        check=True,
    )
    return (result.stdout or "").strip()


def table_counts() -> dict[str, int]:
    output = psql(
        "SELECT (SELECT count(*) FROM companies) || ',' || "
        "(SELECT count(*) FROM users) || ',' || "
        "(SELECT count(*) FROM projects) || ',' || "
        "(SELECT count(*) FROM tasks)"
    )
    parts = [int(part) for part in output.split(",")]
    if len(parts) != 4:
        raise AssertionError(f"неожиданный результат подсчёта таблиц: {output!r}")
    return {"companies": parts[0], "users": parts[1], "projects": parts[2], "tasks": parts[3]}


def alembic_revision_in(database: str = PG_DB) -> str:
    return psql("SELECT version_num FROM alembic_version LIMIT 1", database=database)


def container_info(service: str) -> tuple[str, str, str]:
    result = run([*compose_base(), "ps", "-a", "-q", service], timeout=60, check=True)
    cid = (result.stdout or "").strip().splitlines()
    if not cid:
        return "", "", ""
    container_id = cid[0].strip()
    status = run(
        ["docker", "inspect", "-f", "{{.State.Status}}", container_id],
        timeout=30,
        check=True,
    )
    health = run(
        [
            "docker",
            "inspect",
            "-f",
            "{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
            container_id,
        ],
        timeout=30,
        check=True,
    )
    image_id = run(
        ["docker", "inspect", "-f", "{{.Image}}", container_id],
        timeout=30,
        check=True,
    )
    return (
        (status.stdout or "").strip(),
        (health.stdout or "").strip(),
        (image_id.stdout or "").strip(),
    )


def assert_app_image(expected_tag: str) -> None:
    status, health, image_id = container_info("app")
    if status != "running" or health != "healthy":
        raise AssertionError(f"app не running/healthy: {status}/{health}")
    expected_id = run(
        ["docker", "image", "inspect", "-f", "{{.Id}}", expected_tag],
        timeout=30,
        check=True,
    ).stdout.strip()
    if image_id != expected_id:
        raise AssertionError(
            f"контейнер app использует другой образ: {image_id} != {expected_id} ({expected_tag})"
        )


def assert_service_healthy(service: str) -> None:
    status, health, _image_id = container_info(service)
    if status != "running" or health != "healthy":
        raise AssertionError(f"{service} не running/healthy: {status}/{health}")


def public_json(path: str) -> dict[str, Any]:
    import ssl

    context = ssl.create_default_context(cafile=str(CA_FILE))
    deadline = time.monotonic() + 15
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                f"https://localhost{path}", context=context, timeout=10
            ) as response:
                if response.status == 200:
                    return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(1)
    raise AssertionError(f"публичная проверка https://localhost{path} не прошла: {last_error}")


def assert_public_ready() -> None:
    health = public_json("/health")
    ready = public_json("/ready")
    if health != {"status": "ok"} or ready != {"status": "ready"}:
        raise AssertionError(f"неожиданные ответы health/ready: {health!r}/{ready!r}")


def assert_clean_worktree(expected_sha: str | None = None) -> None:
    status = run(
        ["git", "-C", str(APP_DIR), "status", "--porcelain"],
        timeout=30,
        check=True,
    ).stdout
    if status.strip():
        raise AssertionError(f"рабочее дерево temp-репозитория не чисто: {status!r}")
    if expected_sha is not None:
        head = run(
            ["git", "-C", str(APP_DIR), "rev-parse", "HEAD"],
            timeout=30,
            check=True,
        ).stdout.strip()
        if head != expected_sha:
            raise AssertionError(f"HEAD temp-репозитория {head} != {expected_sha}")


def make_commit(builder: Path, message: str, mutate) -> str:
    if run(["git", "-C", str(builder), "status", "--porcelain"], check=True).stdout.strip():
        raise AssertionError("temp builder не чист перед тестовым коммитом")
    mutate(builder)
    run(["git", "-C", str(builder), "add", "-A"], check=True)
    run(["git", "-C", str(builder), "commit", "-m", message], check=True)
    sha = run(["git", "-C", str(builder), "rev-parse", "HEAD"], check=True).stdout.strip()
    run(["git", "-C", str(builder), "push", "origin", "master"], check=True)
    return sha


def setup_temp_repository() -> tuple[str, dict[str, str]]:
    step("Подготовка временного Git-репозитория и тестовых версий A/B")
    source_sha = run(
        ["git", "-C", str(WORKSPACE), "rev-parse", "HEAD"],
        cwd=WORKSPACE,
        check=True,
    ).stdout.strip()
    archive_path = ROOT / "base.tar"
    run(
        [
            "git",
            "-C",
            str(WORKSPACE),
            "archive",
            "--format=tar",
            "-o",
            str(archive_path),
            source_sha,
        ],
        cwd=WORKSPACE,
        check=True,
    )
    APP_DIR.mkdir(mode=0o755)
    run(["tar", "-xf", str(archive_path), "-C", str(APP_DIR)], check=True)
    run(["git", "init", "--initial-branch=master", str(APP_DIR)], check=True)
    run(["git", "-C", str(APP_DIR), "config", "user.name", "Deployment Test"], check=True)
    run(
        ["git", "-C", str(APP_DIR), "config", "user.email", "deploy-test@example.invalid"],
        check=True,
    )
    run(["git", "-C", str(APP_DIR), "add", "-A"], check=True)
    run(["git", "-C", str(APP_DIR), "commit", "-m", "Test base version A"], check=True)
    base_sha = run(["git", "-C", str(APP_DIR), "rev-parse", "HEAD"], check=True).stdout.strip()
    run(["git", "init", "--bare", "--initial-branch=master", str(ORIGIN_DIR)], check=True)
    run(["git", "-C", str(APP_DIR), "remote", "add", "origin", str(ORIGIN_DIR)], check=True)
    run(["git", "-C", str(APP_DIR), "push", "origin", f"{base_sha}:refs/heads/master"], check=True)
    run(
        [
            "git",
            "-C",
            str(APP_DIR),
            "fetch",
            "origin",
            "+refs/heads/master:refs/remotes/origin/master",
        ],
        check=True,
    )
    run(["git", "clone", "--branch", "master", str(ORIGIN_DIR), str(BUILDER_DIR)], check=True)
    run(["git", "-C", str(BUILDER_DIR), "config", "user.name", "Deployment Test"], check=True)
    run(
        [
            "git",
            "-C",
            str(BUILDER_DIR),
            "config",
            "user.email",
            "deploy-test@example.invalid",
        ],
        check=True,
    )
    original_dockerfile = (BUILDER_DIR / "Dockerfile").read_text(encoding="utf-8")
    original_main = (BUILDER_DIR / "app" / "main.py").read_text(encoding="utf-8")

    def b_ok(root: Path) -> None:
        path = root / "app" / "main.py"
        path.write_text(
            path.read_text(encoding="utf-8") + "\n# Deployment test version B_ok\n",
            encoding="utf-8",
        )

    def b_bad(root: Path) -> None:
        path = root / "Dockerfile"
        text = path.read_text(encoding="utf-8")
        marker = "FROM python:3.13.18-slim-bookworm AS runtime"
        if marker not in text:
            raise AssertionError("в Dockerfile не найден runtime FROM")
        path.write_text(text.replace(marker, marker + "\nRUN false", 1), encoding="utf-8")

    def c_ready_fail(root: Path) -> None:
        (root / "Dockerfile").write_text(original_dockerfile, encoding="utf-8")
        main_path = root / "app" / "main.py"
        text = original_main
        needle = "    try:\n        async with get_session_factory()() as db:"
        replacement = (
            '    return JSONResponse(status_code=503, content={"status": "unavailable"})\n' + needle
        )
        if needle not in text:
            raise AssertionError("не найден блок ready() для тестовой версии")
        main_path.write_text(text.replace(needle, replacement, 1), encoding="utf-8")

    def d_migration(root: Path) -> None:
        (root / "Dockerfile").write_text(original_dockerfile, encoding="utf-8")
        (root / "app" / "main.py").write_text(original_main, encoding="utf-8")
        migration = root / "alembic" / "versions" / "e07c1_deployment_test_marker.py"
        migration.write_text(
            '"""Test-only migration for isolated deployment scenario."""\n\n'
            "from collections.abc import Sequence\n\n"
            "import sqlalchemy as sa\n"
            "from alembic import op\n\n"
            'revision: str = "e07c1testb"\n'
            'down_revision: str | Sequence[str] | None = "3833f021264a"\n\n\n'
            "def upgrade() -> None:\n"
            '    op.create_table("deployment_test_marker", '
            'sa.Column("id", sa.Integer(), primary_key=True))\n\n\n'
            "def downgrade() -> None:\n"
            '    op.drop_table("deployment_test_marker")\n',
            encoding="utf-8",
        )

    shas = {
        "A": base_sha,
        "B_ok": make_commit(BUILDER_DIR, "Test version B_ok", b_ok),
        "B_bad": make_commit(BUILDER_DIR, "Test version B_bad build failure", b_bad),
        "C_ready_fail": make_commit(BUILDER_DIR, "Test version C readiness failure", c_ready_fail),
        "D_migration": make_commit(BUILDER_DIR, "Test version D with migration", d_migration),
    }
    return base_sha, shas


def setup_config() -> None:
    step("Первоначальная настройка каталогов и безопасная генерация секретов")
    for directory in (CONFIG_DIR, BACKUP_DIR, STATE_DIR, ELSEWHERE_DIR):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    init = run([script("init-config.sh"), "--domain", "localhost", "--email", "ci@example.com"])
    expect_ok(init, "init-config.sh")
    if not ENV_FILE.exists():
        raise AssertionError("init-config.sh не создал env-файл")
    mode = stat.S_IMODE(ENV_FILE.stat().st_mode)
    if mode & 0o077:
        raise AssertionError(f"env-файл создан с небезопасными правами: {mode:o}")
    initial_env = parse_kv(ENV_FILE)
    for key in ("POSTGRES_PASSWORD", "CSRF_SECRET"):
        if not initial_env.get(key):
            raise AssertionError(f"init-config.sh не сгенерировал {key}")
    initial_hash = ENV_FILE.read_bytes()
    again = run([script("init-config.sh"), "--domain", "localhost", "--email", "ci@example.com"])
    expect_ok(again, "повторный init-config.sh")
    if ENV_FILE.read_bytes() != initial_hash:
        raise AssertionError("повторный init-config.sh изменил существующие секреты")

    update_env_file(
        ENV_FILE,
        {
            "DOMAIN": "localhost",
            "ACME_EMAIL": "ci@example.com",
            "APP_ENV": "production",
            "APP_DEBUG": "false",
            "SESSION_COOKIE_SECURE": "true",
            "POSTGRES_DB": PG_DB,
            "POSTGRES_USER": PG_USER,
            "POSTGRES_PASSWORD": POSTGRES_PASSWORD,
            "CSRF_SECRET": CSRF_SECRET,
            "ALLOWED_ORIGINS": "https://localhost",
            "REALTIME_REVALIDATE_SECONDS": "2",
            "LOGIN_RATE_LIMIT_MAX_ATTEMPTS": "100",
            "LOGIN_RATE_LIMIT_WINDOW_SECONDS": "900",
            "LOGIN_IP_RATE_LIMIT_ATTEMPTS": "1000",
            "LOGIN_IP_RATE_LIMIT_WINDOW_SECONDS": "900",
            "FORWARDED_ALLOW_IPS": "172.30.0.10",
            "LOG_MAX_SIZE": "10m",
            "LOG_MAX_FILE": "3",
            "BRIGHTTODO_BACKUP_DIR": str(BACKUP_DIR),
            "BACKUP_RETENTION_DAYS": "14",
            "BRIGHTTODO_STATE_DIR": str(STATE_DIR),
            "BRIGHTTODO_COMPOSE_PROJECT": PROJECT,
            "APP_IMAGE": "brighttodo-app:prod",
        },
    )


def make_bad_config(name: str, updates: dict[str, str]) -> dict[str, str]:
    base = ROOT / f"bad-{name}"
    for sub in ("config", "backups", "state"):
        path = base / sub
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    env_path = base / "config" / ".env.production"
    shutil.copyfile(ENV_FILE, env_path)
    os.chmod(env_path, 0o600)
    update_env_file(env_path, updates)
    return {
        "BRIGHTTODO_CONFIG_DIR": str(base / "config"),
        "BRIGHTTODO_ENV_FILE": str(env_path),
        "BRIGHTTODO_BACKUP_DIR": str(base / "backups"),
        "BRIGHTTODO_STATE_DIR": str(base / "state"),
        "BRIGHTTODO_COMPOSE_PROJECT": f"{PROJECT}-{name}"[:63],
    }


def cleanup() -> None:
    global FOREIGN_CONTAINER
    try:
        if FOREIGN_CONTAINER:
            subprocess.run(
                ["docker", "rm", "-f", FOREIGN_CONTAINER],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        if ENV_FILE.exists():
            compose = [
                "docker",
                "compose",
                "--env-file",
                str(ENV_FILE),
                "-f",
                str(APP_DIR / "compose.prod.yaml"),
                "-p",
                PROJECT,
                "down",
                "-v",
                "--remove-orphans",
            ]
            if (APP_DIR / "compose.prod.yaml").exists():
                subprocess.run(
                    compose,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)


def run_scenario() -> None:
    global FOREIGN_CONTAINER, BASE_ENV
    BASE_ENV = test_env()
    base_sha, shas = setup_temp_repository()
    setup_config()

    # Сценарий 3: отсутствие обязательного секрета.
    step("Сценарий 3: отсутствие обязательного секрета")
    bad_env = make_bad_config("missing-secret", {"POSTGRES_PASSWORD": ""})
    res = run([script("deploy.sh")], env=bad_env)
    expect_fail(res, "deploy без POSTGRES_PASSWORD", contains=("POSTGRES_PASSWORD",))

    # Сценарий 4: некорректная production-конфигурация и опасный пароль.
    step("Сценарий 4: некорректная production-конфигурация")
    bad_config = make_bad_config("invalid-config", {"APP_ENV": "development"})
    res = run([script("preflight.sh"), "--mode", "initial"], env=bad_config)
    expect_fail(res, "preflight с APP_ENV=development", contains=("APP_ENV",))
    bad_password = make_bad_config(
        "special-password",
        {"POSTGRES_PASSWORD": BAD_SPECIAL_PASSWORD},
    )
    res = run([script("preflight.sh"), "--mode", "initial"], env=bad_password)
    expect_fail(
        res,
        "preflight со специальными символами пароля",
        contains=("URL-безопасные",),
    )

    # Сценарий 24: запуск обслуживания не от ожидаемого пользователя и проверка
    # владельца каталога до изменения данных.
    step("Сценарий 24: проверка пользователя обслуживания и владельца каталогов")
    secrets_before_owner_checks = sorted(path.name for path in BACKUP_DIR.iterdir())
    wrong_user = run(
        [script("deploy.sh")],
        env={"BRIGHTTODO_SERVICE_USER": "root"},
        timeout=60,
    )
    expect_fail(
        wrong_user,
        "deploy.sh не от пользователя обслуживания",
        contains=("пользователя обслуживания", "sudo -iu root"),
    )
    wrong_owner_dir = run(
        [script("preflight.sh"), "--mode", "initial"],
        env={"BRIGHTTODO_BACKUP_DIR": "/etc"},
        timeout=60,
    )
    expect_fail(
        wrong_owner_dir,
        "preflight при чужом владельце каталога backup",
        contains=("принадлежит пользователю", "рекурсивный chown"),
    )
    if sorted(path.name for path in BACKUP_DIR.iterdir()) != secrets_before_owner_checks:
        raise AssertionError("проверка владельца каталога изменила содержимое backup")

    # Сценарий 5: конфликт порта 80 с посторонним контейнером.
    step("Сценарий 5: конфликт порта 80 с посторонним контейнером")
    FOREIGN_CONTAINER = f"{PROJECT}-foreign"
    run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            FOREIGN_CONTAINER,
            "-p",
            "80:80",
            "--entrypoint",
            "sh",
            POSTGRES_IMAGE,
            "-c",
            "sleep 600",
        ],
        timeout=180,
        check=True,
    )
    res = run([script("preflight.sh"), "--mode", "initial"])
    expect_fail(res, "preflight при занятом порте 80", contains=("80",))
    foreign_state = run(
        ["docker", "inspect", "-f", "{{.State.Running}}", FOREIGN_CONTAINER],
        check=True,
    ).stdout.strip()
    if foreign_state != "true":
        raise AssertionError("preflight не должен останавливать посторонний контейнер")
    run(["docker", "rm", "-f", FOREIGN_CONTAINER], timeout=60, check=True)
    FOREIGN_CONTAINER = None

    # Сценарии 1, 7: первоначальный запуск с пустой БД, установка версии A.
    step("Сценарии 1 и 7: первоначальный запуск пустой БД, установка версии A")
    expect_ok(run([script("deploy.sh")], timeout=900), "первоначальный deploy.sh")
    state = read_state()
    if state["CURRENT_SHA"] != base_sha or state["INSTALLED"] != "yes":
        raise AssertionError(f"состояние после deploy некорректно: {state}")
    if alembic_revision_in() != "3833f021264a":
        raise AssertionError("ревизия Alembic после первоначального запуска неверна")
    assert_service_healthy("postgres")
    assert_app_image(f"brighttodo-app:{base_sha}")
    assert_public_ready()

    # Сценарий 8 и 12: создание компании/проекта/задачи, HTTPS/WSS/Secure cookie.
    step("Сценарии 8 и 12: компания, проект, задача, HTTPS и WSS через Caddy")
    smoke_env = {
        "COMPOSE_PROJECT_NAME": PROJECT,
        "SMOKE_BASE_URL": "https://localhost",
        "SMOKE_CA_FILE": str(CA_FILE),
        "SMOKE_STATE_FILE": str(SMOKE_STATE_FILE),
        "SMOKE_PASSWORD": SMOKE_PASSWORD,
        "SMOKE_COMPOSE_FILE": str(APP_DIR / "compose.prod.yaml"),
        "SMOKE_COMPOSE_ENV_FILE": str(ENV_FILE),
    }
    smoke = run(
        [sys.executable, str(WORKSPACE / "scripts" / "ci" / "production_smoke.py"), "phase1"],
        env=smoke_env,
        timeout=240,
    )
    expect_ok(smoke, "production_smoke.py phase1 (HTTPS/WSS/Secure cookie)")
    counts = table_counts()
    if counts["users"] < 2 or counts["projects"] < 1 or counts["tasks"] < 1:
        raise AssertionError(f"smoke не создал ожидаемые данные: {counts}")
    if psql("SELECT count(*) FROM tasks WHERE title = 'Smoke task'") != "1":
        raise AssertionError("Smoke task не найдена после создания")

    # Сценарий 2 и 6: повторный запуск, сохранение PostgreSQL volume, смена cwd.
    step("Сценарии 2 и 6: повторный запуск и сохранение PostgreSQL volume")
    expect_ok(run([script("deploy.sh")], timeout=300), "повторный deploy.sh")
    if table_counts() != counts:
        raise AssertionError("повторный deploy изменил данные")
    volume_name = f"{PROJECT}_postgres_data"
    run(["docker", "volume", "inspect", volume_name], check=True)
    run([*compose_base(), "down"], timeout=120, check=True)
    run(["docker", "volume", "inspect", volume_name], check=True)
    expect_ok(
        run([script("deploy.sh")], cwd=ELSEWHERE_DIR, timeout=600),
        "deploy.sh после down из другого каталога",
    )
    if table_counts() != counts:
        raise AssertionError("данные не сохранились после повторного запуска volumes")
    assert_public_ready()

    # Сценарий 9: ручная резервная копия и реальный непривилегированный UID/GID
    # backup-контейнера (файл создан через bind mount от имени процесса контейнера).
    step("Сценарий 9: ручная резервная копия, непривилегированный UID/GID backup-контейнера")
    expect_ok(run([script("backup.sh")], timeout=180), "backup.sh")
    state = read_state()
    backup_manual = state.get("LAST_BACKUP_FILE", "")
    if not backup_manual or not (BACKUP_DIR / backup_manual).is_file():
        raise AssertionError("backup.sh не записал файл копии в состояние")
    backup_stat = (BACKUP_DIR / backup_manual).stat()
    if os.getuid() == 0 or os.getgid() == 0:
        raise AssertionError("deployment-сценарий должен проверять непривилегированный UID/GID")
    if backup_stat.st_uid != os.getuid() or backup_stat.st_gid != os.getgid():
        raise AssertionError(
            "backup-контейнер создал файл не от реального UID/GID пользователя обслуживания: "
            f"{backup_stat.st_uid}:{backup_stat.st_gid} != {os.getuid()}:{os.getgid()}"
        )
    container_id = run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--entrypoint",
            "sh",
            POSTGRES_IMAGE,
            "-c",
            'printf \'%s:%s\' "$(id -u)" "$(id -g)"',
        ],
        timeout=120,
        check=True,
    ).stdout.strip()
    if container_id != f"{os.getuid()}:{os.getgid()}" or container_id.startswith("0:"):
        raise AssertionError(f"backup-контейнер работает не от ожидаемого UID:GID: {container_id}")
    if stat.S_IMODE(backup_stat.st_mode) & 0o077:
        raise AssertionError("права файла резервной копии не ограничены владельцем")

    # Сценарии 19 и 20: retention 14 дней и сохранение посторонних файлов.
    step("Сценарии 19 и 20: очистка старых копий и сохранение посторонних файлов")
    old_backup = BACKUP_DIR / f"{PG_DB}_backup_20000101T000000Z.dump"
    old_foreign_dump = BACKUP_DIR / "other_backup_20000101T000000Z.dump"
    old_foreign_note = BACKUP_DIR / "notes.txt"
    old_backup.write_bytes(b"old-brighttodo")
    old_foreign_dump.write_bytes(b"foreign-dump")
    old_foreign_note.write_text("keep me\n", encoding="utf-8")
    old_time = time.time() - 40 * 86400
    for path in (old_backup, old_foreign_dump, old_foreign_note):
        os.utime(path, (old_time, old_time))
    expect_ok(
        run([script("backup.sh"), "--retention-days", "14"], timeout=180),
        "backup.sh --retention-days 14",
    )
    if old_backup.exists():
        raise AssertionError("старая резервная копия BrightToDo не удалена по retention 14")
    if not (old_foreign_dump.exists() and old_foreign_note.exists()):
        raise AssertionError("очистка удалила посторонние файлы")
    if old_foreign_note.read_text(encoding="utf-8") != "keep me\n":
        raise AssertionError("содержимое постороннего файла изменено")

    # Сценарий 10 и 11: обновление до совместимой версии B_ok, данные сохранены.
    step("Сценарии 10 и 11: обновление до совместимой версии B_ok, сохранность данных")
    expect_ok(run([script("update.sh"), shas["B_ok"]], timeout=900), "update.sh B_ok")
    state = read_state()
    if (
        state["CURRENT_SHA"] != shas["B_ok"]
        or state["PREVIOUS_SHA"] != base_sha
        or state["LAST_UPDATE_RESULT"] != "success"
    ):
        raise AssertionError(f"состояние после обновления B_ok некорректно: {state}")
    if not (BACKUP_DIR / state["LAST_BACKUP_FILE"]).is_file():
        raise AssertionError("резервная копия обновления не найдена")
    assert_app_image(f"brighttodo-app:{shas['B_ok']}")
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("данные пользователей/задач не сохранились после обновления B_ok")
    assert_clean_worktree(shas["B_ok"])

    # Сценарий 15: безопасный возврат к совместимой версии A.
    step("Сценарий 15: возврат к совместимой версии A")
    expect_ok(run([script("rollback.sh")], timeout=600), "rollback.sh A")
    state = read_state()
    if state["CURRENT_SHA"] != base_sha or state["PREVIOUS_SHA"] != shas["B_ok"]:
        raise AssertionError(f"состояние после отката A некорректно: {state}")
    assert_app_image(f"brighttodo-app:{base_sha}")
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("данные не сохранились после отката к A")
    assert_clean_worktree(base_sha)

    # Сценарий 18: отказ параллельного deployment при занятой блокировке.
    step("Сценарий 18: отказ параллельного deployment")
    lock_process = subprocess.Popen(
        ["flock", str(STATE_DIR / "deploy.lock"), "sleep", "5"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(0.5)
        res = run([script("deploy.sh")], timeout=60)
        expect_fail(res, "параллельный deploy.sh", contains=("блокировка",))
    finally:
        lock_process.wait(timeout=15)
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("отказ параллельного запуска изменил данные")

    # Сценарий 13: неудачная сборка новой версии.
    step("Сценарий 13: неудачная сборка новой версии")
    res = run([script("update.sh"), shas["B_bad"]], timeout=900)
    expect_fail(res, "update.sh B_bad", contains=("собрать образ",))
    state = read_state()
    if state["CURRENT_SHA"] != base_sha or state["LAST_UPDATE_RESULT"] != "failed_build":
        raise AssertionError(f"состояние после неудачной сборки некорректно: {state}")
    assert_app_image(f"brighttodo-app:{base_sha}")
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("неудачная сборка изменила данные")
    assert_clean_worktree(base_sha)

    # Сценарий 17: отказ обновления при ошибке резервной копии.
    step("Сценарий 17: отказ обновления при ошибке резервной копии")
    fakebin = ROOT / "fakebin"
    fakebin.mkdir(mode=0o700, exist_ok=True)
    wrapper = fakebin / "docker"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == "/scripts/backup.sh" ]]; then\n'
        "    echo 'Искусственная ошибка резервного копирования' >&2\n"
        "    exit 1\n"
        "  fi\n"
        "done\n"
        f'exec {REAL_DOCKER} "$@"\n',
        encoding="utf-8",
    )
    os.chmod(wrapper, 0o755)
    backups_before_failure = sorted(path.name for path in BACKUP_DIR.iterdir() if path.is_file())
    res = run(
        [script("update.sh"), shas["B_ok"]],
        env={"PATH": f"{fakebin}:{os.environ.get('PATH', '')}"},
        timeout=900,
    )
    expect_fail(res, "update.sh при ошибке backup", contains=("резервная копия",))
    state = read_state()
    if state["CURRENT_SHA"] != base_sha or state["LAST_UPDATE_RESULT"] != "failed_backup":
        raise AssertionError(f"состояние после ошибки backup некорректно: {state}")
    backups_after_failure = sorted(path.name for path in BACKUP_DIR.iterdir() if path.is_file())
    if backups_before_failure != backups_after_failure:
        raise AssertionError("при ошибке резервного копирования изменился набор старых копий")
    assert_app_image(f"brighttodo-app:{base_sha}")
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("ошибка backup изменила данные")
    assert_clean_worktree(base_sha)

    # Сценарий 14: новая версия не проходит readiness, возврат к A.
    step("Сценарий 14: отказ новой версии пройти readiness и возврат к A")
    res = run(
        [script("update.sh"), shas["C_ready_fail"]],
        env={"BRIGHTTODO_READY_TIMEOUT": "35"},
        timeout=900,
    )
    expect_fail(
        res,
        "update.sh C_ready_fail",
        contains=("readiness",),
    )
    state = read_state()
    if (
        state["CURRENT_SHA"] != base_sha
        or state["LAST_UPDATE_RESULT"] != "failed_readiness_recovered"
    ):
        raise AssertionError(f"состояние после failed readiness некорректно: {state}")
    assert_app_image(f"brighttodo-app:{base_sha}")
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("неудачный readiness изменил данные")
    assert_clean_worktree(base_sha)

    # Сценарий 16: обновление с несовместимой схемой и отказ опасного отката.
    step("Сценарий 16: миграция версии D и отказ небезопасного отката")
    expect_ok(run([script("update.sh"), shas["D_migration"]], timeout=900), "update.sh D_migration")
    state = read_state()
    if (
        state["CURRENT_SHA"] != shas["D_migration"]
        or state["PREVIOUS_SHA"] != base_sha
        or state["CURRENT_SCHEMA_REV"] != "e07c1testb"
        or state["PREVIOUS_SCHEMA_REV"] != "3833f021264a"
    ):
        raise AssertionError(f"состояние после миграции некорректно: {state}")
    if alembic_revision_in() != "e07c1testb":
        raise AssertionError("ревизия БД не изменилась после миграции")
    if psql("SELECT to_regclass('public.deployment_test_marker') IS NOT NULL") != "t":
        raise AssertionError("тестовая таблица миграции не создана")
    assert_app_image(f"brighttodo-app:{shas['D_migration']}")
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("миграция повредила пользовательские данные")

    refusal = run([script("rollback.sh")], timeout=300)
    expect_fail(
        refusal,
        "rollback при несовместимой схеме",
        contains=("Откат остановлен", "restore.sh", "отдельную"),
    )
    state = read_state()
    if (
        state["CURRENT_SHA"] != shas["D_migration"]
        or state["LAST_ROLLBACK_RESULT"] != "refused_schema"
    ):
        raise AssertionError(f"состояние после отказа отката некорректно: {state}")
    if alembic_revision_in() != "e07c1testb":
        raise AssertionError("отказ отката изменил ревизию БД")
    if psql("SELECT to_regclass('public.deployment_test_marker') IS NOT NULL") != "t":
        raise AssertionError("отказ отката удалил таблицу схемы")
    assert_app_image(f"brighttodo-app:{shas['D_migration']}")
    assert_public_ready()
    if table_counts() != counts:
        raise AssertionError("отказ отката изменил данные")

    # Сценарий 21: восстановление дампа в отдельную БД.
    step("Сценарий 21: восстановление дампа в отдельную пустую БД")
    backup_name = state["LAST_BACKUP_FILE"]
    backup_restore = run(
        [script("restore.sh"), backup_name, "brighttodo_restore_e2e"],
        timeout=300,
    )
    expect_ok(backup_restore, "restore.sh в отдельную БД")
    restored_counts = {
        "companies": int(psql("SELECT count(*) FROM companies", "brighttodo_restore_e2e")),
        "users": int(psql("SELECT count(*) FROM users", "brighttodo_restore_e2e")),
        "projects": int(psql("SELECT count(*) FROM projects", "brighttodo_restore_e2e")),
        "tasks": int(psql("SELECT count(*) FROM tasks", "brighttodo_restore_e2e")),
    }
    if restored_counts != counts:
        raise AssertionError(
            f"восстановленная БД не совпадает по данным: {restored_counts} != {counts}"
        )
    if (
        psql("SELECT count(*) FROM tasks WHERE title = 'Smoke task'", "brighttodo_restore_e2e")
        != "1"
    ):
        raise AssertionError("Smoke task не найдена в восстановленной БД")
    if table_counts() != counts:
        raise AssertionError("восстановление в отдельную БД изменило production-базу")
    deny_restore = run([script("restore.sh"), backup_name, PG_DB], timeout=120)
    expect_fail(deny_restore, "restore поверх production-базы", contains=("запрещено",))

    # Сценарии 22 и 23: статус без секретов, безопасный вывод и отсутствие таймера.
    step("Сценарии 22 и 23: команда статуса и отсутствие секретов в выводе")
    state_before_status = (STATE_DIR / "deployment.state").read_bytes()
    status = run([script("status.sh")], cwd=ELSEWHERE_DIR, timeout=120)
    expect_ok(status, "status.sh")
    status_text = (status.stdout or "") + (status.stderr or "")
    expected_fragments = [
        "Установленный SHA:",
        shas["D_migration"],
        "Предыдущий успешный SHA:",
        base_sha,
        "PostgreSQL: доступен",
        "ревизия Alembic: e07c1testb",
        "/health: HTTP 200",
        "/ready: HTTP 200",
        "HTTPS https://localhost: доступен",
        "Диск:",
        "Память:",
        "Последняя успешная резервная копия:",
        "Backup timer:",
    ]
    for fragment in expected_fragments:
        if fragment not in status_text:
            raise AssertionError(f"status.sh не содержит {fragment!r}\n{tail(status_text)}")
    if (STATE_DIR / "deployment.state").read_bytes() != state_before_status:
        raise AssertionError("status.sh изменил файл состояния")
    if any(secret in status_text for secret in SECRET_VALUES):
        raise AssertionError("status.sh вывел секретное значение")


def verify_no_secrets() -> None:
    combined = "\n".join(text for _name, text in OUTPUTS)
    for secret in SECRET_VALUES:
        if secret and secret in combined:
            raise AssertionError("в выводе команд обнаружено секретное значение")


def main() -> None:
    try:
        run_scenario()
        verify_no_secrets()
        print("[deployment-tests] Все deployment-сценарии пройдены успешно.", flush=True)
    except Exception:
        print("[deployment-tests] Сценарий завершился с ошибкой.", file=sys.stderr, flush=True)
        raise
    finally:
        cleanup()


if __name__ == "__main__":
    main()
