import { ApiError, apiRequest } from "./api.js";
import { initColumnDragAndDrop, initTaskDragAndDrop } from "./drag-drop.js";
import { createBoardFilters } from "./filters.js";
import { initTaskUI } from "./tasks.js";
import {
    bindModal,
    closeDialog,
    confirmDialog,
    formatShortDate,
    localTodayIso,
    openDialog,
    showToast,
} from "./ui.js";

const ICON_GRIP = `
<svg viewBox="0 0 20 20" width="16" height="16" aria-hidden="true" focusable="false">
    <circle cx="7" cy="5" r="1.5" fill="currentColor"/><circle cx="13" cy="5" r="1.5" fill="currentColor"/>
    <circle cx="7" cy="10" r="1.5" fill="currentColor"/><circle cx="13" cy="10" r="1.5" fill="currentColor"/>
    <circle cx="7" cy="15" r="1.5" fill="currentColor"/><circle cx="13" cy="15" r="1.5" fill="currentColor"/>
</svg>`;

const ICON_CALENDAR = `
<svg viewBox="0 0 24 24" width="12" height="12" aria-hidden="true" focusable="false">
    <path d="M8 2v4M16 2v4M3 10h18M5 4h14a2 2 0 012 2v14a2 2 0 01-2 2H5a2 2 0 01-2-2V6a2 2 0 012-2z" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
</svg>`;

const ICON_CHECK = `
<svg viewBox="0 0 24 24" width="12" height="12" aria-hidden="true" focusable="false">
    <path d="M20 6L9 17l-5-5" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
</svg>`;

const ICON_COMPLETED_COLUMN = `
<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true" focusable="false">
    <path d="M22 11.08V12a10 10 0 11-5.93-9.14M22 4L12 14.01l-3-3" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
</svg>`;

function createElement(tag, className, text) {
    const element = document.createElement(tag);
    if (className) {
        element.className = className;
    }
    if (text !== undefined && text !== null) {
        element.textContent = String(text);
    }
    return element;
}

function iconFromHtml(html) {
    const template = document.createElement("template");
    template.innerHTML = html.trim();
    return template.content.firstElementChild;
}

function redirectToLogin() {
    showToast("Сессия истекла. Войдите снова.", { type: "error", duration: 5000 });
    window.setTimeout(() => {
        window.location.assign("/login");
    }, 700);
}

function initialsFor(label) {
    const parts = String(label || "").trim().split(/\s+/).filter(Boolean);
    if (parts.length === 0) {
        return "–";
    }
    return parts
        .slice(0, 2)
        .map((part) => part.slice(0, 1).toLocaleUpperCase("ru-RU"))
        .join("");
}

