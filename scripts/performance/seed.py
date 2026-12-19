"""Синтетические данные BrightToDo для нагрузочных и браузерных измерений.

Запускается только против изолированной тестовой базы (имя оканчивается на _test)
с явным разрешением PERFORMANCE_ALLOW_SEED=1. Создаёт детерминированные компании,
проекты, доски 25/100/500/1000/3000 задач, пользователей, роли, историю и сессии.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import sys
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb
from sqlalchemy.engine import make_url

ROOT = next(
    (parent for parent in Path(__file__).resolve().parents if (parent / "app").is_dir()),
    Path.cwd(),
)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.security import (  # noqa: E402
    generate_csrf_token,
    hash_password,
    hash_session_token,
    sign_csrf_token,
)
from app.modules.companies.permissions import (  # noqa: E402
    STANDARD_ROLE_NAMES,
    STANDARD_ROLE_PERMISSIONS,
    SYSTEM_ROLE_ORDER,
)

PROFILE_SIZES = (25, 100, 500, 1000, 3000)
EXTRA_PROJECT_SIZE = 100
WORKER_COUNT = 100
OBSERVER_COUNT = 10
PERF_PASSWORD = "Performance-test-password-BrightToDo-2026"
NAMESPACE = uuid.UUID("7d6a8f0c-6f4e-4f77-9e8d-1c2b3a495867")

ACTIONS = (
    "Подготовить",
    "Проверить",
    "Согласовать",
    "Обновить",
    "Спроектировать",
    "Настроить",
    "Исправить",
    "Задокументировать",
    "Протестировать",
    "Разобрать",
)
TOPICS = (
    "форму создания задачи",
    "ленту активности",
    "фильтры доски",
    "загрузку файлов",
    "права участников",
    "уведомления",
    "экспорт отчёта",
    "архив задач",
    "поиск по проекту",
    "интеграцию с почтой",
    "производительность списка",
    "мобильную вёрстку",
    "резервное копирование",
    "журнал изменений",
    " onboarding нового участника",
)
DESCRIPTION_PARTS = (
    "Нужно проверить поведение на тестовых данных и зафиксировать результат.",
    "Описание содержит дополнительные детали для реалистичного объёма текста.",
    "Особое внимание уделить граничным случаям и понятности сообщений.",
    "После выполнения обновить документацию и сообщить команде.",
    "Требуется согласование с владельцем проекта перед релизом.",
    "Проверить отсутствие регрессий на больших досках и при медленной сети.",
    "Сценарий включает несколько шагов и проверку прав доступа.",
    "Результат должен быть воспроизводимым и понятным новому разработчику.",
)
PRIORITIES = ("low", "normal", "high", "urgent")


def uid(kind: str, key: str) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, f"{kind}:{key}")


def ensure_safe_database(database_url: str) -> str:
    if os.environ.get("PERFORMANCE_ALLOW_SEED") != "1":
        raise SystemExit("Отказ: установите PERFORMANCE_ALLOW_SEED=1 для заполнения тестовой базы.")
    url = make_url(database_url)
    if url.drivername == "postgresql+psycopg":
        url = url.set(drivername="postgresql")
    database = url.database or ""
    if not database.endswith("_test") or database == "_test":
        raise SystemExit(
            "Отказ: PERFORMANCE_DATABASE_URL/DATABASE_URL должен указывать на "
            "отдельную тестовую базу с именем на _test."
        )
    if (url.host or "").lower() not in {"127.0.0.1", "localhost", "::1", "postgres"}:
        raise SystemExit(
            "Отказ: допустимы только локальная PostgreSQL или сервис postgres в изолированной сети."
        )
    return url.render_as_string(hide_password=False)


def make_sessions(
    conn: psycopg.Connection,
    users: list[dict[str, object]],
    csrf_secret: bytes,
    now: datetime,
) -> list[dict[str, object]]:
    rows = []
    sessions = []
    expires_at = now + timedelta(days=7)
    for user in users:
        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_session_token(raw_token)
        csrf_token = sign_csrf_token(
            generate_csrf_token(),
            csrf_secret,
            scope=f"session:{token_hash}",
        )
        rows.append(
            (
                uuid.uuid4(),
                user["id"],
                token_hash,
                now,
                expires_at,
            )
        )
        sessions.append(
            {
                "user_id": str(user["id"]),
                "email": user["email"],
                "display_name": user["display_name"],
                "session_token": raw_token,
                "cookie_header": (f"brighttodo_session={raw_token}; brighttodo_csrf={csrf_token}"),
                "session_cookie": f"brighttodo_session={raw_token}",
                "csrf_token": csrf_token,
            }
        )
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO user_sessions (id, user_id, token_hash, created_at, expires_at) "
            "VALUES (%s, %s, %s, %s, %s)",
            rows,
        )
    return sessions


def seed_database(
    database_url: str,
    *,
    sizes: tuple[int, ...] = PROFILE_SIZES,
    workers: int = WORKER_COUNT,
    observers: int = OBSERVER_COUNT,
    random_seed: int = 20261219,
) -> dict[str, object]:
    conninfo = ensure_safe_database(database_url)
    csrf_secret_value = os.environ.get("CSRF_SECRET", "").encode("utf-8")
    if len(csrf_secret_value) < 32:
        raise SystemExit("Отказ: для seed нужен CSRF_SECRET не короче 32 байт.")
    rnd = random.Random(random_seed)
    now = datetime.now(UTC).replace(microsecond=0)
    password_hash = hash_password(PERF_PASSWORD)
    started = time.perf_counter()

    with psycopg.connect(conninfo) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE TABLE users, companies, company_members, company_roles, "
                "company_role_permissions, company_invitations, user_sessions, "
                "projects, project_members, boards, board_columns, tasks, task_events "
                "RESTART IDENTITY CASCADE"
            )

        owner_id = uid("user", "owner")
        manager_id = uid("user", "manager")
        employee_id = uid("user", "employee")
        viewer_id = uid("user", "viewer")
        observer_b_id = uid("user", "observer-b")

        def insert_user(user_id: uuid.UUID, email: str, display_name: str, created: datetime):
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, email, password_hash, display_name, created_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (user_id, email, password_hash, display_name, created),
                )

        insert_user(
            owner_id, "perf-owner@example.com", "Владелец Performance", now - timedelta(days=120)
        )
        insert_user(
            manager_id,
            "perf-manager@example.com",
            "Менеджер Performance",
            now - timedelta(days=110),
        )
        insert_user(
            employee_id,
            "perf-employee@example.com",
            "Сотрудник Performance",
            now - timedelta(days=100),
        )
        insert_user(
            viewer_id,
            "perf-viewer@example.com",
            "Наблюдатель Performance",
            now - timedelta(days=90),
        )
        insert_user(
            observer_b_id,
            "perf-observer-b@example.com",
            "Наблюдатель компании B",
            now - timedelta(days=80),
        )

        worker_users: list[dict[str, object]] = []
        for index in range(1, workers + 1):
            user_id = uid("user", f"worker-{index:03d}")
            email = f"perf-worker-{index:03d}@example.com"
            display_name = f"Участник нагрузки {index:03d}"
            insert_user(user_id, email, display_name, now - timedelta(days=70 - index % 30))
            worker_users.append({"id": user_id, "email": email, "display_name": display_name})

        observer_users: list[dict[str, object]] = []
        for index in range(1, observers + 1):
            user_id = uid("user", f"observer-{index:02d}")
            email = f"perf-observer-{index:02d}@example.com"
            display_name = f"Наблюдатель {index:02d}"
            insert_user(user_id, email, display_name, now - timedelta(days=60))
            observer_users.append({"id": user_id, "email": email, "display_name": display_name})

        def create_company(
            key: str,
            name: str,
            description: str,
            owner_user_id: uuid.UUID,
            extra_members: list[tuple[uuid.UUID, str]],
        ) -> dict[str, object]:
            company_id = uid("company", key)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO companies "
                    "(id, name, description, owner_id, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (company_id, name, description, owner_user_id, now - timedelta(days=140), now),
                )
            roles: dict[str, uuid.UUID] = {}
            for role_key in SYSTEM_ROLE_ORDER:
                role_id = uid("role", f"{key}:{role_key}")
                roles[role_key] = role_id
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO company_roles (id, company_id, name, system_key, created_at) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (role_id, company_id, STANDARD_ROLE_NAMES[role_key], role_key, now),
                    )
                    cur.executemany(
                        "INSERT INTO company_role_permissions (role_id, permission) "
                        "VALUES (%s, %s)",
                        [
                            (role_id, permission)
                            for permission in sorted(STANDARD_ROLE_PERMISSIONS[role_key])
                        ],
                    )
            member_ids: dict[str, uuid.UUID] = {}
            joined = now - timedelta(days=120)

            def add_member(member_key: str, user_id: uuid.UUID, role_key: str, joined_at: datetime):
                member_id = uid("member", f"{key}:{member_key}")
                member_ids[member_key] = member_id
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO company_members (company_id, id, user_id, role_id, joined_at) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (company_id, member_id, user_id, roles[role_key], joined_at),
                    )
                return member_id

            add_member("owner", owner_user_id, "owner", joined)
            for member_key, role_key, user_id in extra_members:
                add_member(member_key, user_id, role_key, joined + timedelta(days=1))
            return {
                "id": company_id,
                "name": name,
                "roles": roles,
                "members": member_ids,
            }

        main_company_members: list[tuple[str, str, uuid.UUID]] = [
            ("manager", "manager", manager_id),
            ("employee", "employee", employee_id),
            ("viewer", "viewer", viewer_id),
        ]
        for index, worker in enumerate(worker_users, 1):
            main_company_members.append((f"worker-{index:03d}", "manager", worker["id"]))
        for index, observer in enumerate(observer_users, 1):
            main_company_members.append((f"observer-{index:02d}", "viewer", observer["id"]))

        main_company = create_company(
            "company-main",
            "Performance Company A",
            "Основная синтетическая компания для нагрузочных измерений.",
            owner_id,
            main_company_members,
        )
        second_company = create_company(
            "company-b",
            "Performance Company B",
            "Вторая компания для проверки списков и изоляции.",
            owner_id,
            [("observer-b", "viewer", observer_b_id)],
        )
        main_members = main_company["members"]
        assert isinstance(main_members, dict)
        all_assignee_members = [
            main_members["owner"],
            main_members["manager"],
            main_members["employee"],
        ] + [main_members[f"worker-{index:03d}"] for index in range(1, min(workers, 15) + 1)]

        board_projects: dict[str, dict[str, object]] = {}

        def create_board_project(
            profile_key: str,
            company: dict[str, object],
            project_name: str,
            task_count: int,
            company_key: str,
            assignee_members: list[uuid.UUID],
            description: str,
        ) -> dict[str, object]:
            project_id = uid("project", f"{company_key}:{profile_key}")
            board_id = uid("board", f"{company_key}:{profile_key}")
            company_id = company["id"]
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO projects (id, company_id, name, description, visibility, "
                    "created_by, created_at, updated_at, archived_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        project_id,
                        company_id,
                        project_name,
                        description,
                        "open",
                        owner_id,
                        now - timedelta(days=100),
                        now,
                        None,
                    ),
                )
                cur.execute(
                    "INSERT INTO boards (id, project_id, version, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (board_id, project_id, 1, now - timedelta(days=100), now),
                )
            column_names = (
                ("todo", "Нужно сделать", False),
                ("progress", "В работе", False),
                ("review", "На проверке", False),
                ("done", "Готово", True),
            )
            columns: dict[str, dict[str, object]] = {}
            for position, (col_key, col_name, is_completed) in enumerate(column_names):
                col_id = uid("column", f"{company_key}:{profile_key}:{col_key}")
                columns[col_key] = {
                    "id": col_id,
                    "name": col_name,
                    "position": position,
                    "is_completed": is_completed,
                }
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO board_columns (id, board_id, name, position, is_completed, "
                        "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (
                            col_id,
                            board_id,
                            col_name,
                            position,
                            is_completed,
                            now - timedelta(days=100),
                            now,
                        ),
                    )

            shares = (0.35, 0.35, 0.20, 0.10)
            keys = ["todo", "progress", "review", "done"]
            counts = [int(task_count * share) for share in shares]
            counts[0] += task_count - sum(counts)
            column_positions = {key: 0 for key in keys}
            task_rows = []
            event_rows = []
            sample_task_ids: list[str] = []
            for index in range(1, task_count + 1):
                if index <= counts[0]:
                    col_key = "todo"
                elif index <= counts[0] + counts[1]:
                    col_key = "progress"
                elif index <= counts[0] + counts[1] + counts[2]:
                    col_key = "review"
                else:
                    col_key = "done"
                col = columns[col_key]
                position = column_positions[col_key]
                column_positions[col_key] += 1
                task_id = uid("task", f"{company_key}:{profile_key}:{index}")
                if index <= 10:
                    sample_task_ids.append(str(task_id))
                action = ACTIONS[(index + rnd.randrange(len(ACTIONS))) % len(ACTIONS)]
                topic = TOPICS[(index * 3 + rnd.randrange(len(TOPICS))) % len(TOPICS)]
                title = f"{action} {topic} ({profile_key} #{index})"
                if len(title) > 150:
                    title = title[:147] + "..."
                part_count = 1 + rnd.randrange(3)
                description = " ".join(rnd.sample(DESCRIPTION_PARTS, part_count))
                creator_id = rnd.choice([owner_id, manager_id, employee_id])
                if rnd.random() < 0.55 and assignee_members:
                    assignee_id = rnd.choice(assignee_members)
                else:
                    assignee_id = None
                priority = rnd.choices(PRIORITIES, weights=[20, 45, 25, 10], k=1)[0]
                if rnd.random() < 0.25:
                    due_date = None
                else:
                    due_date = date(2026, 12, 19) + timedelta(days=rnd.randint(-20, 30))
                created_at = now - timedelta(
                    hours=task_count - index + 24, minutes=rnd.randint(0, 55)
                )
                updated_at = created_at + timedelta(minutes=rnd.randint(0, 300))
                completed_at = updated_at if col_key == "done" else None
                task_rows.append(
                    (
                        task_id,
                        board_id,
                        col["id"],
                        title,
                        description,
                        creator_id,
                        assignee_id,
                        priority,
                        due_date,
                        position,
                        1,
                        created_at,
                        updated_at,
                        completed_at,
                        None,
                    )
                )
                event_rows.append(
                    (
                        uid("event", f"{company_key}:{profile_key}:{index}:created"),
                        task_id,
                        creator_id,
                        "created",
                        created_at,
                        Jsonb({"title": title}),
                    )
                )
                if index <= 5 or index % 11 == 0:
                    event_rows.append(
                        (
                            uid("event", f"{company_key}:{profile_key}:{index}:updated"),
                            task_id,
                            creator_id,
                            "updated",
                            updated_at,
                            Jsonb({"priority": priority}),
                        )
                    )
                if index <= 3:
                    event_rows.append(
                        (
                            uid("event", f"{company_key}:{profile_key}:{index}:assigned"),
                            task_id,
                            owner_id,
                            "assignee_changed",
                            updated_at + timedelta(minutes=1),
                            Jsonb(
                                {"assignee_member_id": str(assignee_id) if assignee_id else None}
                            ),
                        )
                    )

            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO tasks (id, board_id, column_id, title, description, creator_id, "
                    "assignee_member_id, priority, due_date, position, version, created_at, "
                    "updated_at, completed_at, archived_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    task_rows,
                )
                cur.executemany(
                    "INSERT INTO task_events "
                    "(id, task_id, actor_id, event_type, created_at, changes) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    event_rows,
                )
            return {
                "project_id": str(project_id),
                "board_id": str(board_id),
                "task_count": task_count,
                "columns": {key: str(value["id"]) for key, value in columns.items()},
                "column_counts": dict(zip(keys, counts, strict=True)),
                "sample_task_ids": sample_task_ids,
                "board_version": 1,
            }

        for size in sizes:
            board_projects[str(size)] = create_board_project(
                str(size),
                main_company,
                f"Performance {size}",
                size,
                "company-main",
                all_assignee_members,
                f"Доска производительности на {size} задач.",
            )
        board_projects["company_b_100"] = create_board_project(
            "company-b-100",
            second_company,
            "Performance Company B 100",
            EXTRA_PROJECT_SIZE,
            "company-b",
            [second_company["members"]["owner"], second_company["members"]["observer-b"]],
            "Доска второй компании для проверки изоляции и списков.",
        )

        session_users: list[dict[str, object]] = [
            {
                "id": owner_id,
                "email": "perf-owner@example.com",
                "display_name": "Владелец Performance",
            },
            {
                "id": manager_id,
                "email": "perf-manager@example.com",
                "display_name": "Менеджер Performance",
            },
            {
                "id": employee_id,
                "email": "perf-employee@example.com",
                "display_name": "Сотрудник Performance",
            },
            {
                "id": viewer_id,
                "email": "perf-viewer@example.com",
                "display_name": "Наблюдатель Performance",
            },
        ]
        session_users.extend(worker_users)
        session_users.extend(observer_users)
        sessions = make_sessions(conn, session_users, csrf_secret_value, now)
        by_email = {session["email"]: session for session in sessions}
        worker_sessions = [by_email[worker["email"]] for worker in worker_users]
        observer_sessions = [by_email[observer["email"]] for observer in observer_users]
        second_members = second_company["members"]
        assert isinstance(second_members, dict)
        accounts = {
            "owner": by_email["perf-owner@example.com"],
            "manager": by_email["perf-manager@example.com"],
            "employee": by_email["perf-employee@example.com"],
            "viewer": by_email["perf-viewer@example.com"],
            "owner_company_b": by_email["perf-owner@example.com"],
            "workers": worker_sessions,
            "observers": observer_sessions,
        }
        member_ids = {
            "owner": str(main_members["owner"]),
            "manager": str(main_members["manager"]),
            "employee": str(main_members["employee"]),
            "viewer": str(main_members["viewer"]),
        }
        state = {
            "generated_at": now.isoformat(),
            "counts": {
                "companies": 2,
                "projects": len(board_projects),
                "users": len(session_users) + 1,
                "sessions": len(sessions),
                "boards": {key: value["task_count"] for key, value in board_projects.items()},
                "tasks_total": sum(value["task_count"] for value in board_projects.values()),
            },
            "companies": {
                "main": {
                    "id": str(main_company["id"]),
                    "name": main_company["name"],
                    "owner_member_id": member_ids["owner"],
                },
                "secondary": {
                    "id": str(second_company["id"]),
                    "name": second_company["name"],
                    "owner_member_id": str(second_members["owner"]),
                },
            },
            "member_ids": member_ids,
            "projects": board_projects,
            "accounts": accounts,
        }
    elapsed = time.perf_counter() - started
    print(
        f"Seed готов за {elapsed:.2f} с: компаний 2, проектов {len(board_projects)}, "
        f"пользователей {len(session_users) + 1}, сессий {len(sessions)}, "
        f"задач {state['counts']['tasks_total']}"
    )
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description="Подготовка синтетических данных BrightToDo")
    parser.add_argument("--output", default=os.environ.get("PERFORMANCE_STATE_FILE", ""))
    parser.add_argument("--sizes", default="25,100,500,1000,3000")
    parser.add_argument("--workers", type=int, default=WORKER_COUNT)
    parser.add_argument("--observers", type=int, default=OBSERVER_COUNT)
    parser.add_argument("--random-seed", type=int, default=20261219)
    args = parser.parse_args()
    database_url = os.environ.get("PERFORMANCE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Не задан DATABASE_URL/PERFORMANCE_DATABASE_URL.")
    sizes = tuple(int(part.strip()) for part in args.sizes.split(",") if part.strip())
    state = seed_database(
        database_url,
        sizes=sizes,
        workers=args.workers,
        observers=args.observers,
        random_seed=args.random_seed,
    )
    if not args.output:
        raise SystemExit("Укажите --output или PERFORMANCE_STATE_FILE для файла состояния.")
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    finally:
        try:
            os.chmod(output_path, 0o600)
        except OSError:
            pass
    print(f"Состояние сохранено: {output_path}")


if __name__ == "__main__":
    main()
