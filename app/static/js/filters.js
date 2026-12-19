function normalizeQuery(value) {
    return value.trim().toLocaleLowerCase("ru-RU");
}

export function createBoardFilters({ root, onChange }) {
    const searchInput = root.querySelector("[data-filter-search]");
    const assigneeSelect = root.querySelector("[data-filter-assignee]");
    const prioritySelect = root.querySelector("[data-filter-priority]");
    const dueSelect = root.querySelector("[data-filter-due]");
    const resetButton = root.querySelector("[data-filter-reset]");
    const statusElement = root.parentElement?.querySelector("[data-filter-status]") || null;

    const state = {
        search: "",
        assignee: "",
        priority: "",
        due: "",
    };

    const syncFromInputs = () => {
        state.search = searchInput ? searchInput.value : "";
        state.assignee = assigneeSelect ? assigneeSelect.value : "";
        state.priority = prioritySelect ? prioritySelect.value : "";
        state.due = dueSelect ? dueSelect.value : "";
    };

    const isActive = () => {
        return Boolean(
            normalizeQuery(state.search) || state.assignee || state.priority || state.due,
        );
    };

    const matches = (task, todayIso) => {
        const query = normalizeQuery(state.search);
        if (query) {
            const title = String(task.title || "").toLocaleLowerCase("ru-RU");
            if (!title.includes(query)) {
                return false;
            }
        }
        if (state.assignee === "__none__") {
            if (task.assignee_member_id) {
                return false;
            }
        } else if (state.assignee && task.assignee_member_id !== state.assignee) {
            return false;
        }
        if (state.priority && task.priority !== state.priority) {
            return false;
        }
        const overdue = Boolean(task.due_date && !task.completed_at && task.due_date < todayIso);
        if (state.due === "overdue" && !overdue) {
            return false;
        }
        if (state.due === "due" && !task.due_date) {
            return false;
        }
        if (state.due === "none" && task.due_date) {
            return false;
        }
        return true;
    };

    const notify = () => {
        syncFromInputs();
        if (resetButton) {
            resetButton.hidden = !isActive();
        }
        if (typeof onChange === "function") {
            onChange();
        }
    };

    const handleInput = () => notify();
    if (searchInput) {
        searchInput.addEventListener("input", handleInput);
    }
    for (const select of [assigneeSelect, prioritySelect, dueSelect]) {
        if (select) {
            select.addEventListener("change", handleInput);
        }
    }
    if (resetButton) {
        resetButton.addEventListener("click", () => {
            reset();
        });
    }

    const reset = () => {
        if (searchInput) {
            searchInput.value = "";
        }
        if (assigneeSelect) {
            assigneeSelect.value = "";
        }
        if (prioritySelect) {
            prioritySelect.value = "";
        }
        if (dueSelect) {
            dueSelect.value = "";
        }
        notify();
        if (searchInput) {
            searchInput.focus();
        }
    };

    return {
        state,
        isActive,
        matches,
        reset,
        resetButton,
        statusElement,
    };
}
