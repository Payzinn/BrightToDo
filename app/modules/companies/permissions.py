from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from app.modules.companies.exceptions import UnknownPermissionError


class Permission(StrEnum):
    COMPANY_VIEW = "company.view"
    COMPANY_EDIT = "company.edit"

    MEMBER_VIEW = "member.view"
    MEMBER_INVITE = "member.invite"
    MEMBER_REMOVE = "member.remove"
    MEMBER_ASSIGN_ROLE = "member.assign_role"

    ROLE_VIEW = "role.view"
    ROLE_CREATE = "role.create"
    ROLE_EDIT = "role.edit"
    ROLE_DELETE = "role.delete"

    PROJECT_VIEW = "project.view"
    PROJECT_CREATE = "project.create"
    PROJECT_EDIT = "project.edit"
    PROJECT_DELETE = "project.delete"

    TASK_VIEW = "task.view"
    TASK_CREATE = "task.create"
    TASK_EDIT = "task.edit"
    TASK_DELETE = "task.delete"
    TASK_ASSIGN = "task.assign"
    TASK_MOVE = "task.move"
    TASK_MOVE_ASSIGNED = "task.move_assigned"
    TASK_COMMENT = "task.comment"


@dataclass(frozen=True)
class PermissionDefinition:
    key: Permission
    label: str
    description: str


@dataclass(frozen=True)
class PermissionGroup:
    key: str
    title: str
    permissions: tuple[PermissionDefinition, ...]


PERMISSION_GROUPS: tuple[PermissionGroup, ...] = (
    PermissionGroup(
        key="company",
        title="Компания",
        permissions=(
            PermissionDefinition(
                Permission.COMPANY_VIEW,
                "Просмотр компании",
                "Доступ к странице компании и её основным данным.",
            ),
            PermissionDefinition(
                Permission.COMPANY_EDIT,
                "Изменение настроек",
                "Изменение названия и описания компании.",
            ),
        ),
    ),
    PermissionGroup(
        key="members",
        title="Участники",
        permissions=(
            PermissionDefinition(
                Permission.MEMBER_VIEW, "Просмотр участников", "Просмотр состава компании."
            ),
            PermissionDefinition(
                Permission.MEMBER_INVITE,
                "Приглашение участников",
                "Создание и отзыв пригласительных ссылок.",
            ),
            PermissionDefinition(
                Permission.MEMBER_REMOVE,
                "Исключение участников",
                "Удаление участников из компании.",
            ),
            PermissionDefinition(
                Permission.MEMBER_ASSIGN_ROLE,
                "Назначение ролей",
                "Изменение роли участников компании.",
            ),
        ),
    ),
    PermissionGroup(
        key="roles",
        title="Роли и права",
        permissions=(
            PermissionDefinition(
                Permission.ROLE_VIEW, "Просмотр ролей", "Просмотр ролей и их прав."
            ),
            PermissionDefinition(
                Permission.ROLE_CREATE, "Создание ролей", "Создание пользовательских ролей."
            ),
            PermissionDefinition(
                Permission.ROLE_EDIT, "Изменение ролей", "Изменение названий и прав ролей."
            ),
            PermissionDefinition(
                Permission.ROLE_DELETE, "Удаление ролей", "Удаление неиспользуемых ролей."
            ),
        ),
    ),
    PermissionGroup(
        key="projects",
        title="Проекты",
        permissions=(
            PermissionDefinition(
                Permission.PROJECT_VIEW, "Просмотр проектов", "Просмотр доступных проектов."
            ),
            PermissionDefinition(
                Permission.PROJECT_CREATE, "Создание проектов", "Создание новых проектов."
            ),
            PermissionDefinition(
                Permission.PROJECT_EDIT, "Изменение проектов", "Редактирование проектов."
            ),
            PermissionDefinition(
                Permission.PROJECT_DELETE, "Удаление проектов", "Удаление проектов."
            ),
        ),
    ),
    PermissionGroup(
        key="tasks",
        title="Задачи",
        permissions=(
            PermissionDefinition(
                Permission.TASK_VIEW, "Просмотр задач", "Просмотр доступных задач."
            ),
            PermissionDefinition(Permission.TASK_CREATE, "Создание задач", "Создание новых задач."),
            PermissionDefinition(Permission.TASK_EDIT, "Изменение задач", "Редактирование задач."),
            PermissionDefinition(Permission.TASK_DELETE, "Удаление задач", "Удаление задач."),
            PermissionDefinition(
                Permission.TASK_ASSIGN,
                "Назначение исполнителей",
                "Назначение и смена исполнителей задач.",
            ),
            PermissionDefinition(
                Permission.TASK_MOVE, "Перемещение задач", "Перемещение задач между колонками."
            ),
            PermissionDefinition(
                Permission.TASK_MOVE_ASSIGNED,
                "Перемещение назначенных задач",
                "Перемещение задач, назначенных текущему пользователю.",
            ),
            PermissionDefinition(
                Permission.TASK_COMMENT,
                "Комментирование задач",
                "Добавление комментариев к задачам.",
            ),
        ),
    ),
)

