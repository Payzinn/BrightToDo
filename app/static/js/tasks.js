import { ApiError, apiRequest } from "./api.js";
import {
    bindModal,
    closeDialog,
    confirmDialog,
    formatDateTime,
    formatShortDate,
    localTodayIso,
    openDialog,
    showToast,
} from "./ui.js";

const EVENT_LABELS = {
    created: "Создание задачи",
    updated: "Изменение задачи",
    assignee_changed: "Назначение исполнителя",
    assignee_removed: "Снятие исполнителя",
    moved: "Перемещение задачи",
    completed: "Задача завершена",
    reopened: "Задача возвращена в работу",
    archived: "Задача в архиве",
    restored: "Задача восстановлена",
};

const CHANGE_LABELS = {
    title: "Название",
    description: "Описание",
    column_id: "Колонка",
    position: "Позиция",
    priority: "Приоритет",
    due_date: "Срок",
    assignee_member_id: "Исполнитель",
    completed_at: "Время завершения",
    archived_at: "Время архивации",
};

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

export function initTaskUI(app) {
    let createDirty = false;
    let detailDirty = false;
    let beforeUnloadBound = false;
    let createBusy = false;
    let detailRequest = null;
    let historyRequest = null;
    let archiveRequest = null;
    let detailState = null;
    let archiveState = { offset: 0, limit: 10, total: 0 };

    const beforeUnloadHandler = (event) => {
        event.preventDefault();
        event.returnValue = "";
    };

    const updateBeforeUnload = () => {
        const needsGuard = createDirty || detailDirty;
        if (needsGuard && !beforeUnloadBound) {
            window.addEventListener("beforeunload", beforeUnloadHandler);
            beforeUnloadBound = true;
        } else if (!needsGuard && beforeUnloadBound) {
            window.removeEventListener("beforeunload", beforeUnloadHandler);
            beforeUnloadBound = false;
        }
    };

    const redirectToLogin = () => {
        showToast("Сессия истекла. Войдите снова.", { type: "error", duration: 5000 });
        window.setTimeout(() => {
            window.location.assign("/login");
        }, 700);
    };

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

    /* ---------- Create task dialog ---------- */

    const createDialog = document.getElementById("task-create-dialog");
    const createForm = createDialog ? createDialog.querySelector("[data-task-create-form]") : null;
    const createTitle = createDialog ? createDialog.querySelector("[data-task-create-title]") : null;
    const createDescription = createDialog
        ? createDialog.querySelector("[data-task-create-description]")
        : null;
    const createColumn = createDialog
        ? createDialog.querySelector("[data-task-create-column]")
        : null;
    const createPriority = createDialog
        ? createDialog.querySelector("[data-task-create-priority]")
        : null;
    const createDue = createDialog ? createDialog.querySelector("[data-task-create-due]") : null;
    const createAssignee = createDialog
        ? createDialog.querySelector("[data-task-create-assignee]")
        : null;
    const createError = createDialog
        ? createDialog.querySelector("[data-task-create-error]")
        : null;
    const createSubmit = createDialog
        ? createDialog.querySelector("[data-task-create-submit]")
        : null;
    let createTrigger = null;

    const showCreateDialog = (columnId, trigger) => {
        if (!createDialog || !createForm) {
            return;
        }
        createTrigger = trigger instanceof HTMLElement ? trigger : document.activeElement;
        createForm.reset();
        if (createColumn) {
            const options = Array.from(createColumn.options);
            if (columnId && options.some((option) => option.value === columnId)) {
                createColumn.value = columnId;
            } else if (options.length > 0) {
                createColumn.selectedIndex = 0;
            }
        }
        if (createPriority) {
            createPriority.value = "normal";
        }
        if (createAssignee) {
            createAssignee.value = "";
        }
        createDirty = false;
        createBusy = false;
        setInlineError(createError, "");
        if (createSubmit) {
            createSubmit.disabled = false;
        }
        updateBeforeUnload();
        if (createTrigger instanceof HTMLElement) {
            createTrigger.focus({ preventScroll: true });
        }
        openDialog(createDialog, { focus: createTitle });
    };

    const closeCreateNow = () => {
        if (!createDialog) {
            return;
        }
        createDirty = false;
        createBusy = false;
        updateBeforeUnload();
        if (createForm) {
            createForm.reset();
        }
        setInlineError(createError, "");
        if (createSubmit) {
            createSubmit.disabled = false;
        }
        closeDialog(createDialog);
        if (createTrigger instanceof HTMLElement && createTrigger.isConnected) {
            createTrigger.focus({ preventScroll: true });
        }
        createTrigger = null;
    };

    const requestCloseCreate = async () => {
        if (!createDialog || !createDialog.open || createBusy) {
            return;
        }
        if (!createDirty) {
            closeCreateNow();
            return;
        }
        const discard = await confirmDialog({
            title: "Закрыть форму задачи?",
            message: "Введённые данные новой задачи не сохранены. Закрыть форму без сохранения?",
            confirmLabel: "Закрыть без сохранения",
            cancelLabel: "Продолжить редактирование",
            danger: true,
        });
        if (discard) {
            closeCreateNow();
        }
    };

    if (createDialog && createForm) {
        bindModal(createDialog, { onRequestClose: requestCloseCreate });
        for (const button of createDialog.querySelectorAll("[data-dialog-close]")) {
            button.addEventListener("click", requestCloseCreate);
        }
        createForm.addEventListener("input", () => {
            createDirty = true;
            updateBeforeUnload();
        });
        createForm.addEventListener("change", () => {
            createDirty = true;
            updateBeforeUnload();
        });
        createForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (createBusy) {
                return;
            }
            if (!createForm.reportValidity()) {
                return;
            }
            createBusy = true;
            if (createSubmit) {
                createSubmit.disabled = true;
            }
            setInlineError(createError, "");
            const payload = {
                title: createTitle ? createTitle.value : "",
                description:
                    createDescription && createDescription.value !== ""
                        ? createDescription.value
                        : null,
                column_id: createColumn ? createColumn.value : null,
                priority: createPriority ? createPriority.value : "normal",
                due_date: createDue && createDue.value ? createDue.value : null,
            };
            if (createAssignee) {
                payload.assignee_member_id = createAssignee.value || null;
            }
            try {
                const response = await apiRequest(`/api/v1/projects/${app.projectId}/tasks`, {
                    method: "POST",
                    csrf: true,
                    body: payload,
                });
                const column = app.findColumn(response.column_id);
                if (column) {
                    column.tasks.push({
                        id: response.id,
                        column_id: response.column_id,
                        title: response.title,
                        priority: response.priority,
                        due_date: response.due_date || null,
                        assignee_member_id: response.assignee_member_id || null,
                        assignee_label: app.memberLabel(response.assignee_member_id),
                        position: response.position,
                        version: response.version,
                        completed_at: response.completed_at || null,
                        archived_at: response.archived_at || null,
                    });
                    column.tasks.sort((a, b) => a.position - b.position);
                }
                app.state.boardVersion = response.board_version;
                createBusy = false;
                createDirty = false;
                closeCreateNow();
                app.renderBoard();
                showToast("Задача создана.", { type: "success" });
            } catch (error) {
                createBusy = false;
                if (createSubmit) {
                    createSubmit.disabled = false;
                }
                if (error instanceof ApiError && error.status === 401) {
                    redirectToLogin();
                    return;
                }
                setInlineError(
                    createError,
                    error instanceof Error ? error.message : "Не удалось создать задачу.",
                );
                if (error instanceof ApiError && error.status === 409) {
                    await app.reloadBoardSafe();
                }
            }
        });
    }

    /* ---------- Task detail dialog ---------- */

    const detailDialog = document.getElementById("task-detail-dialog");
    const detailTitle = detailDialog
        ? detailDialog.querySelector("[data-task-detail-title]")
        : null;
    const editTitleInput = detailDialog
        ? detailDialog.querySelector("[data-task-edit-title]")
        : null;
    const detailLoading = detailDialog
        ? detailDialog.querySelector("[data-task-detail-loading]")
        : null;
    const detailError = detailDialog
        ? detailDialog.querySelector("[data-task-detail-error]")
        : null;
    const detailContent = detailDialog
        ? detailDialog.querySelector("[data-task-detail-content]")
        : null;
    const descriptionView = detailDialog
        ? detailDialog.querySelector("[data-task-description-view]")
        : null;
    const descriptionText = detailDialog
        ? detailDialog.querySelector("[data-task-description-text]")
        : null;
    const editDescriptionButton = detailDialog
        ? detailDialog.querySelector("[data-task-edit-description-button]")
        : null;
    const editStartButton = detailDialog
        ? detailDialog.querySelector("[data-task-edit-start]")
        : null;
    const editForm = detailDialog ? detailDialog.querySelector("[data-task-edit-form]") : null;
    const editDescription = detailDialog
        ? detailDialog.querySelector("[data-task-edit-description]")
        : null;
    const editPriority = detailDialog
        ? detailDialog.querySelector("[data-task-edit-priority]")
        : null;
    const editDue = detailDialog ? detailDialog.querySelector("[data-task-edit-due]") : null;
    const editError = detailDialog ? detailDialog.querySelector("[data-task-edit-error]") : null;
    const editSubmit = detailDialog ? detailDialog.querySelector("[data-task-edit-submit]") : null;
    const editCancel = detailDialog ? detailDialog.querySelector("[data-task-edit-cancel]") : null;
    const propertyColumn = detailDialog
        ? detailDialog.querySelector("[data-task-property-column]")
        : null;
    const propertyStatus = detailDialog
        ? detailDialog.querySelector("[data-task-property-status]")
        : null;
    const propertyAssignee = detailDialog
        ? detailDialog.querySelector("[data-task-property-assignee]")
        : null;
    const propertyPriority = detailDialog
        ? detailDialog.querySelector("[data-task-property-priority]")
        : null;
    const propertyDue = detailDialog
        ? detailDialog.querySelector("[data-task-property-due]")
        : null;
    const propertyCreator = detailDialog
        ? detailDialog.querySelector("[data-task-property-creator]")
        : null;
    const propertyCreated = detailDialog
        ? detailDialog.querySelector("[data-task-property-created]")
        : null;
    const propertyCompleted = detailDialog
        ? detailDialog.querySelector("[data-task-property-completed]")
        : null;
    const moveToggle = detailDialog
        ? detailDialog.querySelector("[data-task-move-toggle]")
        : null;
    const moveForm = detailDialog ? detailDialog.querySelector("[data-task-move-form]") : null;
    const moveColumn = detailDialog
        ? detailDialog.querySelector("[data-task-move-column]")
        : null;
    const movePosition = detailDialog
        ? detailDialog.querySelector("[data-task-move-position]")
        : null;
    const moveError = detailDialog ? detailDialog.querySelector("[data-task-move-error]") : null;
    const moveSubmit = detailDialog ? detailDialog.querySelector("[data-task-move-submit]") : null;
    const moveCancel = detailDialog ? detailDialog.querySelector("[data-task-move-cancel]") : null;
    const assignToggle = detailDialog
        ? detailDialog.querySelector("[data-task-assign-toggle]")
        : null;
    const assignForm = detailDialog
        ? detailDialog.querySelector("[data-task-assign-form]")
        : null;
    const assignSelect = detailDialog
        ? detailDialog.querySelector("[data-task-assign-select]")
        : null;
    const assignError = detailDialog
        ? detailDialog.querySelector("[data-task-assign-error]")
        : null;
    const assignSubmit = detailDialog
        ? detailDialog.querySelector("[data-task-assign-submit]")
        : null;
    const assignCancel = detailDialog
        ? detailDialog.querySelector("[data-task-assign-cancel]")
        : null;
    const archiveButton = detailDialog
        ? detailDialog.querySelector("[data-task-archive]")
        : null;
    const restoreButton = detailDialog
        ? detailDialog.querySelector("[data-task-restore]")
        : null;
    const deleteButton = detailDialog ? detailDialog.querySelector("[data-task-delete]") : null;
    const detailArchived = detailDialog
        ? detailDialog.querySelector("[data-task-detail-archived]")
        : null;
    const detailProjectArchived = detailDialog
        ? detailDialog.querySelector("[data-task-detail-project-archived]")
        : null;
    const taskPageLink = detailDialog
        ? detailDialog.querySelector("[data-task-page-link]")
        : null;
    const historyStatus = detailDialog
        ? detailDialog.querySelector("[data-task-history-status]")
        : null;
    const historyList = detailDialog
        ? detailDialog.querySelector("[data-task-history-list]")
        : null;
    const historyPagination = detailDialog
        ? detailDialog.querySelector("[data-task-history-pagination]")
        : null;
    const historyPrev = detailDialog
        ? detailDialog.querySelector("[data-history-prev]")
        : null;
    const historyNext = detailDialog
        ? detailDialog.querySelector("[data-history-next]")
        : null;
    const historyPageLabel = detailDialog
        ? detailDialog.querySelector("[data-history-page-label]")
        : null;
    let detailBusy = false;

    const canEditNow = (task) => {
        return Boolean(
            task && app.state.permissions.editTask && !app.state.projectArchived && !task.archived_at,
        );
    };

    const canAssignNow = (task) => {
        return Boolean(
            task &&
                app.state.permissions.assignTask &&
                !app.state.projectArchived &&
                !task.archived_at,
        );
    };

    const canMoveTask = (task) => {
        if (!task || app.state.projectArchived || task.archived_at) {
            return false;
        }
        const permissions = app.state.permissions;
        if (permissions.moveAll) {
            return true;
        }
        return Boolean(
            permissions.moveAssigned &&
                task.assignee_member_id &&
                task.assignee_member_id === app.state.currentMemberId,
        );
    };

    const creatorLabelFor = (task) => {
        if (!task) {
            return "—";
        }
        const member = app.state.members.find((item) => item.userId === task.creator_id);
        if (member) {
            return member.label;
        }
        if (detailState && detailState.creatorFallback) {
            return detailState.creatorFallback;
        }
        return "—";
    };

    const setPropertyBadge = (element, className, text) => {
        if (!element) {
            return;
        }
        element.replaceChildren();
        element.append(createElement("span", className, text));
    };

    const renderTaskProperties = () => {
        if (!detailState || !detailState.task) {
            return;
        }
        const task = detailState.task;
        const column = app.findColumn(task.column_id);
        const editable = canEditNow(task);
        const assignable = canAssignNow(task);
        const movable = canMoveTask(task);
        const isArchived = Boolean(task.archived_at);

        if (detailTitle) {
            detailTitle.textContent = task.title;
            detailTitle.title = editable ? "Нажмите, чтобы редактировать задачу" : task.title;
            detailTitle.classList.toggle("is-editable", editable);
            detailTitle.tabIndex = editable ? 0 : -1;
        }
        if (descriptionText) {
            descriptionText.textContent =
                task.description ||
                (editable ? "Описание пока не добавлено." : "Описание не задано.");
        }
        if (editDescriptionButton) {
            editDescriptionButton.hidden = !editable;
            editDescriptionButton.textContent = task.description
                ? "Редактировать"
                : "Добавить описание";
        }
        if (editStartButton) {
            editStartButton.hidden = !editable;
        }
        if (propertyColumn) {
            propertyColumn.textContent = column ? column.name : "—";
        }
        if (propertyStatus) {
            let status = "В работе";
            let statusClass = "status-chip";
            if (isArchived) {
                status = "В архиве";
                statusClass = "status-chip status-archived";
            } else if (task.completed_at) {
                status = "Завершена";
                statusClass = "status-chip status-done";
            }
            propertyStatus.replaceChildren(createElement("span", statusClass, status));
        }
        if (propertyAssignee) {
            const label = task.assignee_label || app.memberLabel(task.assignee_member_id);
            propertyAssignee.replaceChildren();
            if (label) {
                const avatar = createElement("span", "assignee-avatar", initialsFor(label));
                avatar.setAttribute("aria-hidden", "true");
                propertyAssignee.append(
                    avatar,
                    createElement("span", "property-assignee-name", label),
                );
            } else {
                propertyAssignee.append(createElement("span", "muted", "Не назначен"));
            }
        }
        if (propertyPriority) {
            const label = app.state.priorityLabels[task.priority] || task.priority || "Обычный";
            setPropertyBadge(propertyPriority, `priority-badge priority-${task.priority}`, label);
        }
        if (propertyDue) {
            propertyDue.replaceChildren();
            if (task.due_date) {
                const overdue =
                    !task.completed_at &&
                    !isArchived &&
                    task.due_date < localTodayIso();
                const text = overdue
                    ? `Просрочено · ${formatShortDate(task.due_date)}`
                    : formatShortDate(task.due_date);
                propertyDue.append(
                    createElement(
                        "span",
                        overdue ? "due-value is-overdue-text" : "due-value",
                        text,
                    ),
                );
            } else {
                propertyDue.append(createElement("span", "muted", "Не задан"));
            }
        }
        if (propertyCreator) {
            propertyCreator.textContent = creatorLabelFor(task);
        }
        if (propertyCreated) {
            propertyCreated.textContent = task.created_at
                ? formatDateTime(task.created_at)
                : "—";
        }
        if (propertyCompleted) {
            propertyCompleted.textContent = task.completed_at
                ? formatDateTime(task.completed_at)
                : "Нет";
        }
        if (detailArchived) {
            detailArchived.hidden = !isArchived;
        }
        if (detailProjectArchived) {
            detailProjectArchived.hidden = !app.state.projectArchived;
        }
        if (moveToggle) {
            moveToggle.hidden = !movable;
        }
        if (moveForm && !movable) {
            detailState.moveOpen = false;
            moveForm.hidden = true;
        }
        if (assignToggle) {
            assignToggle.hidden = !assignable;
        }
        if (assignForm && !assignable) {
            detailState.assignOpen = false;
            assignForm.hidden = true;
        }
        if (archiveButton) {
            archiveButton.hidden = !(editable && !isArchived);
        }
        if (restoreButton) {
            restoreButton.hidden = !(app.state.permissions.editTask && !app.state.projectArchived && isArchived);
        }
        if (deleteButton) {
            deleteButton.hidden = !(
                app.state.permissions.deleteTask && !app.state.projectArchived
            );
        }
        if (taskPageLink) {
            taskPageLink.href = `/tasks/${encodeURIComponent(task.id)}`;
        }
    };

    const syncEditFields = () => {
        if (!detailState || !detailState.task) {
            return;
        }
        const task = detailState.task;
        if (editTitleInput) {
            editTitleInput.value = task.title || "";
        }
        if (editDescription) {
            editDescription.value = task.description || "";
        }
        if (editPriority) {
            editPriority.value = task.priority || "normal";
        }
        if (editDue) {
            editDue.value = task.due_date ? task.due_date.slice(0, 10) : "";
        }
    };

    const updateMovePositionLimit = () => {
        if (!moveColumn || !movePosition || !detailState || !detailState.task) {
            return;
        }
        const targetColumn = app.findColumn(moveColumn.value);
        if (!targetColumn) {
            return;
        }
        const sameColumn = targetColumn.id === detailState.task.column_id;
        const maxPosition = sameColumn
            ? Math.max(0, targetColumn.tasks.length - 1)
            : targetColumn.tasks.length;
        movePosition.max = String(maxPosition);
        const numeric = Number(movePosition.value);
        if (Number.isFinite(numeric) && numeric > maxPosition) {
            movePosition.value = String(maxPosition);
        }
    };

    const syncMoveForm = ({ force = false } = {}) => {
        if (!moveColumn || !moveForm || !detailState || !detailState.task) {
            return;
        }
        const task = detailState.task;
        if (force || moveColumn.options.length === 0) {
            moveColumn.replaceChildren();
            for (const column of app.state.columns) {
                const option = document.createElement("option");
                option.value = column.id;
                option.textContent = column.name;
                moveColumn.append(option);
            }
            moveColumn.value = task.column_id;
            if (movePosition) {
                movePosition.value = String(task.position);
            }
        }
        updateMovePositionLimit();
    };

    const syncAssignForm = ({ force = false } = {}) => {
        if (!assignSelect || !detailState || !detailState.task) {
            return;
        }
        const task = detailState.task;
        if (!force) {
            return;
        }
        const normalized = task.assignee_member_id || "";
        const exists = Array.from(assignSelect.options).some(
            (option) => option.value === normalized,
        );
        if (!exists && normalized) {
            const option = document.createElement("option");
            option.value = normalized;
            option.textContent =
                task.assignee_label || app.memberLabel(normalized) || "Текущий исполнитель";
            assignSelect.append(option);
        }
        assignSelect.value = normalized;
    };

    const setEditModeUi = () => {
        if (!detailState) {
            return;
        }
        const editing = Boolean(detailState.editing);
        if (detailTitle) {
            detailTitle.hidden = editing;
        }
        if (editTitleInput) {
            editTitleInput.hidden = !editing;
        }
        if (descriptionView) {
            descriptionView.hidden = editing;
        }
        if (editForm) {
            editForm.hidden = !editing;
        }
        if (editStartButton) {
            editStartButton.hidden = editing || !canEditNow(detailState.task);
        }
    };

    const setMoveFormUi = () => {
        if (!detailState) {
            return;
        }
        if (moveForm) {
            moveForm.hidden = !detailState.moveOpen;
        }
        if (moveToggle) {
            moveToggle.textContent = detailState.moveOpen ? "Скрыть" : "Переместить";
            moveToggle.setAttribute("aria-expanded", detailState.moveOpen ? "true" : "false");
        }
    };

    const setAssignFormUi = () => {
        if (!detailState) {
            return;
        }
        if (assignForm) {
            assignForm.hidden = !detailState.assignOpen;
        }
        if (assignToggle) {
            assignToggle.textContent = detailState.assignOpen ? "Скрыть" : "Изменить";
            assignToggle.setAttribute("aria-expanded", detailState.assignOpen ? "true" : "false");
        }
    };

    const closeMoveForm = ({ restoreFocus = false } = {}) => {
        if (!detailState) {
            return;
        }
        detailState.moveOpen = false;
        setMoveFormUi();
        setInlineError(moveError, "");
        if (restoreFocus && moveToggle) {
            moveToggle.focus();
        }
    };

    const openMoveForm = ({ focus = true } = {}) => {
        if (!detailState || !detailState.task || !canMoveTask(detailState.task)) {
            return;
        }
        if (detailState.assignOpen) {
            detailState.assignOpen = false;
            setAssignFormUi();
        }
        detailState.moveOpen = true;
        setMoveFormUi();
        syncMoveForm({ force: true });
        setInlineError(moveError, "");
        if (focus && moveColumn) {
            window.requestAnimationFrame(() => moveColumn.focus());
        }
    };

    const closeAssignForm = ({ restoreFocus = false } = {}) => {
        if (!detailState) {
            return;
        }
        detailState.assignOpen = false;
        setAssignFormUi();
        setInlineError(assignError, "");
        if (restoreFocus && assignToggle) {
            assignToggle.focus();
        }
    };

    const openAssignForm = ({ focus = true } = {}) => {
        if (!detailState || !detailState.task || !canAssignNow(detailState.task)) {
            return;
        }
        if (detailState.moveOpen) {
            detailState.moveOpen = false;
            setMoveFormUi();
        }
        detailState.assignOpen = true;
        setAssignFormUi();
        syncAssignForm({ force: true });
        setInlineError(assignError, "");
        if (focus && assignSelect) {
            window.requestAnimationFrame(() => assignSelect.focus());
        }
    };

    const populateTaskDetail = ({ resetEditValues = false, resetForms = false } = {}) => {
        if (!detailState || !detailState.task) {
            return;
        }
        renderTaskProperties();
        if (resetEditValues || !detailDirty) {
            syncEditFields();
        }
        if (resetForms) {
            syncMoveForm({ force: true });
            syncAssignForm({ force: true });
        }
        setEditModeUi();
        setMoveFormUi();
        setAssignFormUi();
    };

    const enterEditMode = ({ focus = "description" } = {}) => {
        if (!detailState || !detailState.task || !canEditNow(detailState.task)) {
            return;
        }
        if (detailState.moveOpen) {
            detailState.moveOpen = false;
            setMoveFormUi();
        }
        if (detailState.assignOpen) {
            detailState.assignOpen = false;
            setAssignFormUi();
        }
        detailState.editing = true;
        detailDirty = false;
        updateBeforeUnload();
        setInlineError(editError, "");
        syncEditFields();
        setEditModeUi();
        const target = focus === "title" ? editTitleInput : focus === "priority" ? editPriority : editDescription;
        if (target instanceof HTMLElement) {
            window.requestAnimationFrame(() => target.focus());
        }
    };

    const resetEditFieldsFromTask = () => {
        detailState.editing = false;
        detailDirty = false;
        updateBeforeUnload();
        syncEditFields();
        setEditModeUi();
        setInlineError(editError, "");
    };

    const requestCancelEdit = async () => {
        if (!detailState || !detailState.editing) {
            return;
        }
        if (!detailDirty) {
            resetEditFieldsFromTask();
            if (editStartButton) {
                editStartButton.focus();
            }
            return;
        }
        const discard = await confirmDialog({
            title: "Отменить изменения?",
            message: "Введённые изменения названия, описания или свойств не будут сохранены.",
            confirmLabel: "Отменить изменения",
            cancelLabel: "Продолжить редактирование",
            danger: true,
        });
        if (discard) {
            resetEditFieldsFromTask();
            if (editStartButton) {
                editStartButton.focus();
            }
        }
    };

    const formatChangeValue = (key, value, eventType) => {
        if (key === "position") {
            return null;
        }
        if (value === null || value === undefined || value === "") {
            if (key === "assignee_member_id") {
                return "Не назначен";
            }
            return "—";
        }
        if (key === "column_id") {
            const column = app.findColumn(String(value));
            return column ? column.name : "—";
        }
        if (key === "assignee_member_id") {
            return app.memberLabel(String(value)) || "Участник";
        }
        if (key === "priority") {
            return app.state.priorityLabels[String(value)] || String(value);
        }
        if (key === "due_date") {
            return formatShortDate(String(value));
        }
        if (key === "completed_at" || key === "archived_at") {
            return formatDateTime(String(value));
        }
        if (key === "description") {
            const raw = String(value);
            if (eventType === "created") {
                return raw.length > 60 ? `${raw.slice(0, 57)}…` : raw;
            }
            return "изменено";
        }
        if (typeof value === "boolean") {
            return value ? "да" : "нет";
        }
        return String(value);
    };

    const renderHistory = () => {
        if (!historyList || !detailState) {
            return;
        }
        historyList.replaceChildren();
        const { items, total, limit, offset } = detailState.history || {
            items: [],
            total: 0,
            limit: 10,
            offset: 0,
        };
        if (!items.length) {
            if (historyStatus) {
                historyStatus.textContent = "История пока пуста.";
            }
            if (historyPagination) {
                historyPagination.hidden = true;
            }
            return;
        }
        if (historyStatus) {
            historyStatus.textContent = `Всего событий: ${total}`;
        }
        for (const event of items) {
            const item = createElement("li", "history-item");
            const dot = createElement("div", "history-dot");
            dot.setAttribute("aria-hidden", "true");
            const content = createElement("div", "history-item-content");
            content.append(
                createElement(
                    "div",
                    "item-title",
                    EVENT_LABELS[event.event_type] || event.event_type,
                ),
            );
            const metaText = `${formatDateTime(event.created_at)} · ${event.actor_label || "Система"}`;
            content.append(createElement("div", "muted", metaText));
            const changes = event.changes || {};
            const keys = Object.keys(changes);
            if (keys.length > 0) {
                const changesWrap = createElement("div", "history-changes");
                for (const key of keys) {
                    const value = formatChangeValue(key, changes[key], event.event_type);
                    if (value === null) {
                        continue;
                    }
                    const label = CHANGE_LABELS[key] || key;
                    changesWrap.append(
                        createElement("span", "history-change", `${label}: ${value}`),
                    );
                }
                if (changesWrap.childElementCount > 0) {
                    content.append(changesWrap);
                }
            }
            item.append(dot, content);
            historyList.append(item);
        }
        const totalPages = Math.max(1, Math.ceil(total / limit));
        const currentPage = Math.floor(offset / limit) + 1;
        if (historyPagination) {
            historyPagination.hidden = totalPages <= 1;
        }
        if (historyPageLabel) {
            historyPageLabel.textContent = `Страница ${currentPage} из ${totalPages}`;
        }
        if (historyPrev) {
            historyPrev.disabled = currentPage <= 1;
        }
        if (historyNext) {
            historyNext.disabled = currentPage >= totalPages;
        }
    };

    const loadHistory = async (page = 1) => {
        if (!detailState || !detailState.task) {
            return;
        }
        if (historyRequest) {
            historyRequest.abort();
        }
        const controller = new AbortController();
        historyRequest = controller;
        const limit = 10;
        const offset = Math.max(0, (page - 1) * limit);
        if (historyStatus) {
            historyStatus.textContent = "Загрузка истории…";
        }
        try {
            const response = await apiRequest(
                `/api/v1/tasks/${encodeURIComponent(detailState.task.id)}/history?limit=${limit}&offset=${offset}`,
                { signal: controller.signal },
            );
            if (historyRequest !== controller || !detailState) {
                return;
            }
            detailState.history = response;
            if (!detailState.creatorFallback && Array.isArray(response.items)) {
                const createdEvent = response.items.find((event) => event.event_type === "created");
                if (createdEvent && createdEvent.actor_label) {
                    const task = detailState.task;
                    const member = app.state.members.find((item) => item.userId === task.creator_id);
                    if (!member) {
                        detailState.creatorFallback = createdEvent.actor_label;
                        if (propertyCreator) {
                            propertyCreator.textContent = createdEvent.actor_label;
                        }
                    }
                }
            }
            renderHistory();
        } catch (error) {
            if (error && error.name === "AbortError") {
                return;
            }
            if (historyRequest !== controller) {
                return;
            }
            if (historyStatus) {
                historyStatus.textContent = "Не удалось загрузить историю изменений.";
            }
            if (error instanceof ApiError && error.status === 401) {
                redirectToLogin();
            }
        } finally {
            if (historyRequest === controller) {
                historyRequest = null;
            }
        }
    };

    const syncDetailTaskFromBoard = () => {
        if (!detailState || !detailState.task) {
            return;
        }
        const previous = detailState.task;
        const fresh = app.findTask(detailState.task.id);
        if (fresh) {
            if (fresh.description === undefined) {
                fresh.description = previous.description || "";
            }
            if (!fresh.created_at && previous.created_at) {
                fresh.created_at = previous.created_at;
            }
            if (!fresh.creator_id && previous.creator_id) {
                fresh.creator_id = previous.creator_id;
            }
            detailState.task = fresh;
        }
    };

    const closeDetailNow = () => {
        if (detailRequest) {
            detailRequest.abort();
            detailRequest = null;
        }
        if (historyRequest) {
            historyRequest.abort();
            historyRequest = null;
        }
        const trigger = detailState ? detailState.trigger : null;
        const taskId = detailState ? detailState.taskId : null;
        detailDirty = false;
        detailBusy = false;
        updateBeforeUnload();
        if (detailDialog) {
            closeDialog(detailDialog);
        }
        detailState = null;
        let focusTarget = trigger;
        if ((!(focusTarget instanceof HTMLElement) || !focusTarget.isConnected) && taskId) {
            focusTarget = document.querySelector(
                `.task-card[data-task-id="${CSS.escape(taskId)}"] .task-card-title`,
            );
        }
        if (focusTarget instanceof HTMLElement && focusTarget.isConnected) {
            focusTarget.focus({ preventScroll: true });
        }
    };

    const requestCloseTaskDetail = async () => {
        if (!detailDialog || !detailDialog.open || detailBusy) {
            return;
        }
        if (!detailDirty) {
            closeDetailNow();
            return;
        }
        const discard = await confirmDialog({
            title: "Закрыть окно задачи?",
            message: "В форме есть несохранённые изменения. Закрыть окно без сохранения?",
            confirmLabel: "Закрыть без сохранения",
            cancelLabel: "Продолжить редактирование",
            danger: true,
        });
        if (discard) {
            closeDetailNow();
        }
    };

    const openTaskDetail = async (taskId, trigger, options = {}) => {
        if (!detailDialog) {
            window.location.assign(`/tasks/${encodeURIComponent(taskId)}`);
            return;
        }
        const { focusMove = false, focusAssign = false, focusEdit = false } = options;
        if (detailRequest) {
            detailRequest.abort();
            detailRequest = null;
        }
        if (historyRequest) {
            historyRequest.abort();
            historyRequest = null;
        }
        if (detailDirty && detailState && detailState.taskId !== taskId) {
            const discard = await confirmDialog({
                title: "Открыть другую задачу?",
                message: "В текущей форме есть несохранённые изменения. Они будут потеряны.",
                confirmLabel: "Открыть без сохранения",
                cancelLabel: "Продолжить редактирование",
                danger: true,
            });
            if (!discard) {
                return;
            }
            detailDirty = false;
            updateBeforeUnload();
        }
        const initialTask = app.findTask(taskId);
        detailState = {
            taskId,
            task: initialTask ? { ...initialTask } : null,
            trigger: trigger instanceof HTMLElement ? trigger : document.activeElement,
            history: null,
            editing: false,
            moveOpen: false,
            assignOpen: false,
            creatorFallback: null,
            dirty: false,
        };
        detailBusy = false;
        detailDirty = false;
        updateBeforeUnload();
        setInlineError(detailError, "");
        setInlineError(editError, "");
        setInlineError(assignError, "");
        setInlineError(moveError, "");
        if (detailLoading) {
            detailLoading.hidden = false;
        }
        if (detailContent) {
            detailContent.hidden = true;
        }
        if (detailTitle) {
            detailTitle.textContent = initialTask ? initialTask.title : "Задача";
            detailTitle.hidden = false;
        }
        if (editTitleInput) {
            editTitleInput.hidden = true;
            editTitleInput.value = initialTask ? initialTask.title : "";
        }
        if (editForm) {
            editForm.hidden = true;
        }
        if (moveForm) {
            moveForm.hidden = true;
        }
        if (assignForm) {
            assignForm.hidden = true;
        }
        if (historyList) {
            historyList.replaceChildren();
        }
        if (historyPagination) {
            historyPagination.hidden = true;
        }
        if (historyStatus) {
            historyStatus.textContent = "";
        }
        if (detailState.trigger instanceof HTMLElement) {
            detailState.trigger.focus({ preventScroll: true });
        }
        openDialog(detailDialog, { focus: null });
        const controller = new AbortController();
        detailRequest = controller;
        try {
            const task = await apiRequest(`/api/v1/tasks/${encodeURIComponent(taskId)}`, {
                signal: controller.signal,
            });
            if (detailRequest !== controller || !detailState) {
                return;
            }
            const boardTask = app.findTask(taskId);
            if (boardTask) {
                Object.assign(boardTask, {
                    title: task.title,
                    description: task.description || "",
                    priority: task.priority,
                    due_date: task.due_date || null,
                    assignee_member_id: task.assignee_member_id || null,
                    assignee_label: app.memberLabel(task.assignee_member_id),
                    column_id: task.column_id,
                    position: task.position,
                    version: task.version,
                    created_at: task.created_at,
                    updated_at: task.updated_at,
                    creator_id: task.creator_id,
                    completed_at: task.completed_at || null,
                    archived_at: task.archived_at || null,
                });
                detailState.task = boardTask;
            } else {
                detailState.task = {
                    ...task,
                    assignee_label: app.memberLabel(task.assignee_member_id),
                    description: task.description || "",
                };
            }
            if (detailLoading) {
                detailLoading.hidden = true;
            }
            if (detailContent) {
                detailContent.hidden = false;
            }
            populateTaskDetail({ resetEditValues: true, resetForms: true });
            loadHistory(1);
            if (focusMove) {
                window.requestAnimationFrame(() => openMoveForm({ focus: true }));
            } else if (focusAssign) {
                window.requestAnimationFrame(() => openAssignForm({ focus: true }));
            } else if (focusEdit) {
                window.requestAnimationFrame(() => enterEditMode({ focus: "description" }));
            }
        } catch (error) {
            if (error && error.name === "AbortError") {
                return;
            }
            if (detailRequest !== controller) {
                return;
            }
            if (detailLoading) {
                detailLoading.hidden = true;
            }
            if (error instanceof ApiError && error.status === 401) {
                redirectToLogin();
                return;
            }
            let message = error instanceof Error ? error.message : "Не удалось загрузить задачу.";
            if (error instanceof ApiError && error.status === 404) {
                message = "Задача не найдена. Возможно, она была удалена.";
                app.reloadBoardSafe();
            }
            setInlineError(detailError, message);
        } finally {
            if (detailRequest === controller) {
                detailRequest = null;
            }
        }
    };

    if (detailDialog) {
        bindModal(detailDialog, { onRequestClose: requestCloseTaskDetail });
        const detailClose = detailDialog.querySelector("[data-task-detail-close]");
        if (detailClose) {
            detailClose.addEventListener("click", requestCloseTaskDetail);
        }
        if (detailTitle) {
            detailTitle.addEventListener("click", () => {
                if (detailState && canEditNow(detailState.task)) {
                    enterEditMode({ focus: "description" });
                }
            });
            detailTitle.addEventListener("keydown", (event) => {
                if (
                    (event.key === "Enter" || event.key === " ") &&
                    detailState &&
                    canEditNow(detailState.task)
                ) {
                    event.preventDefault();
                    enterEditMode({ focus: "description" });
                }
            });
        }
        if (editStartButton) {
            editStartButton.addEventListener("click", () => enterEditMode({ focus: "description" }));
        }
        if (editDescriptionButton) {
            editDescriptionButton.addEventListener("click", () => {
                enterEditMode({ focus: "description" });
            });
        }
        if (editTitleInput) {
            editTitleInput.addEventListener("input", () => {
                if (detailState && detailState.editing) {
                    detailDirty = true;
                    updateBeforeUnload();
                }
            });
        }
        if (editForm) {
            editForm.addEventListener("input", () => {
                if (detailState && detailState.editing) {
                    detailDirty = true;
                    updateBeforeUnload();
                }
            });
            editForm.addEventListener("submit", async (event) => {
                event.preventDefault();
                if (!detailState || !detailState.task || detailBusy) {
                    return;
                }
                if (!editForm.reportValidity()) {
                    return;
                }
                detailBusy = true;
                if (editSubmit) {
                    editSubmit.disabled = true;
                }
                setInlineError(editError, "");
                const taskId = detailState.task.id;
                const payload = {
                    title: editTitleInput ? editTitleInput.value : detailState.task.title,
                    description:
                        editDescription && editDescription.value !== ""
                            ? editDescription.value
                            : null,
                    priority: editPriority ? editPriority.value : "normal",
                    due_date: editDue && editDue.value ? editDue.value : null,
                    expected_task_version: detailState.task.version,
                };
                try {
                    const response = await apiRequest(`/api/v1/tasks/${encodeURIComponent(taskId)}`, {
                        method: "PATCH",
                        csrf: true,
                        body: payload,
                    });
                    app.state.boardVersion = response.board_version;
                    let boardTask = app.findTask(taskId);
                    if (boardTask) {
                        Object.assign(boardTask, {
                            title: response.title,
                            description: response.description || "",
                            priority: response.priority,
                            due_date: response.due_date || null,
                            version: response.version,
                            updated_at: response.updated_at,
                            completed_at: response.completed_at || null,
                            archived_at: response.archived_at || null,
                        });
                    }
                    if (detailState) {
                        detailState.task = boardTask || {
                            ...detailState.task,
                            ...response,
                            description: response.description || "",
                        };
                        detailDirty = false;
                        detailState.dirty = false;
                        detailState.editing = false;
                        updateBeforeUnload();
                        populateTaskDetail({ resetEditValues: true, resetForms: false });
                        syncMoveForm({ force: false });
                        syncAssignForm({ force: false });
                    }
                    app.renderBoard();
                    showToast("Изменения сохранены.", { type: "success" });
                    loadHistory(1);
                    if (editStartButton) {
                        editStartButton.focus();
                    }
                } catch (error) {
                    if (error instanceof ApiError && error.status === 401) {
                        redirectToLogin();
                        return;
                    }
                    if (error instanceof ApiError && error.status === 409) {
                        await app.reloadBoardSafe();
                        syncDetailTaskFromBoard();
                        if (detailState) {
                            renderTaskProperties();
                            setEditModeUi();
                        }
                        setInlineError(
                            editError,
                            "Задачу изменили в другом окне. Актуальные данные загружены, ваши введённые значения сохранены — проверьте их и сохраните снова.",
                        );
                    } else {
                        setInlineError(
                            editError,
                            error instanceof Error ? error.message : "Не удалось сохранить задачу.",
                        );
                    }
                } finally {
                    detailBusy = false;
                    if (editSubmit) {
                        editSubmit.disabled = false;
                    }
                }
            });
        }
        if (editCancel) {
            editCancel.addEventListener("click", requestCancelEdit);
        }

        if (moveColumn) {
            moveColumn.addEventListener("change", updateMovePositionLimit);
        }
        if (moveToggle) {
            moveToggle.addEventListener("click", () => {
                if (!detailState) {
                    return;
                }
                if (detailState.moveOpen) {
                    closeMoveForm({ restoreFocus: false });
                } else {
                    openMoveForm({ focus: true });
                }
            });
        }
        if (moveCancel) {
            moveCancel.addEventListener("click", () => closeMoveForm({ restoreFocus: true }));
        }
        if (moveForm) {
            moveForm.addEventListener("submit", async (event) => {
                event.preventDefault();
                if (!detailState || !detailState.task || detailBusy) {
                    return;
                }
                if (!moveForm.reportValidity()) {
                    return;
                }
                const targetColumnId = moveColumn ? moveColumn.value : "";
                const targetPositionRaw = movePosition ? movePosition.value : "";
                const targetPosition = Number.parseInt(targetPositionRaw, 10);
                if (!targetColumnId || !Number.isInteger(targetPosition) || targetPosition < 0) {
                    setInlineError(moveError, "Укажите корректную колонку и позицию.");
                    return;
                }
                detailBusy = true;
                if (moveSubmit) {
                    moveSubmit.disabled = true;
                }
                setInlineError(moveError, "");
                const taskId = detailState.task.id;
                try {
                    await app.moveTaskFromForm(detailState.task, targetColumnId, targetPosition);
                    syncDetailTaskFromBoard();
                    if (detailState) {
                        renderTaskProperties();
                        syncMoveForm({ force: true });
                        detailState.moveOpen = false;
                        setMoveFormUi();
                        if (!detailDirty) {
                            syncEditFields();
                        }
                        syncAssignForm({ force: false });
                        loadHistory(1);
                    }
                    showToast("Задача перемещена.", { type: "success" });
                } catch (error) {
                    if (error instanceof ApiError && error.status === 401) {
                        redirectToLogin();
                        return;
                    }
                    if (error instanceof ApiError && error.status === 409) {
                        syncDetailTaskFromBoard();
                        if (detailState) {
                            renderTaskProperties();
                            detailState.moveOpen = true;
                            setMoveFormUi();
                        }
                        setInlineError(
                            moveError,
                            "Доска изменена другим пользователем. Актуальные данные загружены — проверьте колонку и позицию и повторите перемещение.",
                        );
                    } else {
                        setInlineError(
                            moveError,
                            error instanceof Error ? error.message : "Не удалось переместить задачу.",
                        );
                    }
                } finally {
                    detailBusy = false;
                    if (moveSubmit) {
                        moveSubmit.disabled = false;
                    }
                }
            });
        }

        if (assignToggle) {
            assignToggle.addEventListener("click", () => {
                if (!detailState) {
                    return;
                }
                if (detailState.assignOpen) {
                    closeAssignForm({ restoreFocus: false });
                } else {
                    openAssignForm({ focus: true });
                }
            });
        }
        if (assignCancel) {
            assignCancel.addEventListener("click", () => closeAssignForm({ restoreFocus: true }));
        }
        if (assignForm) {
            assignForm.addEventListener("submit", async (event) => {
                event.preventDefault();
                if (!detailState || !detailState.task || detailBusy) {
                    return;
                }
                detailBusy = true;
                if (assignSubmit) {
                    assignSubmit.disabled = true;
                }
                setInlineError(assignError, "");
                const taskId = detailState.task.id;
                try {
                    const response = await apiRequest(
                        `/api/v1/tasks/${encodeURIComponent(taskId)}/assign`,
                        {
                            method: "POST",
                            csrf: true,
                            body: {
                                assignee_member_id: assignSelect ? assignSelect.value || null : null,
                                expected_task_version: detailState.task.version,
                            },
                        },
                    );
                    app.state.boardVersion = response.board_version;
                    const boardTask = app.findTask(taskId);
                    if (boardTask) {
                        Object.assign(boardTask, {
                            assignee_member_id: response.assignee_member_id || null,
                            assignee_label: app.memberLabel(response.assignee_member_id),
                            version: response.version,
                            updated_at: response.updated_at,
                        });
                    }
                    if (detailState) {
                        detailState.task = boardTask || {
                            ...detailState.task,
                            assignee_member_id: response.assignee_member_id || null,
                            assignee_label: app.memberLabel(response.assignee_member_id),
                            version: response.version,
                        };
                        renderTaskProperties();
                        syncAssignForm({ force: true });
                        detailState.assignOpen = false;
                        setAssignFormUi();
                        if (!detailDirty) {
                            syncEditFields();
                        }
                        syncMoveForm({ force: false });
                    }
                    app.renderBoard();
                    showToast("Исполнитель сохранён.", { type: "success" });
                    loadHistory(1);
                } catch (error) {
                    if (error instanceof ApiError && error.status === 401) {
                        redirectToLogin();
                        return;
                    }
                    if (error instanceof ApiError && error.status === 409) {
                        await app.reloadBoardSafe();
                        syncDetailTaskFromBoard();
                        if (detailState) {
                            renderTaskProperties();
                            detailState.assignOpen = true;
                            setAssignFormUi();
                        }
                        setInlineError(
                            assignError,
                            "Задачу изменили в другом окне. Актуальные данные загружены, повторите назначение.",
                        );
                    } else {
                        setInlineError(
                            assignError,
                            error instanceof Error ? error.message : "Не удалось сохранить исполнителя.",
                        );
                    }
                } finally {
                    detailBusy = false;
                    if (assignSubmit) {
                        assignSubmit.disabled = false;
                    }
                }
            });
        }

        if (archiveButton) {
            archiveButton.addEventListener("click", async () => {
                if (!detailState || !detailState.task || detailBusy) {
                    return;
                }
                const task = detailState.task;
                const suffix = detailDirty
                    ? " Несохранённые изменения в форме редактирования не будут применены."
                    : "";
                const confirmed = await confirmDialog({
                    title: "Отправить задачу в архив?",
                    message: `Задача «${task.title}» будет скрыта с доски и перемещена в архив.${suffix}`,
                    confirmLabel: "В архив",
                    cancelLabel: "Отмена",
                });
                if (!confirmed) {
                    return;
                }
                detailBusy = true;
                archiveButton.disabled = true;
                try {
                    await apiRequest(`/api/v1/tasks/${encodeURIComponent(task.id)}/archive`, {
                        method: "POST",
                        csrf: true,
                        body: { expected_task_version: task.version },
                    });
                    detailDirty = false;
                    detailBusy = false;
                    closeDetailNow();
                    await app.reloadBoardSafe();
                    showToast("Задача отправлена в архив.", { type: "success" });
                } catch (error) {
                    if (error instanceof ApiError && error.status === 401) {
                        redirectToLogin();
                        return;
                    }
                    showToast(
                        error instanceof Error ? error.message : "Не удалось архивировать задачу.",
                        { type: "error" },
                    );
                    await app.reloadBoardSafe();
                    syncDetailTaskFromBoard();
                    if (detailState) {
                        renderTaskProperties();
                    }
                } finally {
                    detailBusy = false;
                    archiveButton.disabled = false;
                }
            });
        }

        if (restoreButton) {
            restoreButton.addEventListener("click", async () => {
                if (!detailState || !detailState.task || detailBusy) {
                    return;
                }
                const task = detailState.task;
                detailBusy = true;
                restoreButton.disabled = true;
                try {
                    await apiRequest(`/api/v1/tasks/${encodeURIComponent(task.id)}/restore`, {
                        method: "POST",
                        csrf: true,
                        body: { expected_task_version: task.version },
                    });
                    detailDirty = false;
                    detailBusy = false;
                    closeDetailNow();
                    await app.reloadBoardSafe();
                    showToast("Задача восстановлена.", { type: "success" });
                } catch (error) {
                    if (error instanceof ApiError && error.status === 401) {
                        redirectToLogin();
                        return;
                    }
                    showToast(
                        error instanceof Error ? error.message : "Не удалось восстановить задачу.",
                        { type: "error" },
                    );
                    await app.reloadBoardSafe();
                    syncDetailTaskFromBoard();
                    if (detailState) {
                        renderTaskProperties();
                    }
                } finally {
                    detailBusy = false;
                    restoreButton.disabled = false;
                }
            });
        }

        if (deleteButton) {
            deleteButton.addEventListener("click", async () => {
                if (!detailState || !detailState.task || detailBusy) {
                    return;
                }
                const task = detailState.task;
                const confirmed = await confirmDialog({
                    title: "Удалить задачу?",
                    message: `Задача «${task.title}» будет удалена без возможности восстановления.`,
                    confirmLabel: "Удалить задачу",
                    cancelLabel: "Отмена",
                    danger: true,
                });
                if (!confirmed) {
                    return;
                }
                detailBusy = true;
                deleteButton.disabled = true;
                try {
                    await apiRequest(`/api/v1/tasks/${encodeURIComponent(task.id)}`, {
                        method: "DELETE",
                        csrf: true,
                        body: { confirm: true, expected_task_version: task.version },
                    });
                    detailDirty = false;
                    detailBusy = false;
                    closeDetailNow();
                    await app.reloadBoardSafe();
                    showToast("Задача удалена.", { type: "success" });
                } catch (error) {
                    if (error instanceof ApiError && error.status === 401) {
                        redirectToLogin();
                        return;
                    }
                    showToast(
                        error instanceof Error ? error.message : "Не удалось удалить задачу.",
                        { type: "error" },
                    );
                    if (error instanceof ApiError && error.status === 404) {
                        detailBusy = false;
                        closeDetailNow();
                    }
                    await app.reloadBoardSafe();
                    syncDetailTaskFromBoard();
                    if (detailState) {
                        renderTaskProperties();
                    }
                } finally {
                    detailBusy = false;
                    deleteButton.disabled = false;
                }
            });
        }

        if (historyPrev) {
            historyPrev.addEventListener("click", () => {
                if (!detailState || !detailState.history) {
                    return;
                }
                const { offset, limit } = detailState.history;
                loadHistory(Math.max(1, Math.floor(offset / limit)));
            });
        }
        if (historyNext) {
            historyNext.addEventListener("click", () => {
                if (!detailState || !detailState.history) {
                    return;
                }
                const { offset, limit, total } = detailState.history;
                const nextPage = Math.floor(offset / limit) + 2;
                if (nextPage <= Math.max(1, Math.ceil(total / limit))) {
                    loadHistory(nextPage);
                }
            });
        }
    }

    /* ---------- Archive dialog ---------- */

    const archiveDialog = document.getElementById("archive-dialog");
    const archiveSummary = archiveDialog
        ? archiveDialog.querySelector("[data-archive-summary]")
        : null;
    const archiveError = archiveDialog
        ? archiveDialog.querySelector("[data-archive-error]")
        : null;
    const archiveList = archiveDialog
        ? archiveDialog.querySelector("[data-archive-list]")
        : null;
    const archiveEmpty = archiveDialog
        ? archiveDialog.querySelector("[data-archive-empty]")
        : null;
    const archivePagination = archiveDialog
        ? archiveDialog.querySelector("[data-archive-pagination]")
        : null;
    const archivePrev = archiveDialog
        ? archiveDialog.querySelector("[data-archive-prev]")
        : null;
    const archiveNext = archiveDialog
        ? archiveDialog.querySelector("[data-archive-next]")
        : null;
    const archivePageLabel = archiveDialog
        ? archiveDialog.querySelector("[data-archive-page-label]")
        : null;
    let archiveTrigger = null;

    const closeArchive = () => {
        if (archiveRequest) {
            archiveRequest.abort();
            archiveRequest = null;
        }
        const trigger = archiveTrigger;
        if (archiveDialog) {
            closeDialog(archiveDialog);
        }
        archiveTrigger = null;
        if (trigger instanceof HTMLElement && trigger.isConnected) {
            trigger.focus({ preventScroll: true });
        }
    };

    const renderArchiveItems = (items) => {
        if (!archiveList) {
            return;
        }
        archiveList.replaceChildren();
        for (const item of items) {
            const row = createElement("li", "archive-item");
            const info = createElement("div", "archive-item-info");
            const titleLink = createElement("a", "archive-item-title", item.title);
            titleLink.href = `/tasks/${encodeURIComponent(item.id)}`;
            info.append(titleLink);
            const meta = createElement("div", "archive-item-meta");
            const priority = app.state.priorityLabels[item.priority] || item.priority;
            meta.append(createElement("span", `priority-badge priority-${item.priority}`, priority));
            if (item.due_date) {
                meta.append(createElement("span", "", `Срок: ${formatShortDate(item.due_date)}`));
            }
            if (item.assignee_label) {
                meta.append(createElement("span", "", `Исполнитель: ${item.assignee_label}`));
            }
            meta.append(
                createElement("span", "", `В архиве с ${formatDateTime(item.archived_at)}`),
            );
            info.append(meta);
            const actions = createElement("div", "archive-item-actions");
            if (app.state.permissions.editTask && !app.state.projectArchived) {
                const restore = createElement(
                    "button",
                    "button button-secondary button-small",
                    "Восстановить",
                );
                restore.type = "button";
                restore.addEventListener("click", async () => {
                    if (restore.disabled) {
                        return;
                    }
                    restore.disabled = true;
                    setInlineError(archiveError, "");
                    try {
                        await apiRequest(`/api/v1/tasks/${encodeURIComponent(item.id)}/restore`, {
                            method: "POST",
                            csrf: true,
                            body: { expected_task_version: item.version },
                        });
                        showToast("Задача восстановлена.", { type: "success" });
                        await app.reloadBoardSafe();
                        await loadArchive(archiveState.offset);
                    } catch (error) {
                        if (error instanceof ApiError && error.status === 401) {
                            redirectToLogin();
                            return;
                        }
                        setInlineError(
                            archiveError,
                            error instanceof Error ? error.message : "Не удалось восстановить задачу.",
                        );
                        if (error instanceof ApiError && error.status === 409) {
                            await app.reloadBoardSafe();
                            await loadArchive(archiveState.offset);
                        } else {
                            restore.disabled = false;
                        }
                    }
                });
                actions.append(restore);
            }
            row.append(info, actions);
            archiveList.append(row);
        }
    };

    const loadArchive = async (offset) => {
        if (!archiveDialog) {
            return;
        }
        if (archiveRequest) {
            archiveRequest.abort();
        }
        const controller = new AbortController();
        archiveRequest = controller;
        setInlineError(archiveError, "");
        if (archiveSummary) {
            archiveSummary.textContent = "Загрузка архива…";
        }
        if (archiveEmpty) {
            archiveEmpty.hidden = true;
        }
        if (archivePagination) {
            archivePagination.hidden = true;
        }
        const limit = archiveState.limit;
        const safeOffset = Math.max(0, offset);
        try {
            const response = await apiRequest(
                `/api/v1/projects/${encodeURIComponent(app.projectId)}/archive/tasks?limit=${limit}&offset=${safeOffset}`,
                { signal: controller.signal },
            );
            if (archiveRequest !== controller) {
                return;
            }
            archiveState = { offset: safeOffset, limit, total: response.total || 0 };
            const items = response.items || [];
            if (items.length === 0 && safeOffset > 0 && response.total > 0) {
                await loadArchive(Math.max(0, safeOffset - limit));
                return;
            }
            renderArchiveItems(items);
            if (archiveSummary) {
                archiveSummary.textContent =
                    response.total > 0
                        ? `Всего в архиве: ${response.total}`
                        : "В архиве нет задач.";
            }
            if (archiveEmpty) {
                archiveEmpty.hidden = items.length > 0;
            }
            const totalPages = Math.max(1, Math.ceil((response.total || 0) / limit));
            const page = Math.floor(safeOffset / limit) + 1;
            if (archivePagination) {
                archivePagination.hidden = totalPages <= 1;
            }
            if (archivePageLabel) {
                archivePageLabel.textContent = `Страница ${page} из ${totalPages}`;
            }
            if (archivePrev) {
                archivePrev.disabled = page <= 1;
            }
            if (archiveNext) {
                archiveNext.disabled = page >= totalPages;
            }
        } catch (error) {
            if (error && error.name === "AbortError") {
                return;
            }
            if (archiveRequest !== controller) {
                return;
            }
            if (error instanceof ApiError && error.status === 401) {
                redirectToLogin();
                return;
            }
            if (archiveSummary) {
                archiveSummary.textContent = "";
            }
            if (archiveList) {
                archiveList.replaceChildren();
            }
            if (archiveEmpty) {
                archiveEmpty.hidden = true;
            }
            setInlineError(
                archiveError,
                error instanceof Error ? error.message : "Не удалось загрузить архив.",
            );
        } finally {
            if (archiveRequest === controller) {
                archiveRequest = null;
            }
        }
    };

    const openArchive = (trigger) => {
        if (!archiveDialog) {
            return;
        }
        archiveTrigger = trigger instanceof HTMLElement ? trigger : document.activeElement;
        if (archiveTrigger instanceof HTMLElement) {
            archiveTrigger.focus({ preventScroll: true });
        }
        if (archiveList) {
            archiveList.replaceChildren();
        }
        if (archiveSummary) {
            archiveSummary.textContent = "Загрузка архива…";
        }
        if (archivePageLabel) {
            archivePageLabel.textContent = "";
        }
        if (archivePagination) {
            archivePagination.hidden = true;
        }
        setInlineError(archiveError, "");
        const closeButton = archiveDialog.querySelector("[data-archive-close]");
        openDialog(archiveDialog, { focus: closeButton });
        loadArchive(0);
    };

    if (archiveDialog) {
        bindModal(archiveDialog, { onRequestClose: closeArchive });
        const closeButton = archiveDialog.querySelector("[data-archive-close]");
        if (closeButton) {
            closeButton.addEventListener("click", closeArchive);
        }
        if (archivePrev) {
            archivePrev.addEventListener("click", () => {
                loadArchive(Math.max(0, archiveState.offset - archiveState.limit));
            });
        }
        if (archiveNext) {
            archiveNext.addEventListener("click", () => {
                loadArchive(archiveState.offset + archiveState.limit);
            });
        }
    }

    return {
        openTaskDetail,
        openCreateTask: showCreateDialog,
        openArchive,
    };
}
