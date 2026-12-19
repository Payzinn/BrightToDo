import { trapFocusWithin } from "./ui.js";

function normalizeQuery(value) {
    return value.trim().toLocaleLowerCase("ru-RU");
}

export function createBoardFilters({ root, onChange }) {
    const searchInput = root.querySelector("[data-filter-search]");
    const assigneeSelect = root.querySelector("[data-filter-assignee]");
    const prioritySelect = root.querySelector("[data-filter-priority]");
    const dueSelect = root.querySelector("[data-filter-due]");
    const resetButton = root.querySelector("[data-filter-reset]");
    const controls = root.querySelector("[data-filter-controls]");
    const toggleButton = root.querySelector("[data-filters-toggle]");
    const closeButtons = Array.from(root.querySelectorAll("[data-filters-close]"));
    const backdrop = root.parentElement?.querySelector("[data-filters-backdrop]") || null;
    const countBadge = root.querySelector("[data-active-filters-count]");
    const statusElement = root.parentElement?.querySelector("[data-filter-status]") || null;

    const state = {
        search: "",
        assignee: "",
        priority: "",
        due: "",
    };

    let sheetOpen = false;
    const mobileQuery = window.matchMedia("(max-width: 767px)");

    const syncFromInputs = () => {
        state.search = searchInput ? searchInput.value : "";
        state.assignee = assigneeSelect ? assigneeSelect.value : "";
        state.priority = prioritySelect ? prioritySelect.value : "";
        state.due = dueSelect ? dueSelect.value : "";
    };

    const activeCount = () => {
        let count = 0;
        if (normalizeQuery(state.search)) {
            count += 1;
        }
        if (state.assignee) {
            count += 1;
        }
        if (state.priority) {
            count += 1;
        }
        if (state.due) {
            count += 1;
        }
        return count;
    };

    const isActive = () => activeCount() > 0;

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

    const updateIndicators = () => {
        const count = activeCount();
        if (resetButton) {
            resetButton.hidden = count === 0;
        }
        if (countBadge) {
            countBadge.textContent = String(count);
            countBadge.hidden = count === 0;
        }
        if (toggleButton) {
            toggleButton.setAttribute(
                "aria-label",
                count > 0 ? `Фильтры, активно: ${count}` : "Открыть фильтры",
            );
        }
    };

    const notify = () => {
        syncFromInputs();
        updateIndicators();
        if (typeof onChange === "function") {
            onChange();
        }
    };

    const closeSheet = ({ restoreFocus = true } = {}) => {
        if (!sheetOpen) {
            return;
        }
        sheetOpen = false;
        document.body.classList.remove("filters-open");
        if (toggleButton) {
            toggleButton.setAttribute("aria-expanded", "false");
            if (restoreFocus) {
                toggleButton.focus();
            }
        }
    };

    const openSheet = () => {
        if (sheetOpen || !controls || !mobileQuery.matches) {
            return;
        }
        sheetOpen = true;
        document.body.classList.add("filters-open");
        if (toggleButton) {
            toggleButton.setAttribute("aria-expanded", "true");
        }
        const focusTarget =
            controls.querySelector("select") ||
            controls.querySelector("button:not([disabled])") ||
            controls;
        window.requestAnimationFrame(() => {
            if (focusTarget instanceof HTMLElement) {
                focusTarget.focus();
            }
        });
    };

    if (searchInput) {
        searchInput.addEventListener("input", notify);
    }
    for (const select of [assigneeSelect, prioritySelect, dueSelect]) {
        if (select) {
            select.addEventListener("change", notify);
        }
    }
    if (resetButton) {
        resetButton.addEventListener("click", () => {
            reset();
        });
    }
    if (toggleButton) {
        toggleButton.addEventListener("click", () => {
            if (sheetOpen) {
                closeSheet();
            } else {
                openSheet();
            }
        });
    }
    for (const button of closeButtons) {
        button.addEventListener("click", () => closeSheet());
    }
    if (backdrop) {
        backdrop.addEventListener("click", () => closeSheet());
    }
    if (controls) {
        controls.addEventListener("keydown", (event) => {
            if (!sheetOpen) {
                return;
            }
            if (event.key === "Escape") {
                event.preventDefault();
                closeSheet();
                return;
            }
            trapFocusWithin(controls, event);
        });
    }
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && sheetOpen) {
            event.preventDefault();
            closeSheet();
        }
    });
    const handleViewportChange = () => {
        if (!mobileQuery.matches) {
            closeSheet({ restoreFocus: false });
        }
    };
    if (typeof mobileQuery.addEventListener === "function") {
        mobileQuery.addEventListener("change", handleViewportChange);
    } else if (typeof mobileQuery.addListener === "function") {
        mobileQuery.addListener(handleViewportChange);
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
        if (searchInput && !mobileQuery.matches) {
            searchInput.focus();
        }
    };

    updateIndicators();

    return {
        state,
        isActive,
        matches,
        reset,
        resetButton,
        statusElement,
    };
}