ALL_PERMISSIONS: frozenset[str] = frozenset(
    definition.key.value for group in PERMISSION_GROUPS for definition in group.permissions
)
PERMISSION_LABELS: dict[str, str] = {
    definition.key.value: definition.label
    for group in PERMISSION_GROUPS
    for definition in group.permissions
}

STANDARD_ROLE_NAMES: dict[str, str] = {
    "owner": "Владелец",
    "admin": "Администратор",
    "manager": "Менеджер",
    "employee": "Сотрудник",
    "viewer": "Наблюдатель",
}
SYSTEM_ROLE_ORDER: tuple[str, ...] = ("owner", "admin", "manager", "employee", "viewer")
STANDARD_ROLE_KEYS: frozenset[str] = frozenset(STANDARD_ROLE_NAMES)

STANDARD_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": ALL_PERMISSIONS,
    "admin": ALL_PERMISSIONS,
    "manager": frozenset(
        {
            Permission.COMPANY_VIEW.value,
            Permission.MEMBER_VIEW.value,
            Permission.PROJECT_VIEW.value,
            Permission.PROJECT_CREATE.value,
            Permission.PROJECT_EDIT.value,
            Permission.TASK_VIEW.value,
            Permission.TASK_CREATE.value,
            Permission.TASK_EDIT.value,
            Permission.TASK_ASSIGN.value,
            Permission.TASK_MOVE.value,
            Permission.TASK_MOVE_ASSIGNED.value,
            Permission.TASK_COMMENT.value,
        }
    ),
    "employee": frozenset(
        {
            Permission.COMPANY_VIEW.value,
            Permission.PROJECT_VIEW.value,
            Permission.TASK_VIEW.value,
            Permission.TASK_MOVE_ASSIGNED.value,
            Permission.TASK_COMMENT.value,
        }
    ),
    "viewer": frozenset(
        {
            Permission.COMPANY_VIEW.value,
            Permission.PROJECT_VIEW.value,
            Permission.TASK_VIEW.value,
        }
    ),
}


def validate_permissions(permissions: Iterable[str]) -> frozenset[str]:
    validated: set[str] = set()
    for permission in permissions:
        if not isinstance(permission, str) or permission not in ALL_PERMISSIONS:
            raise UnknownPermissionError("Указано неизвестное разрешение")
        validated.add(permission)
    return frozenset(validated)


def has_permission(permissions: Iterable[str], permission: str) -> bool:
    if permission not in ALL_PERMISSIONS:
        return False
    return permission in set(permissions)


def permissions_are_strict_subset(
    permissions: Iterable[str],
    other_permissions: Iterable[str],
) -> bool:
    candidate = frozenset(permissions)
    other = frozenset(other_permissions)
    return candidate < other


def role_permission_labels(permissions: Iterable[str]) -> list[str]:
    return sorted(
        {
            PERMISSION_LABELS[permission]
            for permission in permissions
            if permission in PERMISSION_LABELS
        }
    )