export function initProjectBoard() {
    const dataElement = document.getElementById("project-board-data");
    if (!dataElement) {
        return;
    }
    let initial;
    try {
        initial = JSON.parse(dataElement.textContent || "{}");
    } catch {
        return;
    }
    if (!initial.boardId) {
        return;
    }
    const boardEl = document.querySelector("[data-board]");
    const scrollEl = document.querySelector("[data-board-scroll]");
    const workspace = document.querySelector("[data-project-workspace]") || boardEl?.parentElement;
    const toolbar = workspace ? workspace.querySelector(".board-toolbar") : null;
    if (!boardEl || !scrollEl) {
        return;
    }

    const state = {
        projectId: initial.projectId,
        boardId: initial.boardId,
        boardVersion: initial.boardVersion,
        projectArchived: Boolean(initial.projectArchived),
        permissions: initial.permissions || {},
        currentMemberId: initial.currentMemberId,
        members: Array.isArray(initial.members) ? initial.members : [],
        priorityLabels: initial.priorityLabels || {},
        columns: (initial.columns || []).map((column) => ({
            ...column,
            tasks: (column.tasks || []).map((task) => ({ ...task })),
        })),
        pendingTaskIds: new Set(),
        pendingColumnIds: new Set(),
        busy: false,
        dragging: false,
    };

    const findTask = (taskId) => {
        for (const column of state.columns) {
            const found = column.tasks.find((task) => task.id === taskId);
            if (found) {
                return found;
            }
        }
        return null;
    };

    const findColumn = (columnId) => state.columns.find((column) => column.id === columnId) || null;

    const findColumnIndex = (columnId) =>
        state.columns.findIndex((column) => column.id === columnId);

    const memberLabel = (memberId) => {
        if (!memberId) {
            return null;
        }
        const member = state.members.find((item) => item.id === memberId);
        return member ? member.label : null;
    };

    const canCreateTask = () => Boolean(state.permissions.createTask && !state.projectArchived);
    const canManageColumns = () =>
        Boolean(state.permissions.manageColumns && !state.projectArchived);
    const canEditTask = () => Boolean(state.permissions.editTask && !state.projectArchived);
    const canAssignTask = () =>
        Boolean(state.permissions.assignTask && !state.projectArchived);

    const canDragTask = (task) => {
        if (!task || state.projectArchived || task.archived_at) {
            return false;
        }
        const permissions = state.permissions;
        if (permissions.moveAll) {
            return true;
        }
        return Boolean(
            permissions.moveAssigned &&
                task.assignee_member_id &&
                task.assignee_member_id === state.currentMemberId,
        );
    };

    const isBoardBusy = () => {
        return (
            state.busy ||
            state.pendingTaskIds.size > 0 ||
            state.pendingColumnIds.size > 0 ||
            state.dragging
        );
    };

    const snapshotColumns = () =>
        state.columns.map((column) => ({
            ...column,
            tasks: column.tasks.map((task) => ({ ...task })),
        }));

    const isTaskOverdue = (task, todayIso) => {
        return Boolean(task.due_date && !task.completed_at && task.due_date < todayIso);
    };

    let filters = null;
    let taskUI = null;

    const createTaskCard = (task, column) => {
        const todayIso = localTodayIso();
        const canDrag = canDragTask(task);
        const editable = canEditTask();
        const assignable = canAssignTask();
        const overdue = isTaskOverdue(task, todayIso);
        const classes = [
            "task-card",
            `priority-border-${task.priority || "normal"}`,
            task.completed_at ? "is-completed" : "",
            state.pendingTaskIds.has(task.id) ? "is-pending" : "",
        ]
            .filter(Boolean)
            .join(" ");
        const card = createElement("article", classes);
        card.dataset.taskId = task.id;
        card.dataset.columnId = column.id;
        card.dataset.version = String(task.version);
        card.dataset.position = String(task.position);
        card.dataset.priority = task.priority || "normal";
        card.dataset.assigneeId = task.assignee_member_id || "";
        card.dataset.dueDate = task.due_date || "";
        card.dataset.completedAt = task.completed_at || "";
        card.dataset.canDrag = canDrag ? "true" : "false";
        card.tabIndex = -1;

        const top = createElement("div", "task-card-top");
        top.append(
            createElement(
                "span",
                `priority-badge priority-${task.priority || "normal"}`,
                state.priorityLabels[task.priority] || task.priority || "Обычный",
            ),
        );
        const controls = createElement("div", "task-card-controls");
        if (canDrag) {
            const grip = createElement("span", "drag-grip");
            grip.dataset.dragHandle = "";
            grip.setAttribute("role", "img");
            grip.setAttribute("aria-label", `Перетащить задачу «${task.title}»`);
            grip.title = "Перетащить задачу";
            grip.append(iconFromHtml(ICON_GRIP));
            controls.append(grip);
        }

        const menu = createElement("details", "menu card-menu");
        const summary = createElement("summary", "icon-button card-menu-toggle", "⋯");
        summary.setAttribute("aria-label", `Действия задачи «${task.title}»`);
        summary.title = "Действия задачи";
        const popover = createElement("div", "menu-popover card-menu-popover");
        popover.setAttribute("role", "menu");
        const addItem = (label, attr, { danger = false } = {}) => {
            const button = createElement(
                "button",
                `menu-item${danger ? " menu-item-danger" : ""}`,
                label,
            );
            button.type = "button";
            button.setAttribute("role", "menuitem");
            button.dataset[attr] = "";
            popover.append(button);
        };
        addItem("Открыть", "taskOpen");
        if (editable) {
            addItem("Редактировать", "taskEdit");
        }
        if (canDrag) {
            addItem("Переместить…", "taskMove");
        }
        if (assignable) {
            addItem("Назначить исполнителя", "taskAssign");
        }
        if (editable) {
            addItem("В архив", "taskArchive", { danger: true });
        }
        menu.append(summary, popover);
        controls.append(menu);
        top.append(controls);
        card.append(top);

        const titleLink = createElement("a", "task-card-title", task.title);
        titleLink.href = `/tasks/${encodeURIComponent(task.id)}`;
        titleLink.dataset.taskOpenLink = "";
        titleLink.title = task.title;
        card.append(titleLink);

        const meta = createElement("div", "task-card-meta");
        if (task.due_date) {
            const due = createElement("span", `task-due${overdue ? " is-overdue" : ""}`);
            due.dataset.taskDue = "";
            due.append(iconFromHtml(ICON_CALENDAR));
            const label = overdue
                ? `Просрочено · ${formatShortDate(task.due_date)}`
                : formatShortDate(task.due_date);
            const dueLabel = createElement("span", "", label);
            dueLabel.dataset.taskDueLabel = "";
            due.append(dueLabel);
            meta.append(due);
        }
        if (task.assignee_label) {
            const assignee = createElement("span", "assignee-chip");
            assignee.title = task.assignee_label;
            const avatar = createElement("span", "assignee-avatar", initialsFor(task.assignee_label));
            avatar.setAttribute("aria-hidden", "true");
            const assigneeName = createElement("span", "assignee-name", task.assignee_label);
            assignee.append(avatar, assigneeName);
            meta.append(assignee);
        } else {
            const assignee = createElement("span", "assignee-chip assignee-empty");
            assignee.title = "Без исполнителя";
            const avatar = createElement("span", "assignee-avatar", "–");
            avatar.setAttribute("aria-hidden", "true");
            assignee.append(avatar, createElement("span", "assignee-name", "Без исполнителя"));
            meta.append(assignee);
        }
        if (task.completed_at) {
            const completed = createElement("span", "status-chip status-done");
            completed.append(iconFromHtml(ICON_CHECK), document.createTextNode("Завершена"));
            meta.append(completed);
        }
        card.append(meta);
        return card;
    };

    const createColumnElement = (column, index) => {
        const totalColumns = state.columns.length;
        const pending = state.pendingColumnIds.has(column.id);
        const classes = [
            "board-column",
            column.is_completed ? "is-completed-column" : "",
            pending ? "is-pending" : "",
        ]
            .filter(Boolean)
            .join(" ");
        const columnEl = createElement("section", classes);
        columnEl.dataset.columnId = column.id;
        columnEl.dataset.position = String(column.position);
        columnEl.dataset.isCompleted = column.is_completed ? "true" : "false";
        columnEl.setAttribute("aria-label", `Колонка ${column.name}`);

        const header = createElement("header", "board-column-header");
        if (canManageColumns()) {
            const handle = createElement("button", "icon-button column-drag-handle");
            handle.type = "button";
            handle.dataset.columnDragHandle = "";
            handle.setAttribute(
                "aria-label",
                `Перетащить колонку ${column.name}. Стрелки влево и вправо перемещают колонку`,
            );
            handle.title = "Перетащить колонку. Клавиши ← и → перемещают колонку";
            handle.append(iconFromHtml(ICON_GRIP));
            header.append(handle);
        }
        const title = createElement("h3", "", column.name);
        title.dataset.columnName = "";
        title.title = column.name;
        header.append(title);
        const count = createElement("span", "column-count", String(column.tasks.length));
        count.dataset.columnCount = "";
        count.title = "Количество задач";
        header.append(count);
        if (column.is_completed) {
            const badge = createElement("span", "column-completed-icon");
            badge.dataset.columnCompletedBadge = "";
            badge.setAttribute("role", "img");
            badge.setAttribute("aria-label", "Завершающая колонка");
            badge.title = "Завершающая колонка";
            badge.append(iconFromHtml(ICON_COMPLETED_COLUMN));
            header.append(badge);
        }
        if (canManageColumns()) {
            const menu = createElement("details", "menu column-menu");
            const summary = createElement("summary", "icon-button", "⋯");
            summary.setAttribute("aria-label", `Действия колонки ${column.name}`);
            summary.title = "Действия колонки";
            const popover = createElement("div", "menu-popover");
            popover.setAttribute("role", "menu");
            const addItem = (label, attr, { danger = false, disabled = false, value = null } = {}) => {
                const button = createElement(
                    "button",
                    `menu-item${danger ? " menu-item-danger" : ""}`,
                    label,
                );
                button.type = "button";
                button.setAttribute("role", "menuitem");
                button.dataset[attr] = value === null ? "" : String(value);
                button.disabled = disabled;
                popover.append(button);
            };
            addItem("Переименовать", "columnRename");
            addItem(
                column.is_completed ? "Снять завершение" : "Сделать завершающей",
                "columnToggleCompleted",
            );
            addItem("Переместить влево", "columnMove", {
                value: -1,
                disabled: index === 0,
            });
            addItem("Переместить вправо", "columnMove", {
                value: 1,
                disabled: index === totalColumns - 1,
            });
            addItem("Удалить колонку", "columnDelete", { danger: true });
            menu.append(summary, popover);
            header.append(menu);
        }
        columnEl.append(header);

        const tasksContainer = createElement("div", "board-tasks");
        tasksContainer.dataset.columnTasks = "";
        for (const task of column.tasks) {
            tasksContainer.append(createTaskCard(task, column));
        }
        const emptyState = createElement("div", "column-empty");
        emptyState.dataset.columnEmpty = "";
        emptyState.hidden = column.tasks.length > 0;
        const emptyText = createElement("span", "", "Задач нет");
        emptyText.dataset.columnEmptyText = "";
        emptyState.append(emptyText);
        if (canCreateTask()) {
            const emptyAdd = createElement(
                "button",
                "empty-add-task",
                "+ Создать первую задачу",
            );
            emptyAdd.type = "button";
            emptyAdd.dataset.openCreateTask = "";
            emptyAdd.dataset.columnId = column.id;
            emptyState.append(emptyAdd);
        }
        tasksContainer.append(emptyState);
        columnEl.append(tasksContainer);

        if (canCreateTask()) {
            const addButton = createElement("button", "column-add-task", "+ Добавить задачу");
            addButton.type = "button";
            addButton.dataset.openCreateTask = "";
            addButton.dataset.columnId = column.id;
            addButton.hidden = column.tasks.length === 0;
            columnEl.append(addButton);
        }
        return columnEl;
    };

    const applyFilters = () => {
        if (!filters) {
            return;
        }
        const active = filters.isActive();
        const todayIso = localTodayIso();
        let totalCount = 0;
        let visibleCount = 0;
        for (const column of state.columns) {
            const columnEl = boardEl.querySelector(
                `.board-column[data-column-id="${CSS.escape(column.id)}"]`,
            );
            if (!columnEl) {
                continue;
            }
            const cardById = new Map();
            for (const card of columnEl.querySelectorAll(".task-card")) {
                cardById.set(card.dataset.taskId, card);
            }
            let columnVisible = 0;
            for (const task of column.tasks) {
                totalCount += 1;
                const visible = !active || filters.matches(task, todayIso);
                if (visible) {
                    visibleCount += 1;
                    columnVisible += 1;
                }
                const card = cardById.get(task.id);
                if (card) {
                    card.classList.toggle("is-filtered", !visible);
                }
            }
            const countElement = columnEl.querySelector("[data-column-count]");
            if (countElement) {
                countElement.textContent = active
                    ? `${columnVisible} из ${column.tasks.length}`
                    : String(column.tasks.length);
            }
            const emptyElement = columnEl.querySelector("[data-column-empty]");
            if (emptyElement) {
                const emptyText = emptyElement.querySelector("[data-column-empty-text]");
                const emptyAdd = emptyElement.querySelector(".empty-add-task");
                if (column.tasks.length === 0) {
                    if (emptyText) {
                        emptyText.textContent = "Задач нет";
                    }
                    if (emptyAdd) {
                        emptyAdd.hidden = false;
                    }
                    emptyElement.hidden = false;
                } else if (columnVisible === 0) {
                    if (emptyText) {
                        emptyText.textContent = "Нет задач по фильтрам";
                    }
                    if (emptyAdd) {
                        emptyAdd.hidden = true;
                    }
                    emptyElement.hidden = false;
                } else {
                    emptyElement.hidden = true;
                }
            }
            const addButton = columnEl.querySelector(".column-add-task");
            if (addButton) {
                addButton.hidden = column.tasks.length === 0;
            }
        }
        if (filters.statusElement) {
            if (active) {
                filters.statusElement.hidden = false;
                filters.statusElement.textContent =
                    `Показано ${visibleCount} из ${totalCount} задач. ` +
                    "Фильтры активны — перетаскивание задач отключено, сбросьте фильтры, чтобы перемещать карточки.";
            } else {
                filters.statusElement.hidden = true;
                filters.statusElement.textContent = "";
            }
        }
        if (filters.resetButton) {
            filters.resetButton.hidden = !active;
        }
    };

    const renderBoard = () => {
        boardEl.replaceChildren(...state.columns.map(createColumnElement));
        if (workspace instanceof HTMLElement) {
            workspace.dataset.boardVersion = String(state.boardVersion);
        }
        applyFilters();
    };

    let boardReloadController = null;

    const reloadBoard = async () => {
        if (boardReloadController) {
            boardReloadController.abort();
        }
        const controller = new AbortController();
        boardReloadController = controller;
        try {
            const response = await apiRequest(
                `/api/v1/projects/${encodeURIComponent(state.projectId)}/board`,
                { signal: controller.signal },
            );
            if (boardReloadController !== controller) {
                return;
            }
            state.boardId = response.id;
            state.boardVersion = response.version;
            state.columns = (response.columns || []).map((column) => ({
                id: column.id,
                name: column.name,
                position: column.position,
                is_completed: column.is_completed,
                tasks: (column.tasks || []).map((task) => ({
                    id: task.id,
                    column_id: task.column_id,
                    title: task.title,
                    priority: task.priority,
                    due_date: task.due_date || null,
                    assignee_member_id: task.assignee_member_id || null,
                    assignee_label: task.assignee_label || null,
                    position: task.position,
                    version: task.version,
                    completed_at: task.completed_at || null,
                    archived_at: null,
                })),
            }));
            renderBoard();
        } catch (error) {
            if (error && error.name === "AbortError") {
                return;
            }
            throw error;
        } finally {
            if (boardReloadController === controller) {
                boardReloadController = null;
            }
        }
    };

    const reloadBoardSafe = async () => {
        try {
            await reloadBoard();
            return true;
        } catch (error) {
            if (error instanceof ApiError && error.status === 401) {
                redirectToLogin();
                return false;
            }
            showToast(
                error instanceof Error
                    ? error.message
                    : "Не удалось обновить доску. Обновите страницу.",
                { type: "error", duration: 6000 },
            );
            return false;
        }
    };

    const applyMoveResponse = (taskId, response) => {
        const affected = Array.isArray(response.affected_tasks) ? response.affected_tasks : [];
        for (const item of affected) {
            const task = findTask(item.id);
            if (!task) {
                continue;
            }
            task.version = item.version;
            task.position = item.position;
            if (item.column_id) {
                task.column_id = item.column_id;
            }
        }
        const movedTask = findTask(taskId);
        if (movedTask) {
            movedTask.column_id = response.column_id;
            movedTask.position = response.position;
            movedTask.version = response.task_version;
            movedTask.completed_at = response.completed_at || null;
        }
        const allTasks = state.columns.flatMap((column) => column.tasks);
        const columnById = new Map(state.columns.map((column) => [column.id, column]));
        for (const column of state.columns) {
            column.tasks = [];
        }
        for (const task of allTasks) {
            const targetColumn = columnById.get(task.column_id);
            if (targetColumn) {
                targetColumn.tasks.push(task);
            }
        }
        for (const column of state.columns) {
            column.tasks.sort((a, b) => a.position - b.position);
        }
    };

    const handleTaskDrop = async ({ taskId, targetColumnId, targetIndex }) => {
        const task = findTask(taskId);
        if (!task) {
            return;
        }
        const sourceColumn = findColumn(task.column_id);
        const targetColumn = findColumn(targetColumnId);
        if (!sourceColumn || !targetColumn) {
            return;
        }
        const sourceIndex = sourceColumn.tasks.findIndex((item) => item.id === taskId);
        if (sourceColumn.id === targetColumn.id && sourceIndex === targetIndex) {
            return;
        }
        if (isBoardBusy()) {
            showToast("Дождитесь завершения предыдущего действия.", { type: "info" });
            return;
        }
        const snapshot = snapshotColumns();
        const expectedTaskVersion = task.version;
        const expectedBoardVersion = state.boardVersion;
        state.busy = true;
        state.pendingTaskIds.add(taskId);
        sourceColumn.tasks.splice(sourceIndex, 1);
        targetColumn.tasks.splice(targetIndex, 0, task);
        task.column_id = targetColumn.id;
        if (targetColumn.is_completed) {
            task.completed_at = task.completed_at || new Date().toISOString();
        } else {
            task.completed_at = null;
        }
        renderBoard();
        try {
            const response = await apiRequest(
                `/api/v1/tasks/${encodeURIComponent(taskId)}/move`,
                {
                    method: "POST",
                    csrf: true,
                    body: {
                        target_column_id: targetColumn.id,
                        target_position: targetIndex,
                        expected_task_version: expectedTaskVersion,
                        expected_board_version: expectedBoardVersion,
                    },
                },
            );
            state.boardVersion = response.board_version;
            applyMoveResponse(taskId, response);
            state.busy = false;
            state.pendingTaskIds.delete(taskId);
            renderBoard();
            showToast("Задача перемещена.", { type: "success", duration: 2500 });
        } catch (error) {
            state.busy = false;
            state.pendingTaskIds.delete(taskId);
            state.columns = snapshot;
            renderBoard();
            if (error instanceof ApiError && error.status === 401) {
                redirectToLogin();
                return;
            }
            if (error instanceof ApiError && error.status === 409) {
                showToast(
                    "Доска изменена другим пользователем. Загружены актуальные данные — проверьте расположение задач.",
                    { type: "error", duration: 7000 },
                );
                await reloadBoardSafe();
                return;
            }
            if (error instanceof ApiError && error.status === 403) {
                showToast(
                    error.message || "Недостаточно прав для перемещения задачи.",
                    { type: "error", duration: 6000 },
                );
                return;
            }
            if (error instanceof ApiError && error.status === 404) {
                showToast("Задача или колонка не найдена. Доска обновляется.", {
                    type: "error",
                    duration: 6000,
                });
                await reloadBoardSafe();
                return;
            }
            if (error instanceof ApiError && error.status === 422) {
                showToast(
                    error.message || "Некорректная позиция задачи. Повторите перемещение.",
                    { type: "error", duration: 6000 },
                );
                return;
            }
            showToast(
                error instanceof Error
                    ? error.message
                    : "Не удалось сохранить перемещение. Проверьте соединение и повторите.",
                { type: "error", duration: 7000 },
            );
        }
    };

    const moveTaskFromForm = async (task, targetColumnId, targetPosition) => {
        const currentTask = findTask(task.id);
        if (!currentTask) {
            throw new ApiError(404, "Задача не найдена.");
        }
        if (!canDragTask(currentTask)) {
            throw new ApiError(403, "Недостаточно прав для перемещения задачи.");
        }
        if (isBoardBusy()) {
            const message = "Дождитесь завершения предыдущего действия.";
            showToast(message, { type: "info" });
            throw new ApiError(409, message);
        }
        const expectedTaskVersion = currentTask.version;
        const expectedBoardVersion = state.boardVersion;
        state.busy = true;
        state.pendingTaskIds.add(currentTask.id);
        renderBoard();
        try {
            const response = await apiRequest(
                `/api/v1/tasks/${encodeURIComponent(currentTask.id)}/move`,
                {
                    method: "POST",
                    csrf: true,
                    body: {
                        target_column_id: targetColumnId,
                        target_position: targetPosition,
                        expected_task_version: expectedTaskVersion,
                        expected_board_version: expectedBoardVersion,
                    },
                },
            );
            state.boardVersion = response.board_version;
            applyMoveResponse(currentTask.id, response);
            state.busy = false;
            state.pendingTaskIds.delete(currentTask.id);
            renderBoard();
            return response;
        } catch (error) {
            state.busy = false;
            state.pendingTaskIds.delete(currentTask.id);
            renderBoard();
            if (error instanceof ApiError && error.status === 401) {
                redirectToLogin();
            } else if (
                error instanceof ApiError &&
                (error.status === 409 || error.status === 404 || error.status === 422)
            ) {
                await reloadBoardSafe();
            }
            throw error;
        }
    };

    const handleColumnError = async (error, fallbackMessage) => {
        if (error instanceof ApiError && error.status === 401) {
            redirectToLogin();
            return;
        }
        if (error instanceof ApiError && error.status === 409) {
            showToast(
                error.message ||
                    "Состояние колонок изменилось. Актуальные данные загружены, повторите действие.",
                { type: "error", duration: 6500 },
            );
            await reloadBoardSafe();
            return;
        }
        if (error instanceof ApiError && (error.status === 404 || error.status === 422)) {
            showToast(error.message || fallbackMessage, { type: "error", duration: 6000 });
            await reloadBoardSafe();
            return;
        }
        showToast(error instanceof Error ? error.message : fallbackMessage, {
            type: "error",
            duration: 6500,
        });
    };

    const moveColumnTo = async (columnId, targetIndex) => {
        const sourceIndex = findColumnIndex(columnId);
        if (sourceIndex === -1) {
            return;
        }
        const clamped = Math.max(0, Math.min(targetIndex, state.columns.length - 1));
        if (clamped === sourceIndex) {
            return;
        }
        if (!canManageColumns()) {
            return;
        }
        if (isBoardBusy()) {
            showToast("Дождитесь завершения предыдущего действия.", { type: "info" });
            return;
        }
        const snapshot = snapshotColumns();
        const expectedBoardVersion = state.boardVersion;
        const [moved] = state.columns.splice(sourceIndex, 1);
        state.columns.splice(clamped, 0, moved);
        state.columns.forEach((column, index) => {
            column.position = index;
        });
        state.busy = true;
        state.pendingColumnIds.add(columnId);
        renderBoard();
        try {
            const response = await apiRequest(
                `/api/v1/columns/${encodeURIComponent(columnId)}/move`,
                {
                    method: "POST",
                    csrf: true,
                    body: {
                        position: clamped,
                        expected_board_version: expectedBoardVersion,
                    },
                },
            );
            state.boardVersion = response.board_version;
            const updated = findColumn(columnId);
            if (updated) {
                updated.name = response.name;
                updated.is_completed = response.is_completed;
                updated.position = response.position;
            }
            state.busy = false;
            state.pendingColumnIds.delete(columnId);
            renderBoard();
            showToast("Колонка перемещена.", { type: "success", duration: 2500 });
        } catch (error) {
            state.busy = false;
            state.pendingColumnIds.delete(columnId);
            state.columns = snapshot;
            renderBoard();
            await handleColumnError(error, "Не удалось переместить колонку.");
        }
    };

    const toggleColumnCompleted = async (column) => {
        if (isBoardBusy()) {
            showToast("Дождитесь завершения предыдущего действия.", { type: "info" });
            return;
        }
        const nextCompleted = !column.is_completed;
        const columnName = column.name;
        const expectedBoardVersion = state.boardVersion;
        state.busy = true;
        state.pendingColumnIds.add(column.id);
        renderBoard();
        try {
            const response = await apiRequest(
                `/api/v1/columns/${encodeURIComponent(column.id)}`,
                {
                    method: "PATCH",
                    csrf: true,
                    body: {
                        is_completed: nextCompleted,
                        expected_board_version: expectedBoardVersion,
                    },
                },
            );
            state.boardVersion = response.board_version;
            state.busy = false;
            state.pendingColumnIds.delete(column.id);
            const ok = await reloadBoardSafe();
            if (ok) {
                showToast(
                    nextCompleted
                        ? `Колонка «${columnName}» отмечена как завершающая.`
                        : `Колонка «${columnName}» больше не завершающая.`,
                    { type: "success" },
                );
            }
        } catch (error) {
            state.busy = false;
            state.pendingColumnIds.delete(column.id);
            renderBoard();
            await handleColumnError(error, "Не удалось изменить завершение колонки.");
        }
    };

    const deleteColumn = async (column) => {
        if (isBoardBusy()) {
            showToast("Дождитесь завершения предыдущего действия.", { type: "info" });
            return;
        }
        const warning =
            column.tasks.length > 0
                ? "В колонке есть задачи — сервер не позволит удалить непустую колонку, пока задачи не перенесены."
                : "Действие нельзя отменить.";
        const confirmed = await confirmDialog({
            title: "Удалить колонку?",
            message: `Колонка «${column.name}» будет удалена. ${warning}`,
            confirmLabel: "Удалить колонку",
            cancelLabel: "Отмена",
            danger: true,
        });
        if (!confirmed) {
            return;
        }
        if (isBoardBusy()) {
            showToast("Дождитесь завершения предыдущего действия.", { type: "info" });
            return;
        }
        state.busy = true;
        state.pendingColumnIds.add(column.id);
        renderBoard();
        try {
            await apiRequest(
                `/api/v1/columns/${encodeURIComponent(column.id)}?expected_board_version=${encodeURIComponent(state.boardVersion)}`,
                { method: "DELETE", csrf: true },
            );
            state.busy = false;
            state.pendingColumnIds.delete(column.id);
            const ok = await reloadBoardSafe();
            if (ok) {
                showToast("Колонка удалена.", { type: "success" });
            }
        } catch (error) {
            state.busy = false;
            state.pendingColumnIds.delete(column.id);
            renderBoard();
            await handleColumnError(error, "Не удалось удалить колонку.");
        }
    };

    const archiveTaskFromCardMenu = async (taskId) => {
        const task = findTask(taskId);
        if (!task || !canEditTask()) {
            return;
        }
        if (isBoardBusy()) {
            showToast("Дождитесь завершения предыдущего действия.", { type: "info" });
            return;
        }
        const confirmed = await confirmDialog({
            title: "Отправить задачу в архив?",
            message: `Задача «${task.title}» будет скрыта с доски и перемещена в архив.`,
            confirmLabel: "В архив",
            cancelLabel: "Отмена",
        });
        if (!confirmed) {
            return;
        }
        if (isBoardBusy()) {
            showToast("Дождитесь завершения предыдущего действия.", { type: "info" });
            return;
        }
        state.busy = true;
        state.pendingTaskIds.add(task.id);
        renderBoard();
        try {
            await apiRequest(`/api/v1/tasks/${encodeURIComponent(task.id)}/archive`, {
                method: "POST",
                csrf: true,
                body: { expected_task_version: task.version },
            });
            state.busy = false;
            state.pendingTaskIds.delete(task.id);
            const ok = await reloadBoardSafe();
            if (ok) {
                showToast("Задача отправлена в архив.", { type: "success" });
            }
        } catch (error) {
            state.busy = false;
            state.pendingTaskIds.delete(task.id);
            renderBoard();
            if (error instanceof ApiError && error.status === 401) {
                redirectToLogin();
                return;
            }
            if (error instanceof ApiError && error.status === 409) {
                showToast(
                    error.message ||
                        "Состояние доски изменилось. Актуальные данные загружены, повторите действие.",
                    { type: "error", duration: 6500 },
                );
                await reloadBoardSafe();
                return;
            }
            if (error instanceof ApiError && error.status === 404) {
                showToast("Задача не найдена. Доска обновляется.", { type: "error" });
                await reloadBoardSafe();
                return;
            }
            showToast(
                error instanceof Error ? error.message : "Не удалось архивировать задачу.",
                { type: "error", duration: 6500 },
            );
        }
    };

    /* ---------- Column create / rename dialogs ---------- */

    const columnCreateDialog = document.getElementById("column-create-dialog");
    const columnCreateForm = columnCreateDialog
        ? columnCreateDialog.querySelector("[data-column-create-form]")
        : null;
    const columnCreateName = columnCreateDialog
        ? columnCreateDialog.querySelector("[data-column-create-name]")
        : null;
    const columnCreateCompleted = columnCreateDialog
        ? columnCreateDialog.querySelector("[data-column-create-completed]")
        : null;
    const columnCreateError = columnCreateDialog
        ? columnCreateDialog.querySelector("[data-column-create-error]")
        : null;
    const columnCreateSubmit = columnCreateDialog
        ? columnCreateDialog.querySelector("[data-column-create-submit]")
        : null;
    let columnCreateDirty = false;
    let columnCreateBusy = false;
    let columnCreateTrigger = null;

    const setInlineError = (element, message) => {
        if (!element) {
            return;
        }
        if (message) {
            element.textContent = message;
            element.hidden = false;
        } else {
            element.textContent = "";
            element.hidden = true;
        }
    };

    const closeColumnCreateNow = () => {
        if (!columnCreateDialog) {
            return;
        }
        columnCreateDirty = false;
        columnCreateBusy = false;
        if (columnCreateForm) {
            columnCreateForm.reset();
        }
        setInlineError(columnCreateError, "");
        if (columnCreateSubmit) {
            columnCreateSubmit.disabled = false;
        }
        closeDialog(columnCreateDialog);
        if (columnCreateTrigger instanceof HTMLElement && columnCreateTrigger.isConnected) {
            columnCreateTrigger.focus({ preventScroll: true });
        }
        columnCreateTrigger = null;
    };

    const requestCloseColumnCreate = async () => {
        if (!columnCreateDialog || !columnCreateDialog.open || columnCreateBusy) {
            return;
        }
        if (!columnCreateDirty) {
            closeColumnCreateNow();
            return;
        }
        const discard = await confirmDialog({
            title: "Закрыть форму колонки?",
            message: "Введённые данные новой колонки не сохранены. Закрыть форму без сохранения?",
            confirmLabel: "Закрыть без сохранения",
            cancelLabel: "Продолжить редактирование",
            danger: true,
        });
        if (discard) {
            closeColumnCreateNow();
        }
    };

    const openColumnCreate = (trigger) => {
        if (!columnCreateDialog || !columnCreateForm) {
            return;
        }
        columnCreateTrigger = trigger instanceof HTMLElement ? trigger : document.activeElement;
        columnCreateForm.reset();
        columnCreateDirty = false;
        columnCreateBusy = false;
        setInlineError(columnCreateError, "");
        if (columnCreateSubmit) {
            columnCreateSubmit.disabled = false;
        }
        if (columnCreateTrigger instanceof HTMLElement) {
            columnCreateTrigger.focus({ preventScroll: true });
        }
        openDialog(columnCreateDialog, { focus: columnCreateName });
    };

    if (columnCreateDialog && columnCreateForm) {
        bindModal(columnCreateDialog, { onRequestClose: requestCloseColumnCreate });
        for (const button of columnCreateDialog.querySelectorAll("[data-dialog-close]")) {
            button.addEventListener("click", requestCloseColumnCreate);
        }
        columnCreateForm.addEventListener("input", () => {
            columnCreateDirty = true;
        });
        columnCreateForm.addEventListener("change", () => {
            columnCreateDirty = true;
        });
        columnCreateForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (columnCreateBusy || !columnCreateForm.reportValidity()) {
                return;
            }
            columnCreateBusy = true;
            if (columnCreateSubmit) {
                columnCreateSubmit.disabled = true;
            }
            setInlineError(columnCreateError, "");
            try {
                const response = await apiRequest(
                    `/api/v1/boards/${encodeURIComponent(state.boardId)}/columns`,
                    {
                        method: "POST",
                        csrf: true,
                        body: {
                            name: columnCreateName ? columnCreateName.value : "",
                            is_completed: Boolean(
                                columnCreateCompleted && columnCreateCompleted.checked,
                            ),
                            expected_board_version: state.boardVersion,
                        },
                    },
                );
                state.boardVersion = response.board_version;
                state.columns.push({
                    id: response.id,
                    name: response.name,
                    position: response.position,
                    is_completed: response.is_completed,
                    tasks: [],
                });
                state.columns.sort((a, b) => a.position - b.position);
                columnCreateBusy = false;
                columnCreateDirty = false;
                closeColumnCreateNow();
                renderBoard();
                showToast("Колонка создана.", { type: "success" });
            } catch (error) {
                columnCreateBusy = false;
                if (columnCreateSubmit) {
                    columnCreateSubmit.disabled = false;
                }
                if (error instanceof ApiError && error.status === 401) {
                    redirectToLogin();
                    return;
                }
                setInlineError(
                    columnCreateError,
                    error instanceof Error ? error.message : "Не удалось создать колонку.",
                );
                if (error instanceof ApiError && error.status === 409) {
                    await reloadBoardSafe();
                }
            }
        });
    }

    const columnRenameDialog = document.getElementById("column-rename-dialog");
    const columnRenameForm = columnRenameDialog
        ? columnRenameDialog.querySelector("[data-column-rename-form]")
        : null;
    const columnRenameName = columnRenameDialog
        ? columnRenameDialog.querySelector("[data-column-rename-name]")
        : null;
    const columnRenameError = columnRenameDialog
        ? columnRenameDialog.querySelector("[data-column-rename-error]")
        : null;
    const columnRenameSubmit = columnRenameDialog
        ? columnRenameDialog.querySelector("[data-column-rename-submit]")
        : null;
    let columnRenameDirty = false;
    let columnRenameBusy = false;
    let columnRenameTrigger = null;
    let renamingColumnId = null;

    const closeColumnRenameNow = () => {
        if (!columnRenameDialog) {
            return;
        }
        columnRenameDirty = false;
        columnRenameBusy = false;
        renamingColumnId = null;
        if (columnRenameForm) {
            columnRenameForm.reset();
        }
        setInlineError(columnRenameError, "");
        if (columnRenameSubmit) {
            columnRenameSubmit.disabled = false;
        }
        closeDialog(columnRenameDialog);
        if (columnRenameTrigger instanceof HTMLElement && columnRenameTrigger.isConnected) {
            columnRenameTrigger.focus({ preventScroll: true });
        }
        columnRenameTrigger = null;
    };

    const requestCloseColumnRename = async () => {
        if (!columnRenameDialog || !columnRenameDialog.open || columnRenameBusy) {
            return;
        }
        if (!columnRenameDirty) {
            closeColumnRenameNow();
            return;
        }
        const discard = await confirmDialog({
            title: "Закрыть переименование?",
            message: "Новое название колонки не сохранено. Закрыть форму без сохранения?",
            confirmLabel: "Закрыть без сохранения",
            cancelLabel: "Продолжить редактирование",
            danger: true,
        });
        if (discard) {
            closeColumnRenameNow();
        }
    };

    const openColumnRename = (column, trigger) => {
        if (!columnRenameDialog || !columnRenameForm) {
            return;
        }
        renamingColumnId = column.id;
        columnRenameTrigger = trigger instanceof HTMLElement ? trigger : document.activeElement;
        columnRenameForm.reset();
        if (columnRenameName) {
            columnRenameName.value = column.name;
        }
        columnRenameDirty = false;
        columnRenameBusy = false;
        setInlineError(columnRenameError, "");
        if (columnRenameSubmit) {
            columnRenameSubmit.disabled = false;
        }
        if (columnRenameTrigger instanceof HTMLElement) {
            columnRenameTrigger.focus({ preventScroll: true });
        }
        openDialog(columnRenameDialog, { focus: columnRenameName });
        if (columnRenameName) {
            window.requestAnimationFrame(() => columnRenameName.select());
        }
    };

    if (columnRenameDialog && columnRenameForm) {
        bindModal(columnRenameDialog, { onRequestClose: requestCloseColumnRename });
        for (const button of columnRenameDialog.querySelectorAll("[data-dialog-close]")) {
            button.addEventListener("click", requestCloseColumnRename);
        }
        columnRenameForm.addEventListener("input", () => {
            columnRenameDirty = true;
        });
        columnRenameForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (columnRenameBusy || !renamingColumnId || !columnRenameForm.reportValidity()) {
                return;
            }
            columnRenameBusy = true;
            if (columnRenameSubmit) {
                columnRenameSubmit.disabled = true;
            }
            setInlineError(columnRenameError, "");
            const columnId = renamingColumnId;
            try {
                const response = await apiRequest(
                    `/api/v1/columns/${encodeURIComponent(columnId)}`,
                    {
                        method: "PATCH",
                        csrf: true,
                        body: {
                            name: columnRenameName ? columnRenameName.value : "",
                            expected_board_version: state.boardVersion,
                        },
                    },
                );
                state.boardVersion = response.board_version;
                const column = findColumn(columnId);
                if (column) {
                    column.name = response.name;
                }
                columnRenameBusy = false;
                columnRenameDirty = false;
                closeColumnRenameNow();
                renderBoard();
                showToast("Колонка переименована.", { type: "success" });
            } catch (error) {
                columnRenameBusy = false;
                if (columnRenameSubmit) {
                    columnRenameSubmit.disabled = false;
                }
                if (error instanceof ApiError && error.status === 401) {
                    redirectToLogin();
                    return;
                }
                setInlineError(
                    columnRenameError,
                    error instanceof Error ? error.message : "Не удалось переименовать колонку.",
                );
                if (error instanceof ApiError && error.status === 409) {
                    await reloadBoardSafe();
                }
            }
        });
    }

    /* ---------- App object and wiring ---------- */

    const projectId = state.projectId;
    const app = {
        state,
        projectId,
        findTask,
        findColumn,
        memberLabel,
        renderBoard,
        reloadBoardSafe,
        moveTaskFromForm,
    };
    taskUI = initTaskUI(app);

    if (toolbar) {
        filters = createBoardFilters({
            root: toolbar,
            onChange: () => applyFilters(),
        });
    } else {
        filters = {
            isActive: () => false,
            matches: () => true,
            reset: () => {},
            resetButton: null,
            statusElement: null,
        };
    }

    initTaskDragAndDrop({
        boardEl,
        scrollEl,
        getEligibility: (taskId) => {
            const task = findTask(taskId);
            if (!task || !canDragTask(task)) {
                return { allowed: false };
            }
            if (filters.isActive()) {
                return {
                    allowed: false,
                    message:
                        "Фильтры активны: перетаскивание задач отключено. Сбросьте фильтры, чтобы перемещать карточки.",
                };
            }
            if (isBoardBusy()) {
                return {
                    allowed: false,
                    message: "Дождитесь завершения предыдущего действия.",
                };
            }
            return { allowed: true };
        },
        onBlocked: (message) => {
            showToast(message, { type: "info", duration: 5000 });
        },
        onDrop: (payload) => {
            handleTaskDrop(payload);
        },
        onCancel: () => {
            showToast("Перемещение отменено.", { type: "info", duration: 2500 });
        },
    });

    initColumnDragAndDrop({
        boardEl,
        scrollEl,
        getEligibility: () => {
            if (!canManageColumns()) {
                return { allowed: false };
            }
            if (filters.isActive()) {
                return {
                    allowed: false,
                    message:
                        "Фильтры активны: перетаскивание колонок отключено. Сбросьте фильтры, чтобы менять порядок колонок.",
                };
            }
            if (isBoardBusy()) {
                return {
                    allowed: false,
                    message: "Дождитесь завершения предыдущего действия.",
                };
            }
            return { allowed: true };
        },
        onBlocked: (message) => {
            showToast(message, { type: "info", duration: 5000 });
        },
        onDrop: ({ columnId, targetIndex }) => {
            moveColumnTo(columnId, targetIndex);
        },
        onCancel: () => {
            showToast("Перемещение колонки отменено.", { type: "info", duration: 2500 });
        },
    });

    const closeMenusIn = (root) => {
        for (const menu of root.querySelectorAll("details.menu[open]")) {
            menu.removeAttribute("open");
        }
    };

    const clickRoot = workspace || boardEl;
    clickRoot.addEventListener("click", (event) => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) {
            return;
        }
        const openCreateButtons = target.closest("[data-open-create-task]");
        if (openCreateButtons && clickRoot.contains(openCreateButtons)) {
            event.preventDefault();
            closeMenusIn(clickRoot);
            taskUI.openCreateTask(openCreateButtons.dataset.columnId || null, openCreateButtons);
            return;
        }
        const openArchiveButton = target.closest("[data-open-archive]");
        if (openArchiveButton && clickRoot.contains(openArchiveButton)) {
            event.preventDefault();
            closeMenusIn(clickRoot);
            taskUI.openArchive(openArchiveButton);
            return;
        }
        const openColumnCreateButton = target.closest("[data-open-column-create]");
        if (openColumnCreateButton && clickRoot.contains(openColumnCreateButton)) {
            event.preventDefault();
            closeMenusIn(clickRoot);
            openColumnCreate(openColumnCreateButton);
            return;
        }
        if (!boardEl.contains(target)) {
            return;
        }
        const taskLink = target.closest("[data-task-open-link]");
        if (taskLink) {
            if (
                event.metaKey ||
                event.ctrlKey ||
                event.shiftKey ||
                event.altKey ||
                event.button !== 0
            ) {
                return;
            }
            event.preventDefault();
            const card = taskLink.closest(".task-card");
            if (card) {
                taskUI.openTaskDetail(card.dataset.taskId, taskLink);
            }
            return;
        }
        const card = target.closest(".task-card");
        if (card) {
            const cardId = card.dataset.taskId;
            const cardTrigger = card.querySelector(".task-card-title") || card;
            if (target.closest("[data-task-open]")) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                taskUI.openTaskDetail(cardId, cardTrigger);
                return;
            }
            if (target.closest("[data-task-edit]")) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                taskUI.openTaskDetail(cardId, cardTrigger, { focusEdit: true });
                return;
            }
            if (target.closest("[data-task-move]")) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                taskUI.openTaskDetail(cardId, cardTrigger, { focusMove: true });
                return;
            }
            if (target.closest("[data-task-assign]")) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                taskUI.openTaskDetail(cardId, cardTrigger, { focusAssign: true });
                return;
            }
            if (target.closest("[data-task-archive]")) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                archiveTaskFromCardMenu(cardId);
                return;
            }
        }
        const column = target.closest(".board-column");
        if (column) {
            const columnId = column.dataset.columnId;
            const columnMoveButton = target.closest("[data-column-move]");
            if (columnMoveButton) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                if (columnMoveButton.disabled) {
                    return;
                }
                const delta = Number.parseInt(columnMoveButton.dataset.columnMove || "0", 10);
                const index = findColumnIndex(columnId);
                if (Number.isInteger(delta) && index !== -1) {
                    moveColumnTo(columnId, index + delta);
                }
                return;
            }
            const renameButton = target.closest("[data-column-rename]");
            if (renameButton) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                const currentColumn = findColumn(columnId);
                if (currentColumn) {
                    openColumnRename(currentColumn, renameButton);
                }
                return;
            }
            const toggleButton = target.closest("[data-column-toggle-completed]");
            if (toggleButton) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                const currentColumn = findColumn(columnId);
                if (currentColumn) {
                    toggleColumnCompleted(currentColumn);
                }
                return;
            }
            const deleteButton = target.closest("[data-column-delete]");
            if (deleteButton) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                const currentColumn = findColumn(columnId);
                if (currentColumn) {
                    deleteColumn(currentColumn);
                }
                return;
            }
        }
        if (
            card &&
            !target.closest(
                "button, a, input, select, textarea, summary, details, [data-drag-handle]",
            )
        ) {
            const selection = window.getSelection ? window.getSelection() : null;
            if (selection && selection.toString().length > 0) {
                return;
            }
            taskUI.openTaskDetail(card.dataset.taskId, card);
        }
    });

    boardEl.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
            return;
        }
        const handle = event.target instanceof Element
            ? event.target.closest("[data-column-drag-handle]")
            : null;
        if (!handle) {
            return;
        }
        const column = handle.closest(".board-column");
        if (!column) {
            return;
        }
        event.preventDefault();
        const index = findColumnIndex(column.dataset.columnId);
        if (index === -1) {
            return;
        }
        const delta = event.key === "ArrowLeft" ? -1 : 1;
        moveColumnTo(column.dataset.columnId, index + delta);
    });

    window.addEventListener("pagehide", () => {
        if (boardReloadController) {
            boardReloadController.abort();
        }
    });

    renderBoard();
}
