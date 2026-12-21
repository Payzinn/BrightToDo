import { ApiError, apiRequest } from "./api.js";
import { initColumnDragAndDrop, initTaskDragAndDrop } from "./drag-drop.js";
import { createBoardFilters } from "./filters.js";
import { initBoardRealtime } from "./realtime.js";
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

const PRIORITY_CLASSES = [
    "priority-border-low",
    "priority-border-normal",
    "priority-border-high",
    "priority-border-urgent",
];
const BOARD_SYNC_COALESCE_MS = 60;
const BOARD_SYNC_MAX_WAIT_MS = 250;
const SVG_NS = "http://www.w3.org/2000/svg";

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

function createIcon(symbolId, width = 16, height = 16) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", `#${symbolId}`);
    svg.append(use);
    return svg;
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

function compareByPosition(left, right) {
    return left.position - right.position || String(left.id).localeCompare(String(right.id));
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

    const hydrateColumnsFromDom = () => {
        const columns = [];
        for (const columnEl of boardEl.querySelectorAll(":scope > .board-column")) {
            const columnId = columnEl.dataset.columnId || "";
            const tasks = [];
            for (const card of columnEl.querySelectorAll(".task-card")) {
                const titleEl = card.querySelector(".task-card-title");
                const assigneeChip = card.querySelector(".assignee-chip");
                const assigneeLabel =
                    assigneeChip && !assigneeChip.classList.contains("assignee-empty")
                        ? assigneeChip.querySelector(".assignee-name")?.textContent || null
                        : null;
                tasks.push({
                    id: card.dataset.taskId,
                    column_id: columnId,
                    title: titleEl ? titleEl.textContent || "" : "",
                    priority: card.dataset.priority || "normal",
                    due_date: card.dataset.dueDate || null,
                    assignee_member_id: card.dataset.assigneeId || null,
                    assignee_label: assigneeLabel,
                    position: Number(card.dataset.position || 0),
                    version: Number(card.dataset.version || 1),
                    completed_at: card.dataset.completedAt || null,
                    archived_at: null,
                });
            }
            tasks.sort(compareByPosition);
            columns.push({
                id: columnId,
                name: columnEl.querySelector("[data-column-name]")?.textContent || "",
                position: Number(columnEl.dataset.position || columns.length),
                is_completed: columnEl.dataset.isCompleted === "true",
                tasks,
            });
        }
        columns.sort(compareByPosition);
        return columns;
    };

    const initialVersion = Number(initial.boardVersion || 1);
    const state = {
        projectId: initial.projectId,
        companyId: initial.companyId || null,
        boardId: initial.boardId,
        boardVersion: initialVersion,
        syncedVersion: initialVersion,
        projectName: initial.projectName || "",
        projectVisibility: initial.projectVisibility || "open",
        projectArchived: Boolean(initial.projectArchived),
        today: initial.today || localTodayIso(),
        permissions: { ...(initial.permissions || {}) },
        currentMemberId: initial.currentMemberId,
        members: Array.isArray(initial.members) ? initial.members : [],
        priorityLabels: initial.priorityLabels || {},
        columns: hydrateColumnsFromDom(),
        pendingTaskIds: new Set(),
        pendingColumnIds: new Set(),
        inFlightMutations: 0,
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
    const findColumnIndex = (columnId) => state.columns.findIndex((column) => column.id === columnId);

    const resolveMoveAnchors = (taskId, targetColumnId, targetPosition) => {
        const targetColumn = findColumn(targetColumnId);
        if (!targetColumn) {
            return {};
        }
        const remaining = targetColumn.tasks
            .filter((task) => task.id !== taskId)
            .sort(compareByPosition);
        const requested = Number(targetPosition);
        const index = Number.isFinite(requested)
            ? Math.max(0, Math.min(requested, remaining.length))
            : remaining.length;
        return {
            target_prev_task_id: index > 0 ? remaining[index - 1].id : null,
            target_next_task_id: index < remaining.length ? remaining[index].id : null,
        };
    };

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

    const isBoardBusy = () =>
        Boolean(
            state.busy ||
                state.inFlightMutations > 0 ||
                state.pendingTaskIds.size > 0 ||
                state.pendingColumnIds.size > 0 ||
                state.dragging ||
                document.body.classList.contains("is-dragging-active"),
        );

    const snapshotColumns = () =>
        state.columns.map((column) => ({
            ...column,
            tasks: column.tasks.map((task) => ({ ...task })),
        }));

    const isTaskOverdue = (task, todayIso) =>
        Boolean(task.due_date && !task.completed_at && task.due_date < todayIso);

    let filters = null;
    let taskUI = null;
    let realtimeHandle = null;
    const cardElements = new Map();
    const columnElements = new Map();

    const canDragNow = (task) => canDragTask(task) && !(filters && filters.isActive());

    const snapshotCardState = (task) => ({
        title: task.title,
        priority: task.priority || "normal",
        due_date: task.due_date || null,
        assignee_member_id: task.assignee_member_id || null,
        assignee_label: task.assignee_label || null,
        completed_at: task.completed_at || null,
        overdue: isTaskOverdue(task, state.today),
        canDrag: canDragNow(task),
        pending: state.pendingTaskIds.has(task.id),
    });

    const createDragGrip = (task) => {
        const grip = createElement("span", "drag-grip");
        grip.dataset.dragHandle = "";
        grip.setAttribute("role", "img");
        grip.setAttribute("aria-label", `Перетащить задачу «${task.title}»`);
        grip.title = "Перетащить задачу";
        grip.append(createIcon("icon-grip"));
        return grip;
    };

    const createMenuToggle = (task) => {
        const button = createElement("button", "icon-button card-menu-toggle", "⋯");
        button.type = "button";
        button.dataset.cardMenuToggle = "";
        button.setAttribute("aria-haspopup", "menu");
        button.setAttribute("aria-expanded", "false");
        button.setAttribute("aria-label", `Действия задачи «${task.title}»`);
        button.title = "Действия задачи";
        return button;
    };

    const createDueElement = (task, todayIso) => {
        const overdue = isTaskOverdue(task, todayIso);
        const due = createElement("span", `task-due${overdue ? " is-overdue" : ""}`);
        due.dataset.taskDue = "";
        due.append(createIcon("icon-calendar", 12, 12));
        const labelText = overdue
            ? `Просрочено · ${formatShortDate(task.due_date)}`
            : formatShortDate(task.due_date);
        const label = createElement("span", "", labelText);
        label.dataset.taskDueLabel = "";
        due.append(label);
        return due;
    };

    const createAssigneeElement = (task) => {
        if (task.assignee_label) {
            const assignee = createElement("span", "assignee-chip");
            assignee.title = task.assignee_label;
            const avatar = createElement("span", "assignee-avatar", initialsFor(task.assignee_label));
            avatar.setAttribute("aria-hidden", "true");
            const assigneeName = createElement("span", "assignee-name", task.assignee_label);
            assignee.append(avatar, assigneeName);
            return assignee;
        }
        const assignee = createElement("span", "assignee-chip assignee-empty");
        assignee.title = "Без исполнителя";
        const avatar = createElement("span", "assignee-avatar", "–");
        avatar.setAttribute("aria-hidden", "true");
        assignee.append(avatar, createElement("span", "assignee-name", "Без исполнителя"));
        return assignee;
    };

    const createCompletedElement = () => {
        const completed = createElement("span", "status-chip status-done");
        completed.append(createIcon("icon-check", 12, 12), document.createTextNode("Завершена"));
        return completed;
    };

    const renderCardMeta = (meta, task, todayIso) => {
        meta.replaceChildren();
        if (task.due_date) {
            meta.append(createDueElement(task, todayIso));
        }
        meta.append(createAssigneeElement(task));
        if (task.completed_at) {
            meta.append(createCompletedElement());
        }
    };

    const applyCardDataset = (card, task, { includePositionVersion = true } = {}) => {
        const values = {
            priority: task.priority || "normal",
            assigneeId: task.assignee_member_id || "",
            dueDate: task.due_date || "",
            completedAt: task.completed_at || "",
        };
        if (includePositionVersion) {
            values.version = String(task.version);
            values.position = String(task.position);
        }
        for (const [key, value] of Object.entries(values)) {
            if (card.dataset[key] !== value) {
                card.dataset[key] = value;
            }
        }
        const canDrag = canDragNow(task);
        const dragValue = canDrag ? "true" : "false";
        if (card.dataset.canDrag !== dragValue) {
            card.dataset.canDrag = dragValue;
        }
    };

    const createTaskCard = (task) => {
        const canDrag = canDragNow(task);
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
        card.tabIndex = -1;
        applyCardDataset(card, task);

        const top = createElement("div", "task-card-top");
        const priority = createElement(
            "span",
            `priority-badge priority-${task.priority || "normal"}`,
            state.priorityLabels[task.priority] || task.priority || "Обычный",
        );
        top.append(priority);
        if (canDrag) {
            top.append(createDragGrip(task));
        }
        top.append(createMenuToggle(task));
        card.append(top);

        const titleLink = createElement("a", "task-card-title", task.title);
        titleLink.href = `/tasks/${encodeURIComponent(task.id)}`;
        titleLink.dataset.taskOpenLink = "";
        titleLink.title = task.title;
        card.append(titleLink);

        const meta = createElement("div", "task-card-meta");
        renderCardMeta(meta, task, state.today);
        card.append(meta);
        card.__taskSnapshot = snapshotCardState(task);
        return card;
    };

    const updateTaskCard = (card, task, todayIso, forceRefresh) => {
        const previous = card.__taskSnapshot || null;
        const next = snapshotCardState(task);
        // data-version и data-position нужны только для начальной гидратации из HTML;
        // при каждом синхронном обновлении не переписываем их у всех карточек.
        applyCardDataset(card, task, { includePositionVersion: false });

        if (!previous || previous.canDrag !== next.canDrag || forceRefresh) {
            const grip = card.querySelector("[data-drag-handle]");
            if (next.canDrag && !grip) {
                const toggle = card.querySelector("[data-card-menu-toggle]");
                card.querySelector(".task-card-top")?.insertBefore(createDragGrip(task), toggle || null);
            } else if (!next.canDrag && grip) {
                grip.remove();
            }
        }
        if (!previous || previous.priority !== next.priority || forceRefresh) {
            const badge = card.querySelector(".priority-badge");
            if (badge) {
                badge.className = `priority-badge priority-${next.priority}`;
                badge.textContent =
                    state.priorityLabels[next.priority] || next.priority || "Обычный";
            }
        }
        if (!previous || previous.title !== next.title) {
            const titleLink = card.querySelector(".task-card-title");
            if (titleLink) {
                titleLink.textContent = next.title;
                titleLink.title = next.title;
                titleLink.href = `/tasks/${encodeURIComponent(task.id)}`;
            }
            const toggle = card.querySelector("[data-card-menu-toggle]");
            if (toggle) {
                toggle.setAttribute("aria-label", `Действия задачи «${next.title}»`);
            }
            const grip = card.querySelector("[data-drag-handle]");
            if (grip) {
                grip.setAttribute("aria-label", `Перетащить задачу «${next.title}»`);
            }
        }
        const metaChanged =
            !previous ||
            previous.due_date !== next.due_date ||
            previous.overdue !== next.overdue ||
            previous.completed_at !== next.completed_at ||
            previous.assignee_member_id !== next.assignee_member_id ||
            previous.assignee_label !== next.assignee_label;
        if (metaChanged) {
            const meta = card.querySelector(".task-card-meta");
            if (meta) {
                renderCardMeta(meta, task, todayIso);
            }
        }
        for (const className of PRIORITY_CLASSES) {
            const shouldHave = className === `priority-border-${next.priority}`;
            if (card.classList.contains(className) !== shouldHave) {
                card.classList.toggle(className, shouldHave);
            }
        }
        const shouldBeCompleted = Boolean(next.completed_at);
        if (card.classList.contains("is-completed") !== shouldBeCompleted) {
            card.classList.toggle("is-completed", shouldBeCompleted);
        }
        const shouldBePending = Boolean(next.pending);
        if (card.classList.contains("is-pending") !== shouldBePending) {
            card.classList.toggle("is-pending", shouldBePending);
        }
        card.__taskSnapshot = next;
    };

    const createColumnHeader = (column, index, totalColumns) => {
        const header = createElement("header", "board-column-header");
        if (canManageColumns()) {
            const handle = createElement("button", "icon-button column-drag-handle");
            handle.type = "button";
            handle.dataset.columnDragHandle = "";
            handle.dataset.canDrag = "true";
            handle.setAttribute(
                "aria-label",
                `Перетащить колонку ${column.name}. Стрелки влево и вправо перемещают колонку`,
            );
            handle.title = "Перетащить колонку. Клавиши ← и → перемещают колонку";
            handle.append(createIcon("icon-grip"));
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
            badge.append(createIcon("icon-completed", 15, 15));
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
        return header;
    };

    const createColumnEmpty = () => {
        const emptyState = createElement("div", "column-empty");
        emptyState.dataset.columnEmpty = "";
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
            emptyState.append(emptyAdd);
        }
        return emptyState;
    };

    const createColumnAddButton = () => {
        const addButton = createElement("button", "column-add-task", "+ Добавить задачу");
        addButton.type = "button";
        addButton.dataset.openCreateTask = "";
        return addButton;
    };

    const createColumnElement = (column, index, totalColumns) => {
        const classes = ["board-column", column.is_completed ? "is-completed-column" : ""]
            .filter(Boolean)
            .join(" ");
        const columnEl = createElement("section", classes);
        columnEl.dataset.columnId = column.id;
        columnEl.dataset.position = String(column.position);
        columnEl.dataset.isCompleted = column.is_completed ? "true" : "false";
        columnEl.setAttribute("aria-label", `Колонка ${column.name}`);
        columnEl.__manageColumns = canManageColumns();
        columnEl.__canCreate = canCreateTask();
        columnEl.append(createColumnHeader(column, index, totalColumns));

        const tasksContainer = createElement("div", "board-tasks");
        tasksContainer.dataset.columnTasks = "";
        for (const task of column.tasks) {
            const card = createTaskCard(task);
            cardElements.set(task.id, card);
            tasksContainer.append(card);
        }
        tasksContainer.append(createColumnEmpty());
        columnEl.append(tasksContainer);
        if (canCreateTask()) {
            columnEl.append(createColumnAddButton());
        }
        return columnEl;
    };

    const syncColumnHeader = (columnEl, column, index, totalColumns) => {
        const manage = canManageColumns();
        if (columnEl.__manageColumns !== manage) {
            const header = columnEl.querySelector(".board-column-header");
            if (header) {
                header.replaceWith(createColumnHeader(column, index, totalColumns));
            }
            columnEl.__manageColumns = manage;
            return;
        }
        const header = columnEl.querySelector(".board-column-header");
        if (!header) {
            return;
        }
        const title = header.querySelector("[data-column-name]");
        if (title && title.textContent !== column.name) {
            title.textContent = column.name;
            title.title = column.name;
        }
        const columnLabel = `Колонка ${column.name}`;
        if (columnEl.getAttribute("aria-label") !== columnLabel) {
            columnEl.setAttribute("aria-label", columnLabel);
        }
        const badge = header.querySelector("[data-column-completed-badge]");
        if (column.is_completed && !badge) {
            const newBadge = createElement("span", "column-completed-icon");
            newBadge.dataset.columnCompletedBadge = "";
            newBadge.setAttribute("role", "img");
            newBadge.setAttribute("aria-label", "Завершающая колонка");
            newBadge.title = "Завершающая колонка";
            newBadge.append(createIcon("icon-completed", 15, 15));
            const menu = header.querySelector(".column-menu");
            header.insertBefore(newBadge, menu || null);
        } else if (!column.is_completed && badge) {
            badge.remove();
        }
        if (manage) {
            const menu = header.querySelector(".column-menu");
            if (menu) {
                const summary = menu.querySelector(":scope > summary");
                if (summary) {
                    const summaryLabel = `Действия колонки ${column.name}`;
                    if (summary.getAttribute("aria-label") !== summaryLabel) {
                        summary.setAttribute("aria-label", summaryLabel);
                    }
                }
                const toggle = menu.querySelector("[data-column-toggle-completed]");
                if (toggle) {
                    const label = column.is_completed
                        ? "Снять завершение"
                        : "Сделать завершающей";
                    if (toggle.textContent.trim() !== label) {
                        toggle.textContent = label;
                    }
                }
                for (const moveButton of menu.querySelectorAll("[data-column-move]")) {
                    const delta = Number.parseInt(moveButton.dataset.columnMove || "0", 10);
                    moveButton.disabled =
                        delta < 0 ? index === 0 : index === totalColumns - 1;
                }
            }
        }
    };

    const syncColumnControls = (columnEl, column) => {
        const tasksContainer = columnEl.querySelector("[data-column-tasks]");
        if (!tasksContainer) {
            return;
        }
        const canCreate = canCreateTask();
        let emptyState = tasksContainer.querySelector("[data-column-empty]");
        if (!emptyState) {
            emptyState = createColumnEmpty();
            tasksContainer.append(emptyState);
        }
        const existingEmptyAdd = emptyState.querySelector(".empty-add-task");
        if (canCreate && !existingEmptyAdd) {
            const emptyAdd = createElement("button", "empty-add-task", "+ Создать первую задачу");
            emptyAdd.type = "button";
            emptyAdd.dataset.openCreateTask = "";
            emptyAdd.dataset.columnId = column.id;
            emptyState.append(emptyAdd);
        } else if (!canCreate && existingEmptyAdd) {
            existingEmptyAdd.remove();
        } else if (existingEmptyAdd) {
            existingEmptyAdd.dataset.columnId = column.id;
        }
        let addButton = columnEl.querySelector(".column-add-task");
        if (canCreate && !addButton) {
            addButton = createColumnAddButton();
            columnEl.append(addButton);
        } else if (!canCreate && addButton) {
            addButton.remove();
        }
        if (addButton) {
            if (addButton.dataset.columnId !== column.id) {
                addButton.dataset.columnId = column.id;
            }
            if (addButton.hidden !== (column.tasks.length === 0)) {
                addButton.hidden = column.tasks.length === 0;
            }
        }
        if (emptyState && emptyState.hidden !== (column.tasks.length > 0)) {
            emptyState.hidden = column.tasks.length > 0;
        }
        columnEl.__canCreate = canCreate;
    };

    const syncColumnElement = (columnEl, column, index, totalColumns, todayIso, forceRefresh) => {
        const positionValue = String(column.position);
        if (columnEl.dataset.position !== positionValue) {
            columnEl.dataset.position = positionValue;
        }
        const completedValue = column.is_completed ? "true" : "false";
        if (columnEl.dataset.isCompleted !== completedValue) {
            columnEl.dataset.isCompleted = completedValue;
        }
        if (columnEl.classList.contains("is-completed-column") !== Boolean(column.is_completed)) {
            columnEl.classList.toggle("is-completed-column", Boolean(column.is_completed));
        }
        const pendingValue = state.pendingColumnIds.has(column.id);
        if (columnEl.classList.contains("is-pending") !== pendingValue) {
            columnEl.classList.toggle("is-pending", pendingValue);
        }
        syncColumnHeader(columnEl, column, index, totalColumns);
        syncColumnControls(columnEl, column);

        const tasksContainer = columnEl.querySelector("[data-column-tasks]");
        if (!tasksContainer) {
            return;
        }
        const desiredCards = [];
        const desiredIds = new Set();
        for (const task of column.tasks) {
            desiredIds.add(task.id);
            let card = cardElements.get(task.id);
            if (!card) {
                card = createTaskCard(task);
                cardElements.set(task.id, card);
            } else {
                updateTaskCard(card, task, todayIso, forceRefresh);
            }
            desiredCards.push(card);
        }
        const initialExistingCards = Array.from(
            tasksContainer.querySelectorAll(":scope > .task-card")
        );
        for (const existingCard of initialExistingCards) {
            if (!desiredIds.has(existingCard.dataset.taskId || "")) {
                existingCard.remove();
            }
        }
        const existingCards = initialExistingCards.filter((card) => card.isConnected);
        let nextExisting = existingCards[0] || null;
        const emptyState = tasksContainer.querySelector("[data-column-empty]");
        for (const card of desiredCards) {
            if (card === nextExisting) {
                nextExisting = nextExisting.nextElementSibling;
                while (nextExisting && !nextExisting.classList.contains("task-card")) {
                    nextExisting = nextExisting.nextElementSibling;
                }
            } else if (nextExisting) {
                tasksContainer.insertBefore(card, nextExisting);
            } else if (emptyState) {
                tasksContainer.insertBefore(card, emptyState);
            } else {
                tasksContainer.append(card);
            }
        }
        if (emptyState && tasksContainer.lastElementChild !== emptyState) {
            tasksContainer.append(emptyState);
        }
    };

    const applyFilters = () => {
        if (!filters) {
            return;
        }
        const active = filters.isActive();
        const todayIso = state.today || localTodayIso();
        if (workspace instanceof HTMLElement) {
            workspace.dataset.filtersActive = active ? "true" : "false";
        }
        let totalCount = 0;
        let visibleCount = 0;
        for (const column of state.columns) {
            const columnEl = columnElements.get(column.id);
            if (!columnEl) {
                continue;
            }
            let columnVisible = 0;
            for (const task of column.tasks) {
                totalCount += 1;
                const visible = !active || filters.matches(task, todayIso);
                if (visible) {
                    visibleCount += 1;
                    columnVisible += 1;
                }
                const card = cardElements.get(task.id);
                if (card) {
                    const shouldHide = !visible;
                    if (card.classList.contains("is-filtered") !== shouldHide) {
                        card.classList.toggle("is-filtered", shouldHide);
                    }
                    updateTaskCard(card, task, todayIso, false);
                }
            }
            const dragHandle = columnEl.querySelector("[data-column-drag-handle]");
            if (dragHandle instanceof HTMLElement) {
                const dragAllowed = canManageColumns() && !active;
                const dragValue = dragAllowed ? "true" : "false";
                if (dragHandle.dataset.canDrag !== dragValue) {
                    dragHandle.dataset.canDrag = dragValue;
                }
                if (dragHandle.hidden !== !dragAllowed) {
                    dragHandle.hidden = !dragAllowed;
                }
                if (
                    dragHandle instanceof HTMLButtonElement &&
                    dragHandle.disabled !== !dragAllowed
                ) {
                    dragHandle.disabled = !dragAllowed;
                }
            }
            const countElement = columnEl.querySelector("[data-column-count]");
            if (countElement) {
                const countText = active
                    ? `${columnVisible} из ${column.tasks.length}`
                    : String(column.tasks.length);
                if (countElement.textContent !== countText) {
                    countElement.textContent = countText;
                }
            }
            const emptyElement = columnEl.querySelector("[data-column-empty]");
            if (emptyElement) {
                const emptyText = emptyElement.querySelector("[data-column-empty-text]");
                const emptyAdd = emptyElement.querySelector(".empty-add-task");
                let emptyMessage = null;
                let emptyHidden = true;
                let emptyAddHidden = false;
                if (column.tasks.length === 0) {
                    emptyMessage = "Задач нет";
                    emptyHidden = false;
                    emptyAddHidden = !canCreateTask();
                } else if (active && columnVisible === 0) {
                    emptyMessage = "Нет задач по фильтрам";
                    emptyHidden = false;
                    emptyAddHidden = true;
                }
                if (emptyMessage !== null) {
                    if (emptyText && emptyText.textContent !== emptyMessage) {
                        emptyText.textContent = emptyMessage;
                    }
                    if (emptyAdd && emptyAdd.hidden !== emptyAddHidden) {
                        emptyAdd.hidden = emptyAddHidden;
                    }
                }
                if (emptyElement.hidden !== emptyHidden) {
                    emptyElement.hidden = emptyHidden;
                }
            }
            const addButton = columnEl.querySelector(".column-add-task");
            if (addButton && addButton.hidden !== (column.tasks.length === 0)) {
                addButton.hidden = column.tasks.length === 0;
            }
        }
        if (filters.statusElement) {
            let statusHidden = true;
            let statusText = "";
            if (active) {
                statusHidden = false;
                statusText =
                    `Показано ${visibleCount} из ${totalCount} задач. ` +
                    "Фильтры активны — перетаскивание задач отключено, сбросьте фильтры, чтобы перемещать карточки.";
            }
            if (filters.statusElement.textContent !== statusText) {
                filters.statusElement.textContent = statusText;
            }
            if (filters.statusElement.hidden !== statusHidden) {
                filters.statusElement.hidden = statusHidden;
            }
        }
        if (filters.resetButton && filters.resetButton.hidden !== !active) {
            filters.resetButton.hidden = !active;
        }
    };

    const updateWorkspaceDataset = () => {
        if (workspace instanceof HTMLElement) {
            workspace.dataset.boardVersion = String(state.syncedVersion);
        }
    };

    const updateProjectChrome = () => {
        if (workspace instanceof HTMLElement) {
            const title = workspace.querySelector("[data-project-title]");
            if (title) {
                if (title.textContent !== state.projectName) {
                    title.textContent = state.projectName;
                }
                title.title = state.projectName;
            }
            const visibilityIcon = workspace.querySelector("[data-project-visibility]");
            if (visibilityIcon) {
                const privateProject = state.projectVisibility === "private";
                const label = privateProject ? "Закрытый проект" : "Открытый проект";
                visibilityIcon.setAttribute("aria-label", label);
                visibilityIcon.title = privateProject
                    ? "Закрытый проект — доступен владельцу и участникам проекта"
                    : "Открытый проект — доступен участникам компании с правом просмотра проектов";
            }
        }
        const createButton = workspace?.querySelector(".project-bar-actions [data-open-create-task]");
        if (createButton instanceof HTMLElement) {
            createButton.hidden = !canCreateTask();
        }
        for (const button of workspace?.querySelectorAll("[data-open-column-create]") || []) {
            if (button instanceof HTMLElement) {
                button.hidden = !canManageColumns();
            }
        }
        for (const button of workspace?.querySelectorAll("[data-open-archive]") || []) {
            if (button instanceof HTMLElement) {
                button.hidden = !state.permissions.viewTasks;
            }
        }
        const settingsItems = workspace?.querySelectorAll("[data-open-project-settings]") || [];
        for (const item of settingsItems) {
            if (item instanceof HTMLElement) {
                item.hidden = !state.permissions.editProject;
                const label = state.projectArchived ? "Восстановление проекта" : "Настройки проекта";
                if (item.classList.contains("menu-item") && item.textContent.trim() !== label) {
                    item.textContent = label;
                }
            }
        }
        const deleteItems = workspace?.querySelectorAll(".project-menu [data-focus-danger]") || [];
        for (const item of deleteItems) {
            if (item instanceof HTMLElement) {
                item.hidden = !state.permissions.deleteProject;
            }
        }
        const memberItems = workspace?.querySelectorAll("[data-open-project-members]") || [];
        for (const item of memberItems) {
            if (item instanceof HTMLElement) {
                item.hidden = state.projectVisibility !== "private";
            }
        }
        let banner = workspace?.querySelector("[data-archive-banner]");
        if (state.projectArchived) {
            if (!banner && workspace instanceof HTMLElement) {
                banner = createElement("div", "alert alert-info archive-banner");
                banner.dataset.archiveBanner = "";
                banner.setAttribute("role", "status");
                banner.textContent =
                    "Проект в архиве: задачи и структура доски доступны только для чтения.";
                const anchor = workspace.querySelector("[data-sync-status]");
                if (anchor) {
                    anchor.after(banner);
                } else {
                    workspace.querySelector(".project-bar")?.after(banner);
                }
            }
        } else if (banner) {
            banner.remove();
        }
    };

    const reconcileBoard = ({ permissionsChanged = false, forceCardRefresh = false } = {}) => {
        const todayIso = state.today || localTodayIso();
        const desiredColumnIds = new Set(state.columns.map((column) => column.id));
        const desiredTaskIds = new Set();
        for (const column of state.columns) {
            for (const task of column.tasks) {
                desiredTaskIds.add(task.id);
            }
        }
        const existingColumns = Array.from(boardEl.querySelectorAll(":scope > .board-column"));
        let nextExistingColumn = existingColumns[0] || null;
        state.columns.forEach((column, index) => {
            let columnEl = columnElements.get(column.id);
            if (!columnEl) {
                columnEl = createColumnElement(column, index, state.columns.length);
                columnElements.set(column.id, columnEl);
            }
            syncColumnElement(
                columnEl,
                column,
                index,
                state.columns.length,
                todayIso,
                forceCardRefresh || permissionsChanged,
            );
            if (columnEl === nextExistingColumn) {
                nextExistingColumn = nextExistingColumn.nextElementSibling;
            } else {
                boardEl.insertBefore(columnEl, nextExistingColumn);
            }
        });
        for (const columnEl of existingColumns) {
            if (!columnEl.isConnected || !desiredColumnIds.has(columnEl.dataset.columnId)) {
                columnEl.remove();
            }
        }
        for (const [columnId, columnEl] of columnElements) {
            if (!desiredColumnIds.has(columnId) || !columnEl.isConnected) {
                columnEl.remove();
                columnElements.delete(columnId);
            }
        }
        for (const [taskId, card] of cardElements) {
            if (!desiredTaskIds.has(taskId)) {
                card.remove();
                cardElements.delete(taskId);
            }
        }
        updateWorkspaceDataset();
        updateProjectChrome();
        applyFilters();
    };

    const renderBoard = () => {
        reconcileBoard();
    };

    const initializeBoardDom = () => {
        for (const column of state.columns) {
            const columnEl = boardEl.querySelector(
                `.board-column[data-column-id="${CSS.escape(column.id)}"]`,
            );
            if (columnEl) {
                columnEl.__manageColumns = canManageColumns();
                columnEl.__canCreate = canCreateTask();
                columnElements.set(column.id, columnEl);
            }
            for (const task of column.tasks) {
                const card = columnEl?.querySelector(
                    `.task-card[data-task-id="${CSS.escape(task.id)}"]`,
                );
                if (card) {
                    card.__taskSnapshot = snapshotCardState(task);
                    cardElements.set(task.id, card);
                }
            }
        }
        updateWorkspaceDataset();
        updateProjectChrome();
    };

    const normalizeBoardColumns = (response) => {
        const previousTasks = new Map();
        for (const column of state.columns) {
            for (const task of column.tasks) {
                previousTasks.set(task.id, task);
            }
        }
        const columns = (response.columns || []).map((column) => ({
            id: column.id,
            name: column.name,
            position: column.position,
            is_completed: Boolean(column.is_completed),
            tasks: (column.tasks || []).map((task) => {
                const previous = previousTasks.get(task.id);
                return {
                    ...(previous || {}),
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
                };
            }),
        }));
        columns.sort(compareByPosition);
        for (const column of columns) {
            column.tasks.sort(compareByPosition);
        }
        return columns;
    };

    const permissionsEqual = (left, right) => {
        const keys = new Set([...Object.keys(left || {}), ...Object.keys(right || {})]);
        for (const key of keys) {
            if (Boolean(left?.[key]) !== Boolean(right?.[key])) {
                return false;
            }
        }
        return true;
    };

    const notifyBoardSnapshot = ({ changedTaskIds, removedTaskIds, permissionsChanged }) => {
        if (taskUI && typeof taskUI.handleBoardSync === "function") {
            taskUI.handleBoardSync({ changedTaskIds, removedTaskIds, permissionsChanged });
        }
    };

    const applyBoardSnapshot = (response) => {
        const oldTasks = new Map();
        for (const column of state.columns) {
            for (const task of column.tasks) {
                oldTasks.set(task.id, {
                    ...task,
                });
            }
        }
        const oldPermissions = { ...state.permissions };
        const oldProjectArchived = state.projectArchived;
        const oldVisibility = state.projectVisibility;
        const newColumns = normalizeBoardColumns(response);
        const newTasks = new Map();
        for (const column of newColumns) {
            for (const task of column.tasks) {
                newTasks.set(task.id, task);
            }
        }
        const changedTaskIds = new Set();
        for (const [taskId, task] of newTasks) {
            const previous = oldTasks.get(taskId);
            if (!previous) {
                changedTaskIds.add(taskId);
                continue;
            }
            if (
                previous.title !== task.title ||
                previous.priority !== task.priority ||
                previous.due_date !== task.due_date ||
                previous.assignee_member_id !== task.assignee_member_id ||
                previous.assignee_label !== task.assignee_label ||
                previous.column_id !== task.column_id ||
                previous.position !== task.position ||
                previous.version !== task.version ||
                previous.completed_at !== task.completed_at
            ) {
                changedTaskIds.add(taskId);
            }
        }
        const removedTaskIds = new Set();
        for (const taskId of oldTasks.keys()) {
            if (!newTasks.has(taskId)) {
                removedTaskIds.add(taskId);
            }
        }
        const newPermissions = { ...(response.permissions || state.permissions) };
        const permissionsChanged = !permissionsEqual(oldPermissions, newPermissions);
        state.columns = newColumns;
        state.boardId = response.id;
        state.projectName = response.project_name || state.projectName;
        state.projectVisibility = response.project_visibility || state.projectVisibility;
        state.projectArchived = Boolean(response.project_archived);
        state.today = response.today || state.today;
        state.permissions = newPermissions;
        state.syncedVersion = Number(response.version);
        state.boardVersion = state.syncedVersion;
        const projectMetaChanged =
            oldProjectArchived !== state.projectArchived || oldVisibility !== state.projectVisibility;
        reconcileBoard({
            permissionsChanged: permissionsChanged || projectMetaChanged,
            forceCardRefresh: permissionsChanged || projectMetaChanged,
        });
        notifyBoardSnapshot({
            changedTaskIds,
            removedTaskIds,
            permissionsChanged,
        });
    };

    initializeBoardDom();

    let boardSyncController = null;
    let boardSyncInFlight = null;
    let boardSyncTimer = null;
    let boardSyncPendingSince = null;
    let syncRetryTimer = null;
    let syncRetryDelay = 1000;
    let pendingLatestBoardVersion = null;
    const forcedSyncReasons = new Set();
    let stoppedForAccess = false;
    let statusAutoHideTimer = null;
    let fallbackSyncTimer = null;

    const setSyncStatus = (message, kind = "", autoHide = 0) => {
        const element = workspace?.querySelector("[data-sync-status]");
        if (!(element instanceof HTMLElement)) {
            return;
        }
        const sameKind = (element.dataset.syncKind || "") === kind;
        if (!message) {
            if (statusAutoHideTimer) {
                window.clearTimeout(statusAutoHideTimer);
                statusAutoHideTimer = null;
            }
            element.hidden = true;
            element.textContent = "";
            element.dataset.syncKind = "";
            return;
        }
        if (!element.hidden && sameKind && element.textContent === message) {
            return;
        }
        if (statusAutoHideTimer) {
            window.clearTimeout(statusAutoHideTimer);
            statusAutoHideTimer = null;
        }
        element.classList.remove("is-restored", "is-offline");
        element.hidden = false;
        element.textContent = message;
        element.dataset.syncKind = kind;
        if (kind === "restored") {
            element.classList.add("is-restored");
        } else if (kind === "offline") {
            element.classList.add("is-offline");
        }
        if (autoHide > 0) {
            statusAutoHideTimer = window.setTimeout(() => {
                statusAutoHideTimer = null;
                if (element.isConnected) {
                    element.hidden = true;
                    element.textContent = "";
                    element.dataset.syncKind = "";
                }
            }, autoHide);
        }
    };

    const stopFallbackSync = () => {
        if (fallbackSyncTimer) {
            window.clearTimeout(fallbackSyncTimer);
            fallbackSyncTimer = null;
        }
    };

    const ensureFallbackSync = () => {
        if (fallbackSyncTimer || stoppedForAccess) {
            return;
        }
        fallbackSyncTimer = window.setTimeout(() => {
            fallbackSyncTimer = null;
            if (stoppedForAccess) {
                return;
            }
            if (!document.hidden && realtimeHandle && !realtimeHandle.isConnected()) {
                requestBoardSync({ reason: "fallback" });
            }
            ensureFallbackSync();
        }, 30000);
    };

    const handleAccessLost = ({ auth = false } = {}) => {
        if (stoppedForAccess) {
            return;
        }
        stoppedForAccess = true;
        if (boardSyncTimer) {
            window.clearTimeout(boardSyncTimer);
            boardSyncTimer = null;
        }
        boardSyncPendingSince = null;
        if (syncRetryTimer) {
            window.clearTimeout(syncRetryTimer);
            syncRetryTimer = null;
        }
        stopFallbackSync();
        if (boardSyncInFlight) {
            boardSyncInFlight.controller.abort();
            boardSyncInFlight = null;
        }
        if (realtimeHandle) {
            realtimeHandle.stop({ reason: "access_lost" });
        }
        if (taskUI && typeof taskUI.handleAccessLoss === "function") {
            taskUI.handleAccessLoss({ auth });
        }
        for (const dialog of document.querySelectorAll("dialog[open]")) {
            if (dialog instanceof HTMLDialogElement && dialog.open) {
                dialog.close();
            }
        }
        setSyncStatus("");
        if (auth) {
            redirectToLogin();
            return;
        }
        for (const element of workspace?.querySelectorAll(
            ".board-toolbar, .filters-backdrop, [data-filter-status], .project-bar-actions",
        ) || []) {
            if (element instanceof HTMLElement) {
                element.hidden = true;
            }
        }
        const title = workspace?.querySelector("[data-project-title]");
        if (title) {
            title.textContent = "Доступ к проекту закрыт";
            title.title = "Доступ к проекту закрыт";
        }
        const visibility = workspace?.querySelector("[data-project-visibility]");
        if (visibility instanceof HTMLElement) {
            visibility.hidden = true;
        }
        const projectLinkSelector = `a[href="/projects/${CSS.escape(state.projectId)}"]`;
        for (const link of document.querySelectorAll(projectLinkSelector)) {
            if (link instanceof HTMLElement) {
                const listItem = link.closest("li");
                if (listItem instanceof HTMLElement && listItem.closest(".sidebar-nav")) {
                    listItem.remove();
                } else {
                    link.hidden = true;
                }
            }
        }
        cardElements.clear();
        columnElements.clear();
        state.columns = [];
        state.members = [];
        const boardScroll = workspace?.querySelector(".board-scroll");
        if (boardScroll instanceof HTMLElement) {
            const message = createElement(
                "div",
                "alert alert-warning board-access-lost",
                "Доступ к проекту закрыт. Автоматическое обновление остановлено.",
            );
            message.setAttribute("role", "alert");
            const link = createElement("a", "", "Вернуться в личный кабинет");
            link.href = "/dashboard";
            message.append(document.createTextNode(" "), link);
            boardScroll.replaceChildren(message);
        }
        showToast("Доступ к проекту закрыт.", { type: "error", duration: 6000 });
    };

    const handleBoardRequestError = (error, { background = false, fallbackToast = false } = {}) => {
        if (error && error.name === "AbortError") {
            return false;
        }
        if (error instanceof ApiError && error.status === 401) {
            handleAccessLost({ auth: true });
            return false;
        }
        if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
            handleAccessLost({ auth: false });
            return false;
        }
        if (background) {
            setSyncStatus("Не удалось обновить данные. Повторяем соединение…", "offline");
        } else if (fallbackToast) {
            showToast(
                error instanceof Error
                    ? error.message
                    : "Не удалось обновить доску. Обновите страницу.",
                { type: "error", duration: 6000 },
            );
        }
        return true;
    };

    const fetchAndApplyBoardSnapshot = async () => {
        const controller = new AbortController();
        boardSyncController = controller;
        const promise = (async () => {
            const response = await apiRequest(
                `/api/v1/projects/${encodeURIComponent(state.projectId)}/board`,
                { signal: controller.signal },
            );
            if (stoppedForAccess) {
                return null;
            }
            if (Number(response.version) >= state.syncedVersion) {
                applyBoardSnapshot(response);
            }
            return response;
        })();
        boardSyncInFlight = { controller, promise };
        try {
            return await promise;
        } finally {
            if (boardSyncInFlight && boardSyncInFlight.controller === controller) {
                boardSyncInFlight = null;
            }
            if (boardSyncController === controller) {
                boardSyncController = null;
            }
        }
    };

    const needsBoardSync = () => {
        if (stoppedForAccess) {
            return false;
        }
        if (forcedSyncReasons.size > 0) {
            return true;
        }
        return (
            pendingLatestBoardVersion !== null &&
            pendingLatestBoardVersion > state.syncedVersion
        );
    };

    const scheduleSyncRetry = () => {
        if (stoppedForAccess || syncRetryTimer) {
            return;
        }
        const delay = syncRetryDelay;
        syncRetryDelay = Math.min(syncRetryDelay * 2, 30000);
        syncRetryTimer = window.setTimeout(() => {
            syncRetryTimer = null;
            scheduleBoardSync();
        }, delay);
    };

    const runBackgroundSync = async () => {
        if (stoppedForAccess || boardSyncInFlight || isBoardBusy() || !needsBoardSync()) {
            return;
        }
        const versionBefore = pendingLatestBoardVersion;
        const reasonsBefore = Array.from(forcedSyncReasons);
        forcedSyncReasons.clear();
        pendingLatestBoardVersion = null;
        try {
            const response = await fetchAndApplyBoardSnapshot();
            if (!response) {
                return;
            }
            syncRetryDelay = 1000;
            if (
                pendingLatestBoardVersion !== null &&
                pendingLatestBoardVersion <= state.syncedVersion
            ) {
                pendingLatestBoardVersion = null;
            }
            if (awaitReconnectSync) {
                awaitReconnectSync = false;
                setSyncStatus("Данные обновлены.", "restored", 2500);
            }
            if (realtimeHandle && !realtimeHandle.isConnected()) {
                ensureFallbackSync();
            }
            scheduleBoardSync();
        } catch (error) {
            if (versionBefore !== null) {
                pendingLatestBoardVersion = Math.max(
                    pendingLatestBoardVersion ?? 0,
                    versionBefore,
                );
            }
            for (const reason of reasonsBefore) {
                forcedSyncReasons.add(reason);
            }
            const retryable = handleBoardRequestError(error, { background: true });
            if (retryable && !stoppedForAccess) {
                scheduleSyncRetry();
            }
        }
    };

    const scheduleBoardSync = () => {
        if (stoppedForAccess || boardSyncInFlight) {
            return;
        }
        if (isBoardBusy() || !needsBoardSync()) {
            return;
        }
        const now = performance.now();
        if (boardSyncPendingSince === null) {
            boardSyncPendingSince = now;
        }
        const elapsed = now - boardSyncPendingSince;
        const delay = Math.max(
            0,
            Math.min(BOARD_SYNC_COALESCE_MS, BOARD_SYNC_MAX_WAIT_MS - elapsed),
        );
        if (boardSyncTimer) {
            window.clearTimeout(boardSyncTimer);
        }
        boardSyncTimer = window.setTimeout(() => {
            boardSyncTimer = null;
            boardSyncPendingSince = null;
            void runBackgroundSync();
        }, delay);
    };

    const requestBoardSync = ({ version = null, reason = null } = {}) => {
        if (stoppedForAccess) {
            return;
        }
        if (version !== null && Number.isFinite(Number(version))) {
            const numeric = Number(version);
            if (numeric > state.syncedVersion) {
                pendingLatestBoardVersion = Math.max(
                    pendingLatestBoardVersion ?? 0,
                    numeric,
                );
            } else if (reason === null) {
                scheduleBoardSync();
                return;
            }
        }
        if (reason) {
            forcedSyncReasons.add(reason);
        }
        scheduleBoardSync();
    };

    const afterBoardInteraction = () => {
        if (stoppedForAccess) {
            return;
        }
        if (
            pendingLatestBoardVersion !== null &&
            pendingLatestBoardVersion <= state.syncedVersion
        ) {
            pendingLatestBoardVersion = null;
        }
        scheduleBoardSync();
    };

    const beginBoardMutation = () => {
        state.inFlightMutations += 1;
    };

    const endBoardMutation = () => {
        state.inFlightMutations = Math.max(0, state.inFlightMutations - 1);
        afterBoardInteraction();
    };

    const markOwnBoardVersion = (version) => {
        const next = Number(version);
        if (!Number.isFinite(next)) {
            return;
        }
        if (next === state.syncedVersion) {
            state.boardVersion = state.syncedVersion;
            updateWorkspaceDataset();
            afterBoardInteraction();
            return;
        }
        if (next === state.syncedVersion + 1) {
            state.syncedVersion = next;
            state.boardVersion = next;
            if (
                pendingLatestBoardVersion !== null &&
                pendingLatestBoardVersion <= next
            ) {
                pendingLatestBoardVersion = null;
            }
            updateWorkspaceDataset();
            afterBoardInteraction();
            return;
        }
        if (next > state.syncedVersion) {
            pendingLatestBoardVersion = Math.max(pendingLatestBoardVersion ?? 0, next);
            forcedSyncReasons.add("own_version_gap");
            scheduleBoardSync();
        }
    };

    const reloadBoardSafe = async () => {
        if (stoppedForAccess) {
            return false;
        }
        try {
            if (boardSyncTimer) {
                window.clearTimeout(boardSyncTimer);
                boardSyncTimer = null;
            }
            boardSyncPendingSince = null;
            if (syncRetryTimer) {
                window.clearTimeout(syncRetryTimer);
                syncRetryTimer = null;
            }
            if (boardSyncInFlight) {
                const previous = boardSyncInFlight;
                previous.controller.abort();
                try {
                    await previous.promise;
                } catch {
                    // The aborted request is superseded by the explicit reload.
                }
            }
            forcedSyncReasons.clear();
            if (
                pendingLatestBoardVersion !== null &&
                pendingLatestBoardVersion <= state.syncedVersion
            ) {
                pendingLatestBoardVersion = null;
            }
            const response = await fetchAndApplyBoardSnapshot();
            if (!response) {
                return false;
            }
            syncRetryDelay = 1000;
            if (
                pendingLatestBoardVersion !== null &&
                pendingLatestBoardVersion <= state.syncedVersion
            ) {
                pendingLatestBoardVersion = null;
            }
            scheduleBoardSync();
            return true;
        } catch (error) {
            const retryable = handleBoardRequestError(error, {
                background: false,
                fallbackToast: true,
            });
            if (retryable && !stoppedForAccess) {
                scheduleSyncRetry();
            }
            return false;
        }
    };

    let boardSyncStarted = false;
    let awaitReconnectSync = false;
    const startRealtime = () => {
        if (boardSyncStarted || stoppedForAccess) {
            return;
        }
        boardSyncStarted = true;
        realtimeHandle = initBoardRealtime({
            projectId: state.projectId,
            onOpen: ({ reconnected }) => {
                if (reconnected) {
                    awaitReconnectSync = true;
                    setSyncStatus("Восстанавливаем соединение…", "");
                }
                requestBoardSync({ reason: reconnected ? "reconnected" : "connected" });
                stopFallbackSync();
            },
            onMessage: (message) => {
                if (!message || typeof message !== "object" || stoppedForAccess) {
                    return;
                }
                if (message.type === "board.changed") {
                    if (message.board_id !== state.boardId) {
                        return;
                    }
                    const version = Number(message.board_version);
                    if (Number.isFinite(version)) {
                        if (version > state.syncedVersion) {
                            requestBoardSync({ version });
                        } else {
                            scheduleBoardSync();
                        }
                    }
                    return;
                }
                if (message.type === "sync.required") {
                    requestBoardSync({ reason: message.reason || "sync" });
                    return;
                }
                if (message.type === "access.revoked") {
                    if (message.reason === "session_expired" || message.reason === "session_invalid") {
                        handleAccessLost({ auth: true });
                    } else {
                        handleAccessLost({ auth: false });
                    }
                }
            },
            onClose: ({ code, reconnecting, willRetry }) => {
                if (stoppedForAccess) {
                    return;
                }
                if (code === 4001) {
                    handleAccessLost({ auth: true });
                    return;
                }
                if (code === 4003 || code === 4004) {
                    handleAccessLost({ auth: false });
                    return;
                }
                if (code === 1008) {
                    handleAccessLost({ auth: false });
                    return;
                }
                if (reconnecting) {
                    if (willRetry) {
                        setSyncStatus("Связь с сервером потеряна. Восстанавливаем соединение…", "offline");
                    } else {
                        setSyncStatus("Автообновление временно недоступно. Данные можно обновить вручную.", "offline");
                    }
                    ensureFallbackSync();
                }
            },
            onResume: () => {
                if (!stoppedForAccess) {
                    requestBoardSync({ reason: "resume" });
                }
            },
            onAuthLost: () => handleAccessLost({ auth: true }),
        });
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
        const anchors = resolveMoveAnchors(taskId, targetColumnId, targetIndex);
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
                        ...anchors,
                    },
                },
            );
            applyMoveResponse(taskId, response);
            state.busy = false;
            state.pendingTaskIds.delete(taskId);
            renderBoard();
            markOwnBoardVersion(response.board_version);
            showToast("Задача перемещена.", { type: "success", duration: 2500 });
        } catch (error) {
            state.busy = false;
            state.pendingTaskIds.delete(taskId);
            state.columns = snapshot;
            renderBoard();
            afterBoardInteraction();
            if (error instanceof ApiError && error.status === 401) {
                handleAccessLost({ auth: true });
                return;
            }
            if (error instanceof ApiError && error.status === 409) {
                showToast(
                    "Задачу уже изменил другой участник. Доска обновлена. Попробуйте ещё раз.",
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
        const anchors = resolveMoveAnchors(currentTask.id, targetColumnId, targetPosition);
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
                        ...anchors,
                    },
                },
            );
            applyMoveResponse(currentTask.id, response);
            state.busy = false;
            state.pendingTaskIds.delete(currentTask.id);
            renderBoard();
            markOwnBoardVersion(response.board_version);
            return response;
        } catch (error) {
            state.busy = false;
            state.pendingTaskIds.delete(currentTask.id);
            renderBoard();
            afterBoardInteraction();
            if (error instanceof ApiError && error.status === 401) {
                handleAccessLost({ auth: true });
            } else if (
                error instanceof ApiError &&
                (error.status === 409 || error.status === 404 || error.status === 422)
            ) {
                await reloadBoardSafe();
            } else if (error instanceof ApiError && error.status === 403) {
                await reloadBoardSafe();
            }
            throw error;
        }
    };

    const handleColumnError = async (error, fallbackMessage) => {
        if (error instanceof ApiError && error.status === 401) {
            handleAccessLost({ auth: true });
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
            const updated = findColumn(columnId);
            if (updated) {
                updated.name = response.name;
                updated.is_completed = response.is_completed;
                updated.position = response.position;
            }
            state.busy = false;
            state.pendingColumnIds.delete(columnId);
            renderBoard();
            markOwnBoardVersion(response.board_version);
            showToast("Колонка перемещена.", { type: "success", duration: 2500 });
        } catch (error) {
            state.busy = false;
            state.pendingColumnIds.delete(columnId);
            state.columns = snapshot;
            renderBoard();
            afterBoardInteraction();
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
            afterBoardInteraction();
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
            afterBoardInteraction();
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
            afterBoardInteraction();
            if (error instanceof ApiError && error.status === 401) {
                handleAccessLost({ auth: true });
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
                state.inFlightMutations += 1;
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
                state.inFlightMutations = Math.max(0, state.inFlightMutations - 1);
                state.columns.push({
                    id: response.id,
                    name: response.name,
                    position: response.position,
                    is_completed: response.is_completed,
                    tasks: [],
                });
                state.columns.sort(compareByPosition);
                columnCreateBusy = false;
                columnCreateDirty = false;
                closeColumnCreateNow();
                renderBoard();
                markOwnBoardVersion(response.board_version);
                showToast("Колонка создана.", { type: "success" });
            } catch (error) {
                state.inFlightMutations = Math.max(0, state.inFlightMutations - 1);
                afterBoardInteraction();
                columnCreateBusy = false;
                if (columnCreateSubmit) {
                    columnCreateSubmit.disabled = false;
                }
                if (error instanceof ApiError && error.status === 401) {
                    handleAccessLost({ auth: true });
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
                state.inFlightMutations += 1;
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
                state.inFlightMutations = Math.max(0, state.inFlightMutations - 1);
                const column = findColumn(columnId);
                if (column) {
                    column.name = response.name;
                }
                columnRenameBusy = false;
                columnRenameDirty = false;
                closeColumnRenameNow();
                renderBoard();
                markOwnBoardVersion(response.board_version);
                showToast("Колонка переименована.", { type: "success" });
            } catch (error) {
                state.inFlightMutations = Math.max(0, state.inFlightMutations - 1);
                afterBoardInteraction();
                columnRenameBusy = false;
                if (columnRenameSubmit) {
                    columnRenameSubmit.disabled = false;
                }
                if (error instanceof ApiError && error.status === 401) {
                    handleAccessLost({ auth: true });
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
        requestBoardSync,
        markOwnBoardVersion,
        afterBoardInteraction,
        beginBoardMutation,
        endBoardMutation,
        handleAccessLost,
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
        onDragEnd: () => {
            afterBoardInteraction();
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
        onDragEnd: () => {
            afterBoardInteraction();
        },
    });

    const sharedCardMenu = workspace?.querySelector("[data-shared-card-menu]") || null;
    let sharedCardMenuTaskId = null;
    let sharedCardMenuTrigger = null;

    const closeSharedCardMenu = ({ restoreFocus = false } = {}) => {
        if (!(sharedCardMenu instanceof HTMLElement)) {
            return;
        }
        if (sharedCardMenu.hidden) {
            return;
        }
        sharedCardMenu.hidden = true;
        sharedCardMenu.style.left = "";
        sharedCardMenu.style.top = "";
        if (sharedCardMenuTrigger instanceof HTMLElement) {
            sharedCardMenuTrigger.setAttribute("aria-expanded", "false");
        }
        const trigger = sharedCardMenuTrigger;
        sharedCardMenuTaskId = null;
        sharedCardMenuTrigger = null;
        if (restoreFocus && trigger instanceof HTMLElement && trigger.isConnected) {
            trigger.focus({ preventScroll: true });
        }
    };

    const openSharedCardMenu = (taskId, trigger) => {
        if (!(sharedCardMenu instanceof HTMLElement) || !(trigger instanceof HTMLElement)) {
            return;
        }
        const task = findTask(taskId);
        if (!task) {
            return;
        }
        sharedCardMenuTaskId = taskId;
        sharedCardMenuTrigger = trigger;
        const actions = {
            open: true,
            edit: canEditTask(),
            move: canDragTask(task),
            assign: canAssignTask(),
            archive: canEditTask(),
        };
        let anyVisible = false;
        for (const button of sharedCardMenu.querySelectorAll("[data-shared-task-action]")) {
            const action = button.dataset.sharedTaskAction;
            const visible = Boolean(actions[action]);
            button.hidden = !visible;
            if (visible) {
                anyVisible = true;
            }
        }
        if (!anyVisible) {
            return;
        }
        sharedCardMenu.hidden = false;
        sharedCardMenu.style.position = "fixed";
        sharedCardMenu.style.right = "auto";
        sharedCardMenu.style.bottom = "auto";
        sharedCardMenu.style.left = "0px";
        sharedCardMenu.style.top = "0px";
        const triggerRect = trigger.getBoundingClientRect();
        const menuRect = sharedCardMenu.getBoundingClientRect();
        const width = menuRect.width || 210;
        const height = menuRect.height || 180;
        const left = Math.max(8, Math.min(triggerRect.right - width, window.innerWidth - width - 8));
        let top = triggerRect.bottom + 4;
        if (top + height > window.innerHeight - 8) {
            top = Math.max(8, triggerRect.top - height - 4);
        }
        sharedCardMenu.style.left = `${left}px`;
        sharedCardMenu.style.top = `${top}px`;
        trigger.setAttribute("aria-expanded", "true");
        const firstVisible = Array.from(
            sharedCardMenu.querySelectorAll("[data-shared-task-action]"),
        ).find((button) => !button.hidden);
        if (firstVisible instanceof HTMLElement) {
            firstVisible.focus({ preventScroll: true });
        }
    };

    if (sharedCardMenu instanceof HTMLElement) {
        sharedCardMenu.addEventListener("keydown", (event) => {
            if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                closeSharedCardMenu({ restoreFocus: true });
                return;
            }
            if (event.key !== "ArrowDown" && event.key !== "ArrowUp") {
                return;
            }
            const items = Array.from(
                sharedCardMenu.querySelectorAll("[data-shared-task-action]"),
            ).filter((button) => !button.hidden);
            if (!items.length) {
                return;
            }
            event.preventDefault();
            const currentIndex = items.indexOf(document.activeElement);
            const delta = event.key === "ArrowDown" ? 1 : -1;
            const nextIndex = (currentIndex + delta + items.length) % items.length;
            items[nextIndex].focus();
        });
    }
    document.addEventListener(
        "pointerdown",
        (event) => {
            if (!(sharedCardMenu instanceof HTMLElement) || sharedCardMenu.hidden) {
                return;
            }
            const target = event.target instanceof Node ? event.target : null;
            if (
                target &&
                (sharedCardMenu.contains(target) ||
                    (sharedCardMenuTrigger instanceof HTMLElement &&
                        sharedCardMenuTrigger.contains(target)))
            ) {
                return;
            }
            closeSharedCardMenu({ restoreFocus: false });
        },
        true,
    );
    document.addEventListener(
        "keydown",
        (event) => {
            if (
                event.key === "Escape" &&
                sharedCardMenu instanceof HTMLElement &&
                !sharedCardMenu.hidden &&
                !document.querySelector("dialog[open]")
            ) {
                closeSharedCardMenu({ restoreFocus: true });
            }
        },
        true,
    );
    window.addEventListener("scroll", () => closeSharedCardMenu(), true);
    window.addEventListener("resize", () => closeSharedCardMenu());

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
        const menuToggle = target.closest("[data-card-menu-toggle]");
        if (menuToggle && boardEl.contains(menuToggle)) {
            event.preventDefault();
            closeMenusIn(clickRoot);
            const card = menuToggle.closest(".task-card");
            if (!card) {
                return;
            }
            const alreadyOpen =
                sharedCardMenu instanceof HTMLElement &&
                !sharedCardMenu.hidden &&
                sharedCardMenuTaskId === card.dataset.taskId;
            if (alreadyOpen) {
                closeSharedCardMenu({ restoreFocus: true });
            } else {
                closeSharedCardMenu({ restoreFocus: false });
                openSharedCardMenu(card.dataset.taskId, menuToggle);
            }
            return;
        }
        const sharedAction = target.closest("[data-shared-task-action]");
        if (sharedAction && sharedCardMenu instanceof HTMLElement && sharedCardMenu.contains(sharedAction)) {
            event.preventDefault();
            const taskId = sharedCardMenuTaskId;
            const trigger = sharedCardMenuTrigger;
            const action = sharedAction.dataset.sharedTaskAction;
            closeSharedCardMenu({ restoreFocus: false });
            if (!taskId) {
                return;
            }
            const card = boardEl.querySelector(
                `.task-card[data-task-id="${CSS.escape(taskId)}"]`,
            );
            const cardTrigger = trigger || card?.querySelector(".task-card-title") || card;
            if (action === "open") {
                taskUI.openTaskDetail(taskId, cardTrigger);
            } else if (action === "edit") {
                taskUI.openTaskDetail(taskId, cardTrigger, { focusEdit: true });
            } else if (action === "move") {
                taskUI.openTaskDetail(taskId, cardTrigger, { focusMove: true });
            } else if (action === "assign") {
                taskUI.openTaskDetail(taskId, cardTrigger, { focusAssign: true });
            } else if (action === "archive") {
                void archiveTaskFromCardMenu(taskId);
            }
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
            if (target.closest("[data-task-open]")) {
                event.preventDefault();
                closeMenusIn(clickRoot);
                closeSharedCardMenu({ restoreFocus: false });
                taskUI.openTaskDetail(cardId, card.querySelector(".task-card-title") || card);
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
        if (boardSyncTimer) {
            window.clearTimeout(boardSyncTimer);
            boardSyncTimer = null;
        }
        boardSyncPendingSince = null;
        if (syncRetryTimer) {
            window.clearTimeout(syncRetryTimer);
            syncRetryTimer = null;
        }
        stopFallbackSync();
        if (boardSyncInFlight) {
            boardSyncInFlight.controller.abort();
            boardSyncInFlight = null;
        }
    });
    window.addEventListener("pageshow", (event) => {
        if (event.persisted && !stoppedForAccess) {
            if (!realtimeHandle || !realtimeHandle.isConnected()) {
                realtimeHandle?.reconnectNow();
            }
            requestBoardSync({ reason: "resume" });
        }
    });

    renderBoard();
    startRealtime();

    const pageParams = new URLSearchParams(window.location.search);
    if (pageParams.get("create_task") === "1") {
        const createTrigger =
            workspace?.querySelector(".project-bar-actions [data-open-create-task]") ||
            boardEl.querySelector("[data-open-create-task]");
        if (createTrigger instanceof HTMLElement) {
            taskUI.openCreateTask(createTrigger.dataset.columnId || null, createTrigger);
        }
        pageParams.delete("create_task");
        const search = pageParams.toString();
        window.history.replaceState(
            null,
            "",
            `${window.location.pathname}${search ? `?${search}` : ""}${window.location.hash}`,
        );
    }
}
