import json
import re
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import func, insert, select

from app.main import app
from app.modules.boards.models import Board, BoardColumn
from app.modules.tasks.models import Task
from tests import project_support as support


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
        base_url="http://test",
    )


def _csrf(response: httpx.Response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match is not None, response.text
    return match.group(1)


def test_body_limit_boundary_json_413_and_unknown_length_chunked(
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "128")

    async def scenario() -> None:
        # Неизвестная длина (потоковые чанки): читается только необходимая часть.
        yielded_chunks = 0

        async def huge_chunked_body():
            nonlocal yielded_chunks
            for _ in range(100):
                yielded_chunks += 1
                yield b"x" * 60

        async with _client() as client:
            chunked = await client.post(
                "/api/v1/users/me",
                headers={"Content-Type": "application/json"},
                content=huge_chunked_body(),
            )
            assert chunked.status_code == 413
            payload = chunked.json()
            assert "Слишком большой размер запроса" in payload["detail"]
            assert "MAX_JSON_BODY_BYTES" not in chunked.text
            assert yielded_chunks <= 4, yielded_chunks

            # Маленькое тело с неизвестной длиной не отклоняется как 413.
            async def small_chunked_body():
                yield b'{"ok":true}'

            small = await client.post(
                "/api/v1/users/me",
                headers={"Content-Type": "application/json"},
                content=small_chunked_body(),
            )
            assert small.status_code != 413

            # Точная граница Content-Length допускается, на 1 байт больше — 413.
            exact_padding = "x" * (128 - len('{"padding":""}'))
            exact = '{"padding":"' + exact_padding + '"}'
            assert len(exact.encode()) == 128
            boundary = await client.post(
                "/api/v1/users/me",
                headers={"Content-Type": "application/json"},
                content=exact.encode(),
            )
            assert boundary.status_code != 413
            too_large = await client.post(
                "/api/v1/users/me",
                headers={"Content-Type": "application/json"},
                content=(exact + " ").encode(),
            )
            assert too_large.status_code == 413
            assert "Слишком большой размер запроса" in too_large.json()["detail"]

    run_async(scenario())


def test_body_limit_blocks_oversized_api_request_before_parsing_and_creation(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "512")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "body-owner@example.com")
        async with _client() as client:
            csrf = await support._login_client(client, owner.email)
            company = await support._create_company(client, csrf, "Body Co")
            project = await support._create_project(client, csrf, company, "Body Project")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            todo_id = board["columns"][0]["id"]

            base = {
                "title": "Boundary task",
                "column_id": todo_id,
                "priority": "normal",
                "description": "",
            }
            padding_length = 512 - len(
                json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode()
            )
            base["description"] = "x" * padding_length
            exact_body = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode()
            assert len(exact_body) == 512
            created = await client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers={**support._headers(csrf), "Content-Type": "application/json"},
                content=exact_body,
            )
            assert created.status_code == 201, created.text
            first_id = created.json()["id"]

            base["title"] = "Too large task"
            base["description"] = "x" * (padding_length + 1)
            large_body = json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode()
            assert len(large_body) > 512
            blocked = await client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers={**support._headers(csrf), "Content-Type": "application/json"},
                content=large_body,
            )
            assert blocked.status_code == 413
            assert blocked.headers["content-type"].startswith("application/json")
            assert "Слишком большой размер запроса" in blocked.json()["detail"]
            assert "MAX_JSON_BODY_BYTES" not in blocked.text

            async with support._db_session(project_database) as db:
                count = int((await db.execute(select(func.count()).select_from(Task))).scalar_one())
                row = await db.get(Task, uuid.UUID(first_id))
                assert count == 1
                assert row is not None and row.title == "Boundary task"

    run_async(scenario())


def test_body_limit_does_not_break_forms_static_health_or_large_responses(
    project_database: str,
    monkeypatch: pytest.MonkeyPatch,
    run_async,
) -> None:
    monkeypatch.setenv("MAX_JSON_BODY_BYTES", "1024")

    async def scenario() -> None:
        owner = await support._create_user(project_database, "form-owner@example.com")
        async with _client() as client:
            login_page = await client.get("/login")
            assert login_page.status_code == 200
            assert len(login_page.text) > 1024  # ответы не ограничиваются лимитом тела
            logged_in = await client.post(
                "/login",
                data={
                    "csrf_token": _csrf(login_page),
                    "email": owner.email,
                    "password": support.PASSWORD,
                },
            )
            assert logged_in.status_code == 303, logged_in.text
            dashboard = await client.get("/dashboard")
            assert dashboard.status_code == 200
            csrf = _csrf(dashboard)
            company_response = await client.post(
                "/companies",
                data={
                    "csrf_token": csrf,
                    "name": "Form Co",
                    "description": "Обычная форма меньше лимита",
                },
            )
            assert company_response.status_code == 303, company_response.text
            company_id = uuid.UUID(company_response.headers["location"].rsplit("/", 1)[1])
            project = await support._create_project(client, csrf, company_id, "Large Board")
            project_id = uuid.UUID(project["id"])
            async with support._db_session(project_database) as db:
                board = (
                    await db.execute(select(Board).where(Board.project_id == project_id))
                ).scalar_one()
                column = (
                    await db.execute(
                        select(BoardColumn)
                        .where(BoardColumn.board_id == board.id)
                        .order_by(BoardColumn.position)
                        .limit(1)
                    )
                ).scalar_one()
                now = datetime.now(UTC)
                rows = [
                    {
                        "id": uuid.uuid4(),
                        "board_id": board.id,
                        "column_id": column.id,
                        "title": f"Response task {index:04d}",
                        "description": None,
                        "creator_id": owner.id,
                        "assignee_member_id": None,
                        "priority": "normal",
                        "due_date": None,
                        "position": index,
                        "version": 1,
                        "created_at": now,
                        "updated_at": now,
                        "completed_at": None,
                        "archived_at": None,
                    }
                    for index in range(100)
                ]
                await db.execute(insert(Task), rows)
                await db.commit()
            board_response = await client.get(f"/api/v1/projects/{project_id}/board")
            assert board_response.status_code == 200
            assert len(board_response.content) > 1024
            assert len(board_response.json()["columns"][0]["tasks"]) == 100

            oversized_form = await client.post(
                "/login",
                data={"csrf_token": csrf, "email": "a" * 2000, "password": "x"},
            )
            assert oversized_form.status_code == 413
            assert "Слишком большой размер запроса" in oversized_form.text
            assert oversized_form.headers["content-type"].startswith("text/html")

            health = await client.get("/health")
            assert health.status_code == 200
            static = await client.get("/static/css/style.css")
            assert static.status_code == 200

    run_async(scenario())
