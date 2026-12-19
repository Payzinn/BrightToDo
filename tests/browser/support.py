import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
import psycopg
from sqlalchemy.engine import make_url

PASSWORD = "Тестовый пароль BrightToDo 2026"


def csrf_from_html(text: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    assert match is not None, "csrf token not found"
    return match.group(1)


def meta_csrf_from_html(text: str) -> str:
    match = re.search(r'<meta name="csrf-token" content="([^"]+)"', text)
    assert match is not None, "meta csrf token not found"
    return match.group(1)


def psycopg_dsn(database_url: str) -> str:
    parsed = make_url(database_url)
    if parsed.drivername == "postgresql+psycopg":
        parsed = parsed.set(drivername="postgresql")
    return parsed.render_as_string(hide_password=False)


def register_user(base_url: str, email: str, display_name: str) -> None:
    with httpx.Client(base_url=base_url, follow_redirects=False, timeout=10) as client:
        page = client.get("/register")
        csrf = csrf_from_html(page.text)
        response = client.post(
            "/register",
            data={
                "csrf_token": csrf,
                "email": email,
                "display_name": display_name,
                "password": PASSWORD,
                "password_confirmation": PASSWORD,
            },
        )
        assert response.status_code == 303, response.text


def api_login(base_url: str, email: str) -> tuple[httpx.Client, str]:
    client = httpx.Client(base_url=base_url, follow_redirects=False, timeout=10)
    page = client.get("/login")
    csrf = csrf_from_html(page.text)
    response = client.post(
        "/login",
        data={"csrf_token": csrf, "email": email, "password": PASSWORD},
    )
    assert response.status_code == 303, response.text
    dashboard = client.get("/dashboard")
    assert dashboard.status_code == 200
    return client, meta_csrf_from_html(dashboard.text)


def _invite_member(
    owner_client: httpx.Client,
    company_id: str,
    role_label: str,
    email: str,
    display_name: str,
) -> None:
    page = owner_client.get(f"/companies/{company_id}?section=invitations")
    assert page.status_code == 200
    roles_match = re.search(
        r'<select id="invite_role" name="role_id" required>(.*?)</select>',
        page.text,
        re.DOTALL,
    )
    assert roles_match is not None
    options = re.findall(
        r'<option value="([^"]+)"[^>]*>\s*([^<]+?)\s*</option>', roles_match.group(1)
    )
    role_id = next(oid for oid, label in options if role_label in label)
    response = owner_client.post(
        f"/companies/{company_id}/invitations",
        data={"csrf_token": csrf_from_html(page.text), "role_id": role_id},
    )
    assert response.status_code == 303, response.text
    page_with_invite = owner_client.get(f"/companies/{company_id}?invitation_created=1")
    link_match = re.search(r'value="(http://[^"]+/invitations/[^"]+)"', page_with_invite.text)
    assert link_match is not None, "invitation link not found"
    link_path = urlsplit(link_match.group(1)).path
    register_user(owner_client.base_url.__str__().rstrip("/"), email, display_name)
    with httpx.Client(
        base_url=str(owner_client.base_url).rstrip("/"), follow_redirects=False, timeout=10
    ) as member_client:
        login_page = member_client.get("/login")
        login_csrf = csrf_from_html(login_page.text)
        login_response = member_client.post(
            "/login",
            data={"csrf_token": login_csrf, "email": email, "password": PASSWORD},
        )
        assert login_response.status_code == 303
        invite_page = member_client.get(link_path)
        assert invite_page.status_code == 200
        token = link_path.rsplit("/", 1)[1]
        accept = member_client.post(
            "/invitations/accept",
            data={"csrf_token": csrf_from_html(invite_page.text), "token": token},
        )
        assert accept.status_code == 303, accept.text


@dataclass(frozen=True)
class Workspace:
    base_url: str
    suffix: str
    company_id: str
    company_name: str
    project_id: str
    project_name: str
    board_id: str
    owner_email: str
    manager_email: str
    employee_email: str
    viewer_email: str
    owner_member_id: str
    manager_member_id: str
    employee_member_id: str
    viewer_member_id: str
    viewer_role_id: str
    manager_role_id: str
    employee_role_id: str
    todo_id: str
    progress_id: str
    review_id: str
    done_id: str
    task_edit_id: str
    task_move_id: str
    task_progress_id: str


def bootstrap_workspace(base_url: str, database_url: str) -> Workspace:
    suffix = uuid.uuid4().hex[:8]
    company_name = f"Компания {suffix}"
    project_name = f"Проект {suffix}"
    owner_email = f"owner-browser-{suffix}@example.com"
    manager_email = f"manager-browser-{suffix}@example.com"
    employee_email = f"employee-browser-{suffix}@example.com"
    viewer_email = f"viewer-browser-{suffix}@example.com"
    register_user(base_url, owner_email, "Алексей Морозов")
    owner_client, owner_csrf = api_login(base_url, owner_email)
    try:
        page = owner_client.get("/companies/new")
        assert page.status_code == 200
        response = owner_client.post(
            "/companies",
            data={
                "csrf_token": csrf_from_html(page.text),
                "name": company_name,
                "description": "Компания для браузерных тестов.",
            },
        )
        assert response.status_code == 303, response.text
        company_id = response.headers["location"].rsplit("/", 1)[1]
        _invite_member(owner_client, company_id, "Менеджер", manager_email, "Мария Менеджер")
        _invite_member(owner_client, company_id, "Сотрудник", employee_email, "Анна Соколова")
        _invite_member(owner_client, company_id, "Наблюдатель", viewer_email, "Виктор Орлов")

        with psycopg.connect(psycopg_dsn(database_url)) as conn:
            member_rows = conn.execute(
                """
                SELECT u.email, cm.id, cm.role_id, r.system_key
                FROM company_members cm
                JOIN users u ON u.id = cm.user_id
                JOIN company_roles r ON r.id = cm.role_id
                WHERE cm.company_id = %s
                """,
                (uuid.UUID(company_id),),
            ).fetchall()
            members = {
                email: (member_id, role_id, role_key)
                for email, member_id, role_id, role_key in member_rows
            }
            role_rows = conn.execute(
                "SELECT system_key, id FROM company_roles WHERE company_id = %s",
                (uuid.UUID(company_id),),
            ).fetchall()
            roles = {key: role_id for key, role_id in role_rows}
        assert owner_email in members
        owner_member_id = str(members[owner_email][0])
        manager_member_id = str(members[manager_email][0])
        employee_member_id = str(members[employee_email][0])
        viewer_member_id = str(members[viewer_email][0])

        project_response = owner_client.post(
            f"/api/v1/companies/{company_id}/projects",
            headers={"X-CSRF-Token": owner_csrf},
            json={
                "name": project_name,
                "description": "Описание проекта для браузерных тестов.",
                "visibility": "open",
            },
        )
        assert project_response.status_code == 201, project_response.text
        project_id = project_response.json()["id"]
        board = owner_client.get(f"/api/v1/projects/{project_id}/board").json()
        columns = {column["name"]: column["id"] for column in board["columns"]}
        todo_id = columns["Нужно сделать"]
        progress_id = columns["В работе"]
        review_id = columns["На проверке"]
        done_id = columns["Готово"]

        def create_task(payload: dict) -> str:
            resp = owner_client.post(
                f"/api/v1/projects/{project_id}/tasks",
                headers={"X-CSRF-Token": owner_csrf},
                json=payload,
            )
            assert resp.status_code == 201, resp.text
            return resp.json()["id"]

        task_edit_id = create_task(
            {
                "title": "Задача для редактирования",
                "description": "Исходное описание для редактирования.",
                "column_id": todo_id,
                "priority": "high",
                "due_date": "2026-12-30",
                "assignee_member_id": employee_member_id,
            }
        )
        task_move_id = create_task(
            {
                "title": "Вторая задача",
                "description": "Вторая задача доски.",
                "column_id": todo_id,
                "priority": "normal",
            }
        )
        task_progress_id = create_task(
            {
                "title": "Задача в работе",
                "description": "Задача в колонке В работе.",
                "column_id": progress_id,
                "priority": "urgent",
                "due_date": "2026-12-28",
                "assignee_member_id": owner_member_id,
            }
        )
        return Workspace(
            base_url=base_url,
            suffix=suffix,
            company_id=company_id,
            company_name=company_name,
            project_id=project_id,
            project_name=project_name,
            board_id=board["id"],
            owner_email=owner_email,
            manager_email=manager_email,
            employee_email=employee_email,
            viewer_email=viewer_email,
            owner_member_id=owner_member_id,
            manager_member_id=manager_member_id,
            employee_member_id=employee_member_id,
            viewer_member_id=viewer_member_id,
            viewer_role_id=str(roles["viewer"]),
            manager_role_id=str(roles["manager"]),
            employee_role_id=str(roles["employee"]),
            todo_id=todo_id,
            progress_id=progress_id,
            review_id=review_id,
            done_id=done_id,
            task_edit_id=task_edit_id,
            task_move_id=task_move_id,
            task_progress_id=task_progress_id,
        )
    finally:
        owner_client.close()


def login_browser(page, base_url: str, email: str) -> None:
    page.goto(f"{base_url}/login", wait_until="networkidle")
    page.fill("#email", email)
    page.fill("#password", PASSWORD)
    page.click('form[action="/login"] button[type="submit"]')
    page.wait_for_url("**/dashboard")
    page.wait_for_load_state("networkidle")


def open_project(page, workspace: Workspace, email: str | None = None) -> None:
    if email is not None:
        login_browser(page, workspace.base_url, email)
    page.goto(f"{workspace.base_url}/projects/{workspace.project_id}", wait_until="networkidle")
    page.wait_for_selector(".board-column")
    page.wait_for_function(
        "() => document.body.dataset.realtimeState === 'connected'", timeout=8000
    )


@contextmanager
def api_session(base_url: str, email: str):
    client, csrf = api_login(base_url, email)
    try:
        yield client, csrf
    finally:
        client.close()


def wait_toast(page, text: str, timeout: int = 5000):
    toast = page.locator(".toast", has_text=text).last
    toast.wait_for(state="visible", timeout=timeout)
    return toast.inner_text()


def make_context(
    browser,
    *,
    viewport: dict[str, int] | None = None,
    mobile: bool = False,
    touch: bool = False,
    java_script_enabled: bool = True,
):
    return browser.new_context(
        viewport=viewport or {"width": 1366, "height": 768},
        locale="ru-RU",
        has_touch=touch,
        is_mobile=mobile,
        java_script_enabled=java_script_enabled,
    )


def card_locator(page, task_id: str):
    return page.locator(f'.task-card[data-task-id="{task_id}"]')


def wait_card_title(page, task_id: str, title: str, timeout: int = 8000) -> None:
    page.wait_for_function(
        """([id, title]) => {
            const card = document.querySelector(`.task-card[data-task-id="${id}"]`);
            return card && card.querySelector('.task-card-title')?.textContent === title;
        }""",
        arg=[task_id, title],
        timeout=timeout,
    )


def drag_task_to_column(page, task_id: str, column_id: str, *, position: int = 0) -> None:
    card = card_locator(page, task_id)
    grip = card.locator("[data-drag-handle]")
    grip_box = grip.bounding_box()
    column = page.locator(f'.board-column[data-column-id="{column_id}"]')
    column_box = column.bounding_box()
    assert grip_box is not None and column_box is not None
    cards = column.locator(".task-card:not(.is-filtered)")
    count = cards.count()
    if position < count:
        target_box = cards.nth(position).bounding_box()
        assert target_box is not None
        target_x = target_box["x"] + target_box["width"] / 2
        target_y = target_box["y"] + 8
    else:
        tasks_box = column.locator("[data-column-tasks]").bounding_box()
        assert tasks_box is not None
        target_x = column_box["x"] + column_box["width"] / 2
        target_y = (
            tasks_box["y"] + 14
            if count == 0
            else min(
                cards.nth(count - 1).bounding_box()["y"]
                + cards.nth(count - 1).bounding_box()["height"]
                + 8,
                tasks_box["y"] + tasks_box["height"] - 3,
            )
        )
    start_x = grip_box["x"] + grip_box["width"] / 2
    start_y = grip_box["y"] + grip_box["height"] / 2
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(start_x + 16, start_y + 8, steps=3)
    page.mouse.move(target_x, target_y, steps=8)
    page.wait_for_timeout(80)
    page.mouse.up()


def drag_task_before(page, task_id: str, target_task_id: str) -> None:
    card = card_locator(page, task_id)
    grip_box = card.locator("[data-drag-handle]").bounding_box()
    target_box = card_locator(page, target_task_id).bounding_box()
    assert grip_box is not None and target_box is not None
    start_x = grip_box["x"] + grip_box["width"] / 2
    start_y = grip_box["y"] + grip_box["height"] / 2
    target_x = target_box["x"] + target_box["width"] / 2
    target_y = target_box["y"] + 6
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(start_x + 16, start_y + 8, steps=3)
    page.mouse.move(target_x, target_y, steps=8)
    page.wait_for_timeout(80)
    page.mouse.up()


def assert_no_horizontal_overflow(page) -> None:
    assert page.evaluate(
        """() => document.documentElement.scrollWidth <= window.innerWidth + 1
            && document.body.scrollWidth <= window.innerWidth + 1"""
    )
