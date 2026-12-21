import uuid

from app.core.text import pluralize_ru
from tests import project_support as support


def test_russian_pluralization_for_limit_messages() -> None:
    forms = ("активная задача", "активные задачи", "активных задач")
    assert [pluralize_ru(value, *forms) for value in (1, 2, 5, 11, 21)] == [
        "активная задача",
        "активные задачи",
        "активных задач",
        "активных задач",
        "активная задача",
    ]
    assert pluralize_ru(22, *forms) == "активные задачи"
    assert pluralize_ru(24, *forms) == "активные задачи"
    assert pluralize_ru(25, *forms) == "активных задач"
    assert pluralize_ru(101, *forms) == "активная задача"
    assert pluralize_ru(111, *forms) == "активных задач"
    assert pluralize_ru(112, *forms) == "активных задач"
    assert pluralize_ru(121, *forms) == "активная задача"


def test_history_stores_and_returns_full_long_description(
    project_database: str,
    run_async,
) -> None:
    async def scenario() -> None:
        owner = await support._create_user(project_database, "e08b3-history@example.com")
        long_created = "Первое длинное описание задачи. " * 12
        long_updated = "Второе длинное описание задачи после правки. " * 12
        async with support._client() as client:
            csrf = await support._login_client(client, owner.email)
            company_id = await support._create_company(client, csrf, "Компания истории")
            project = await support._create_project(client, csrf, company_id, "Проект истории")
            project_id = uuid.UUID(project["id"])
            board = await support._get_board(client, project_id)
            created = await support._create_task(
                client,
                csrf,
                project_id,
                "Задача с длинной историей",
                column_id=board["columns"][0]["id"],
                description=long_created,
            )
            assert created.status_code == 201
            task_id = created.json()["id"]
            updated = await client.patch(
                f"/api/v1/tasks/{task_id}",
                headers=support._headers(csrf),
                json={
                    "description": long_updated,
                    "expected_task_version": created.json()["version"],
                },
            )
            assert updated.status_code == 200

            history = await client.get(f"/api/v1/tasks/{task_id}/history")
            assert history.status_code == 200
            saved_descriptions = [
                item["changes"]["description"]
                for item in history.json()["items"]
                if item["event_type"] in {"created", "updated"} and "description" in item["changes"]
            ]
            assert long_created in saved_descriptions
            assert long_updated in saved_descriptions

            page = await client.get(f"/tasks/{task_id}")
            assert page.status_code == 200
            assert long_created in page.text
            assert long_updated in page.text
            assert "Показать полностью" in page.text
            assert "Свернуть" in page.text
            assert "…" in page.text

    run_async(scenario())
