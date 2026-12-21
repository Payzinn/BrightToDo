const DRAG_THRESHOLD = 6;
const AUTO_SCROLL_EDGE = 64;
const INTERACTIVE_SELECTOR =
    "button, a, input, select, textarea, label, summary, [data-no-drag]";

let suppressClickUntil = 0;
const suppressedBoards = new WeakSet();
const suppressedDocuments = new WeakSet();

function installClickSuppressors(boardEl) {
    if (!suppressedBoards.has(boardEl)) {
        suppressedBoards.add(boardEl);
        boardEl.addEventListener(
            "click",
            (event) => {
                if (performance.now() < suppressClickUntil) {
                    event.preventDefault();
                    event.stopPropagation();
                }
            },
            true,
        );
    }
    if (!suppressedDocuments.has(document)) {
        suppressedDocuments.add(document);
        document.addEventListener(
            "click",
            (event) => {
                if (performance.now() < suppressClickUntil) {
                    event.preventDefault();
                    event.stopPropagation();
                }
            },
            true,
        );
    }
}

function suppressClickAfterDrag() {
    suppressClickUntil = performance.now() + 260;
}

function isPointInsideRect(x, y, rect) {
    return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
}

function releaseCapture(element, pointerId) {
    if (!element || pointerId === undefined || pointerId === null) {
        return;
    }
    try {
        if (element.hasPointerCapture && element.hasPointerCapture(pointerId)) {
            element.releasePointerCapture(pointerId);
        }
    } catch {
        // Pointer capture may already be released by the browser.
    }
}

/* ---------- Task drag and drop ---------- */

export function initTaskDragAndDrop({
    boardEl,
    scrollEl,
    getEligibility,
    onBlocked,
    onDrop,
    onCancel,
    onDragEnd,
}) {
    if (!boardEl || !scrollEl) {
        return;
    }
    installClickSuppressors(boardEl);

    let pending = null;
    let active = null;
    let pointerFrame = null;
    let layoutCache = null;

    const removeListeners = () => {
        window.removeEventListener("pointermove", handlePointerMove);
        window.removeEventListener("pointerup", handlePointerUp);
        window.removeEventListener("pointercancel", handlePointerCancel);
        window.removeEventListener("keydown", handleKeyDown, true);
        window.removeEventListener("blur", handleBlur);
        window.removeEventListener("resize", invalidateLayout);
    };

    const invalidateLayout = () => {
        if (layoutCache) {
            layoutCache.valid = false;
        }
    };

    const handleScrollInvalidation = () => {
        invalidateLayout();
    };

    const bindLayoutInvalidation = () => {
        scrollEl.addEventListener("scroll", handleScrollInvalidation, { passive: true });
        window.addEventListener("scroll", handleScrollInvalidation, { passive: true });
    };

    const unbindLayoutInvalidation = () => {
        scrollEl.removeEventListener("scroll", handleScrollInvalidation);
        window.removeEventListener("scroll", handleScrollInvalidation);
    };

    const buildLayoutCache = () => {
        const columns = [];
        for (const column of boardEl.querySelectorAll(".board-column")) {
            if (column.classList.contains("is-column-dragging")) {
                continue;
            }
            const tasksContainer = column.querySelector("[data-column-tasks]");
            const cards = tasksContainer
                ? Array.from(tasksContainer.querySelectorAll(".task-card"))
                      .filter(
                          (card) =>
                              !card.classList.contains("is-drag-source") &&
                              !card.classList.contains("is-filtered") &&
                              !card.hidden,
                      )
                      .map((card) => ({ element: card, rect: card.getBoundingClientRect() }))
                : [];
            columns.push({
                element: column,
                rect: column.getBoundingClientRect(),
                tasksContainer,
                emptyState: tasksContainer
                    ? tasksContainer.querySelector("[data-column-empty]")
                    : null,
                cards,
            });
        }
        return { columns, valid: true };
    };

    const getLayoutCache = () => {
        if (!layoutCache || !layoutCache.valid) {
            layoutCache = buildLayoutCache();
        }
        return layoutCache;
    };

    const cleanupPending = () => {
        pending = null;
        removeListeners();
    };

    const clearColumnHighlights = () => {
        for (const column of boardEl.querySelectorAll(".board-column.is-drop-target")) {
            column.classList.remove("is-drop-target");
        }
    };

    const markInvalidDrop = () => {
        if (!active) {
            return;
        }
        active.valid = false;
        active.targetColumnEl = null;
        active.targetColumnId = null;
        active.targetIndex = null;
        clearColumnHighlights();
        if (active.placeholder.isConnected) {
            active.placeholder.remove();
        }
        active.ghost.classList.add("is-outside");
    };

    const findColumnForPoint = (x, y, layout) => {
        let direct = null;
        for (const entry of layout.columns) {
            if (
                x >= entry.rect.left &&
                x <= entry.rect.right &&
                y >= entry.rect.top &&
                y <= entry.rect.bottom
            ) {
                direct = entry;
                break;
            }
        }
        if (direct) {
            return direct;
        }
        let best = null;
        let bestDistance = Infinity;
        for (const entry of layout.columns) {
            const rect = entry.rect;
            const distance = x < rect.left ? rect.left - x : x > rect.right ? x - rect.right : 0;
            if (distance < bestDistance) {
                bestDistance = distance;
                best = entry;
            }
        }
        if (best && bestDistance <= 48) {
            return best;
        }
        return null;
    };

    const updateDropTarget = (x, y) => {
        if (!active) {
            return;
        }
        const scrollRect = scrollEl.getBoundingClientRect();
        if (!isPointInsideRect(x, y, scrollRect)) {
            markInvalidDrop();
            return;
        }
        const layout = getLayoutCache();
        const targetEntry = findColumnForPoint(x, y, layout);
        if (!targetEntry || !targetEntry.tasksContainer) {
            markInvalidDrop();
            return;
        }
        const targetColumnEl = targetEntry.element;
        const tasksContainer = targetEntry.tasksContainer;
        let targetIndex = targetEntry.cards.length;
        for (let index = 0; index < targetEntry.cards.length; index += 1) {
            const rect = targetEntry.cards[index].rect;
            if (y < rect.top + rect.height / 2) {
                targetIndex = index;
                break;
            }
        }
        const targetColumnId = targetColumnEl.dataset.columnId || "";
        const sameSlot =
            active.placeholder.isConnected &&
            active.targetColumnId === targetColumnId &&
            active.targetIndex === targetIndex;
        if (sameSlot) {
            return;
        }
        if (active.placeholder.isConnected) {
            active.placeholder.remove();
        }
        const isOrigin =
            targetColumnId === active.sourceColumnId && targetIndex === active.sourceIndex;
        active.placeholder.classList.toggle("is-origin", isOrigin);

        const referenceCard = targetEntry.cards[targetIndex]?.element || null;
        const emptyState = targetEntry.emptyState;
        if (referenceCard) {
            tasksContainer.insertBefore(active.placeholder, referenceCard);
        } else if (emptyState) {
            tasksContainer.insertBefore(active.placeholder, emptyState);
        } else {
            tasksContainer.append(active.placeholder);
        }

        clearColumnHighlights();
        targetColumnEl.classList.add("is-drop-target");
        active.ghost.classList.remove("is-outside");
        active.valid = true;
        active.targetColumnEl = targetColumnEl;
        active.targetColumnId = targetColumnId;
        active.targetIndex = targetIndex;
        layoutCache.valid = false;
    };

    const updateGhost = (x, y) => {
        if (!active) {
            return;
        }
        active.lastX = x;
        active.lastY = y;
        const left = x - active.offsetX;
        const top = y - active.offsetY;
        active.ghost.style.transform = `translate3d(${left}px, ${top}px, 0) rotate(1.5deg)`;
    };

    const startAutoScroll = () => {
        const tick = () => {
            if (!active) {
                return;
            }
            const { lastX, lastY } = active;
            const scrollRect = scrollEl.getBoundingClientRect();
            let scrolled = false;
            let dx = 0;
            if (lastX < scrollRect.left + AUTO_SCROLL_EDGE) {
                dx = -Math.ceil(((scrollRect.left + AUTO_SCROLL_EDGE - lastX) / AUTO_SCROLL_EDGE) * 18);
            } else if (lastX > scrollRect.right - AUTO_SCROLL_EDGE) {
                dx = Math.ceil(((lastX - (scrollRect.right - AUTO_SCROLL_EDGE)) / AUTO_SCROLL_EDGE) * 18);
            }
            if (dx !== 0) {
                const before = scrollEl.scrollLeft;
                scrollEl.scrollLeft += dx;
                if (scrollEl.scrollLeft !== before) {
                    scrolled = true;
                }
            }
            let dy = 0;
            if (lastY < 56) {
                dy = -12;
            } else if (lastY > window.innerHeight - 56) {
                dy = 12;
            }
            if (dy !== 0) {
                const beforeY = window.scrollY;
                window.scrollBy(0, dy);
                if (window.scrollY !== beforeY) {
                    scrolled = true;
                }
            }
            const element = document.elementFromPoint(lastX, lastY);
            const column = element ? element.closest(".board-column") : null;
            if (column && boardEl.contains(column)) {
                const tasksContainer = column.querySelector("[data-column-tasks]");
                if (tasksContainer) {
                    const rect = tasksContainer.getBoundingClientRect();
                    const edge = 44;
                    if (lastY < rect.top + edge && tasksContainer.scrollTop > 0) {
                        tasksContainer.scrollTop -= 10;
                        scrolled = true;
                    } else if (
                        lastY > rect.bottom - edge &&
                        tasksContainer.scrollTop + tasksContainer.clientHeight <
                            tasksContainer.scrollHeight
                    ) {
                        tasksContainer.scrollTop += 10;
                        scrolled = true;
                    }
                }
            }
            if (scrolled) {
                invalidateLayout();
                updateDropTarget(lastX, lastY);
            }
            if (active) {
                active.rafId = window.requestAnimationFrame(tick);
            }
        };
        active.rafId = window.requestAnimationFrame(tick);
    };

    const startDrag = (event) => {
        if (!pending) {
            return false;
        }
        const { card, taskId, pointerId, startX, startY } = pending;
        const sourceColumnEl = card.closest(".board-column");
        const tasksContainer = sourceColumnEl?.querySelector("[data-column-tasks]");
        if (!sourceColumnEl || !tasksContainer) {
            cleanupPending();
            return false;
        }
        const visibleCards = Array.from(tasksContainer.querySelectorAll(".task-card")).filter(
            (item) => !item.classList.contains("is-filtered") && !item.hidden,
        );
        const sourceIndex = Math.max(0, visibleCards.indexOf(card));
        const rect = card.getBoundingClientRect();
        const scrollRect = scrollEl.getBoundingClientRect();
        const offsetX = Math.min(Math.max(startX - rect.left, 0), rect.width);
        const offsetY = Math.min(Math.max(startY - rect.top, 0), rect.height);

        const ghost = card.cloneNode(true);
        ghost.classList.add("drag-ghost");
        ghost.classList.remove("is-drag-source", "is-filtered", "is-pending");
        ghost.removeAttribute("data-task-id");
        ghost.removeAttribute("data-column-id");
        ghost.setAttribute("aria-hidden", "true");
        ghost.style.width = `${rect.width}px`;
        ghost.style.height = `${rect.height}px`;
        ghost.style.transform = `translate3d(${startX - offsetX}px, ${startY - offsetY}px, 0) rotate(1.5deg)`;
        ghost.querySelectorAll("[id]").forEach((node) => node.removeAttribute("id"));
        ghost.querySelectorAll("a, button").forEach((node) => node.setAttribute("tabindex", "-1"));
        document.body.append(ghost);

        const placeholder = document.createElement("div");
        placeholder.className = "task-drop-placeholder";
        placeholder.setAttribute("aria-hidden", "true");
        placeholder.style.height = `${Math.max(rect.height, 64)}px`;

        active = {
            pointerId,
            taskId,
            card,
            ghost,
            placeholder,
            offsetX,
            offsetY,
            sourceColumnEl,
            sourceColumnId: sourceColumnEl.dataset.columnId || "",
            sourceIndex,
            lastX: event.clientX,
            lastY: event.clientY,
            targetColumnEl: null,
            targetColumnId: null,
            targetIndex: null,
            valid: false,
            rafId: null,
            sourceScrollLeft: scrollEl.scrollLeft,
            sourceScrollTop: tasksContainer.scrollTop,
        };
        pending = null;
        for (const details of boardEl.querySelectorAll(".menu[open]")) {
            details.removeAttribute("open");
        }
        card.classList.add("is-drag-source");
        sourceColumnEl.classList.add("is-drag-origin-column");
        document.body.classList.add("is-dragging-active");
        layoutCache = null;
        bindLayoutInvalidation();
        window.addEventListener("resize", invalidateLayout);
        try {
            scrollEl.setPointerCapture(event.pointerId);
        } catch {
            // Pointer capture is optional; window listeners still receive events.
        }
        void scrollRect;
        updateGhost(event.clientX, event.clientY);
        updateDropTarget(event.clientX, event.clientY);
        startAutoScroll();
        return true;
    };

    const cleanupActive = () => {
        if (pointerFrame !== null) {
            window.cancelAnimationFrame(pointerFrame);
            pointerFrame = null;
        }
        unbindLayoutInvalidation();
        window.removeEventListener("resize", invalidateLayout);
        layoutCache = null;
        if (!active) {
            return null;
        }
        const finished = active;
        active = null;
        if (finished.rafId !== null) {
            window.cancelAnimationFrame(finished.rafId);
        }
        releaseCapture(scrollEl, finished.pointerId);
        finished.ghost.remove();
        if (finished.placeholder.isConnected) {
            finished.placeholder.remove();
        }
        finished.card.classList.remove("is-drag-source");
        finished.sourceColumnEl.classList.remove("is-drag-origin-column");
        clearColumnHighlights();
        document.body.classList.remove("is-dragging-active");
        return finished;
    };

    const finish = ({ cancelled }) => {
        removeListeners();
        const finished = cleanupActive();
        pending = null;
        if (typeof onDragEnd === "function") {
            onDragEnd({ cancelled });
        }
        if (!finished) {
            return;
        }
        suppressClickAfterDrag();
        if (cancelled) {
            if (typeof onCancel === "function") {
                onCancel();
            }
            return;
        }
        if (!finished.valid || !finished.targetColumnId || finished.targetIndex === null) {
            return;
        }
        if (
            finished.targetColumnId === finished.sourceColumnId &&
            finished.targetIndex === finished.sourceIndex
        ) {
            return;
        }
        if (typeof onDrop === "function") {
            onDrop({
                taskId: finished.taskId,
                targetColumnId: finished.targetColumnId,
                targetIndex: finished.targetIndex,
            });
        }
    };

    function handlePointerMove(event) {
        if (pending && event.pointerId === pending.pointerId) {
            if (!active) {
                const dx = event.clientX - pending.startX;
                const dy = event.clientY - pending.startY;
                if (Math.hypot(dx, dy) < DRAG_THRESHOLD) {
                    return;
                }
                const pendingId = pending.taskId || pending.columnId;
                const eligibility = getEligibility ? getEligibility(pendingId) : { allowed: true };
                if (!eligibility || !eligibility.allowed) {
                    cleanupPending();
                    suppressClickAfterDrag();
                    if (eligibility && eligibility.message && typeof onBlocked === "function") {
                        onBlocked(eligibility.message);
                    }
                    return;
                }
                if (!startDrag(event)) {
                    return;
                }
            }
        }
        if (!active || event.pointerId !== active.pointerId) {
            return;
        }
        event.preventDefault();
        active.lastX = event.clientX;
        active.lastY = event.clientY;
        if (pointerFrame === null) {
            pointerFrame = window.requestAnimationFrame(() => {
                pointerFrame = null;
                if (!active) {
                    return;
                }
                updateGhost(active.lastX, active.lastY);
                updateDropTarget(active.lastX, active.lastY);
            });
        }
    }

    function handlePointerUp(event) {
        if (pending && event.pointerId === pending.pointerId && !active) {
            cleanupPending();
            return;
        }
        if (!active || event.pointerId !== active.pointerId) {
            return;
        }
        if (pointerFrame !== null) {
            window.cancelAnimationFrame(pointerFrame);
            pointerFrame = null;
        }
        active.lastX = event.clientX;
        active.lastY = event.clientY;
        updateGhost(event.clientX, event.clientY);
        updateDropTarget(event.clientX, event.clientY);
        finish({ cancelled: false });
    }

    function handlePointerCancel(event) {
        if (pending && event.pointerId === pending.pointerId && !active) {
            cleanupPending();
            return;
        }
        if (!active || event.pointerId !== active.pointerId) {
            return;
        }
        finish({ cancelled: true });
    }

    function handleKeyDown(event) {
        if (event.key !== "Escape") {
            return;
        }
        if (active) {
            event.preventDefault();
            event.stopPropagation();
            finish({ cancelled: true });
        } else if (pending) {
            cleanupPending();
        }
    }

    function handleBlur() {
        if (active) {
            finish({ cancelled: true });
        } else if (pending) {
            cleanupPending();
        }
    }

    const handlePointerDown = (event) => {
        if (event.pointerType === "mouse" && event.button !== 0) {
            return;
        }
        if (pending || active) {
            return;
        }
        const target = event.target instanceof Element ? event.target : null;
        if (!target) {
            return;
        }
        const card = target.closest(".task-card");
        if (!card || !boardEl.contains(card)) {
            return;
        }
        if (card.dataset.canDrag !== "true") {
            return;
        }
        const interactive = target.closest(INTERACTIVE_SELECTOR);
        if (interactive) {
            const isTaskTitleLink =
                interactive.matches("[data-task-open-link]") && card.contains(interactive);
            if (!isTaskTitleLink) {
                return;
            }
        }
        if (event.pointerType !== "mouse" && !target.closest("[data-drag-handle]")) {
            return;
        }
        const taskId = card.dataset.taskId;
        if (!taskId) {
            return;
        }
        pending = {
            pointerId: event.pointerId,
            startX: event.clientX,
            startY: event.clientY,
            card,
            taskId,
        };
        window.addEventListener("pointermove", handlePointerMove, { passive: false });
        window.addEventListener("pointerup", handlePointerUp);
        window.addEventListener("pointercancel", handlePointerCancel);
        window.addEventListener("keydown", handleKeyDown, true);
        window.addEventListener("blur", handleBlur);
    };

    boardEl.addEventListener("pointerdown", handlePointerDown);
}

/* ---------- Column drag and drop ---------- */

export function initColumnDragAndDrop({
    boardEl,
    scrollEl,
    getEligibility,
    onBlocked,
    onDrop,
    onCancel,
    onDragEnd,
}) {
    if (!boardEl || !scrollEl) {
        return;
    }
    installClickSuppressors(boardEl);

    let pending = null;
    let active = null;

    const removeListeners = () => {
        window.removeEventListener("pointermove", handlePointerMove);
        window.removeEventListener("pointerup", handlePointerUp);
        window.removeEventListener("pointercancel", handlePointerCancel);
        window.removeEventListener("keydown", handleKeyDown, true);
        window.removeEventListener("blur", handleBlur);
    };

    const cleanupPending = () => {
        pending = null;
        removeListeners();
    };

    const markInvalidDrop = () => {
        if (!active) {
            return;
        }
        active.valid = false;
        active.targetIndex = null;
        if (active.placeholder.isConnected) {
            active.placeholder.remove();
        }
        active.ghost.classList.add("is-outside");
    };

    const updateDropTarget = (x, y) => {
        if (!active) {
            return;
        }
        const scrollRect = scrollEl.getBoundingClientRect();
        if (!isPointInsideRect(x, y, scrollRect)) {
            markInvalidDrop();
            return;
        }
        if (active.placeholder.isConnected) {
            active.placeholder.remove();
        }
        const columns = Array.from(boardEl.querySelectorAll(".board-column")).filter(
            (column) => !column.classList.contains("is-column-dragging"),
        );
        let targetIndex = columns.length;
        for (let index = 0; index < columns.length; index += 1) {
            const rect = columns[index].getBoundingClientRect();
            if (x < rect.left + rect.width / 2) {
                targetIndex = index;
                break;
            }
        }
        const referenceColumn = columns[targetIndex] || null;
        if (referenceColumn) {
            boardEl.insertBefore(active.placeholder, referenceColumn);
        } else {
            boardEl.append(active.placeholder);
        }
        active.ghost.classList.remove("is-outside");
        active.valid = true;
        active.targetIndex = targetIndex;
    };

    const updateGhost = (x, y) => {
        if (!active) {
            return;
        }
        active.lastX = x;
        active.lastY = y;
        const left = x - active.offsetX;
        const top = y - active.offsetY;
        active.ghost.style.transform = `translate3d(${left}px, ${top}px, 0)`;
    };

    const startAutoScroll = () => {
        const tick = () => {
            if (!active) {
                return;
            }
            const { lastX, lastY } = active;
            const scrollRect = scrollEl.getBoundingClientRect();
            let dx = 0;
            if (lastX < scrollRect.left + AUTO_SCROLL_EDGE) {
                dx = -Math.ceil(((scrollRect.left + AUTO_SCROLL_EDGE - lastX) / AUTO_SCROLL_EDGE) * 18);
            } else if (lastX > scrollRect.right - AUTO_SCROLL_EDGE) {
                dx = Math.ceil(((lastX - (scrollRect.right - AUTO_SCROLL_EDGE)) / AUTO_SCROLL_EDGE) * 18);
            }
            if (dx !== 0) {
                const before = scrollEl.scrollLeft;
                scrollEl.scrollLeft += dx;
                if (scrollEl.scrollLeft !== before) {
                    updateDropTarget(lastX, lastY);
                }
            }
            if (active) {
                active.rafId = window.requestAnimationFrame(tick);
            }
        };
        active.rafId = window.requestAnimationFrame(tick);
    };

    const startDrag = (event) => {
        if (!pending) {
            return false;
        }
        const { columnEl, columnId, pointerId, startX, startY } = pending;
        const allColumns = Array.from(boardEl.querySelectorAll(".board-column"));
        const sourceIndex = Math.max(0, allColumns.indexOf(columnEl));
        const rect = columnEl.getBoundingClientRect();
        const offsetX = Math.min(Math.max(startX - rect.left, 0), rect.width);
        const offsetY = Math.min(Math.max(startY - rect.top, 0), rect.height);

        const ghost = columnEl.cloneNode(true);
        ghost.classList.add("column-drag-ghost");
        ghost.classList.remove("is-column-dragging");
        ghost.removeAttribute("data-column-id");
        ghost.setAttribute("aria-hidden", "true");
        ghost.style.width = `${rect.width}px`;
        ghost.style.transform = `translate3d(${startX - offsetX}px, ${startY - offsetY}px, 0)`;
        ghost.querySelectorAll("[id]").forEach((node) => node.removeAttribute("id"));
        ghost.querySelectorAll("a, button, summary, input, select, textarea").forEach((node) => {
            node.setAttribute("tabindex", "-1");
        });
        document.body.append(ghost);

        const placeholder = document.createElement("div");
        placeholder.className = "column-drop-placeholder";
        placeholder.setAttribute("aria-hidden", "true");
        placeholder.style.width = `${rect.width}px`;
        placeholder.style.height = `${Math.min(rect.height, 420)}px`;

        active = {
            pointerId,
            columnId,
            columnEl,
            ghost,
            placeholder,
            offsetX,
            offsetY,
            sourceIndex,
            lastX: event.clientX,
            lastY: event.clientY,
            targetIndex: null,
            valid: false,
            rafId: null,
        };
        pending = null;
        for (const details of boardEl.querySelectorAll(".menu[open]")) {
            details.removeAttribute("open");
        }
        columnEl.classList.add("is-column-dragging");
        document.body.classList.add("is-dragging-active");
        try {
            scrollEl.setPointerCapture(event.pointerId);
        } catch {
            // Pointer capture is optional.
        }
        updateGhost(event.clientX, event.clientY);
        updateDropTarget(event.clientX, event.clientY);
        startAutoScroll();
        return true;
    };

    const cleanupActive = () => {
        if (!active) {
            return null;
        }
        const finished = active;
        active = null;
        if (finished.rafId !== null) {
            window.cancelAnimationFrame(finished.rafId);
        }
        releaseCapture(scrollEl, finished.pointerId);
        finished.ghost.remove();
        if (finished.placeholder.isConnected) {
            finished.placeholder.remove();
        }
        finished.columnEl.classList.remove("is-column-dragging");
        document.body.classList.remove("is-dragging-active");
        return finished;
    };

    const finish = ({ cancelled }) => {
        removeListeners();
        const finished = cleanupActive();
        pending = null;
        if (typeof onDragEnd === "function") {
            onDragEnd({ cancelled });
        }
        if (!finished) {
            return;
        }
        suppressClickAfterDrag();
        if (cancelled) {
            if (typeof onCancel === "function") {
                onCancel();
            }
            return;
        }
        if (!finished.valid || finished.targetIndex === null) {
            return;
        }
        if (finished.targetIndex === finished.sourceIndex) {
            return;
        }
        if (typeof onDrop === "function") {
            onDrop({ columnId: finished.columnId, targetIndex: finished.targetIndex });
        }
    };

    function handlePointerMove(event) {
        if (pending && event.pointerId === pending.pointerId) {
            if (!active) {
                const dx = event.clientX - pending.startX;
                const dy = event.clientY - pending.startY;
                if (Math.hypot(dx, dy) < DRAG_THRESHOLD) {
                    return;
                }
                const pendingId = pending.taskId || pending.columnId;
                const eligibility = getEligibility ? getEligibility(pendingId) : { allowed: true };
                if (!eligibility || !eligibility.allowed) {
                    cleanupPending();
                    suppressClickAfterDrag();
                    if (eligibility && eligibility.message && typeof onBlocked === "function") {
                        onBlocked(eligibility.message);
                    }
                    return;
                }
                if (!startDrag(event)) {
                    return;
                }
            }
        }
        if (!active || event.pointerId !== active.pointerId) {
            return;
        }
        event.preventDefault();
        updateGhost(event.clientX, event.clientY);
        updateDropTarget(event.clientX, event.clientY);
    }

    function handlePointerUp(event) {
        if (pending && event.pointerId === pending.pointerId && !active) {
            cleanupPending();
            return;
        }
        if (!active || event.pointerId !== active.pointerId) {
            return;
        }
        updateGhost(event.clientX, event.clientY);
        updateDropTarget(event.clientX, event.clientY);
        finish({ cancelled: false });
    }

    function handlePointerCancel(event) {
        if (pending && event.pointerId === pending.pointerId && !active) {
            cleanupPending();
            return;
        }
        if (!active || event.pointerId !== active.pointerId) {
            return;
        }
        finish({ cancelled: true });
    }

    function handleKeyDown(event) {
        if (event.key !== "Escape") {
            return;
        }
        if (active) {
            event.preventDefault();
            event.stopPropagation();
            finish({ cancelled: true });
        } else if (pending) {
            cleanupPending();
        }
    }

    function handleBlur() {
        if (active) {
            finish({ cancelled: true });
        } else if (pending) {
            cleanupPending();
        }
    }

    const handlePointerDown = (event) => {
        if (event.pointerType === "mouse" && event.button !== 0) {
            return;
        }
        if (pending || active) {
            return;
        }
        const target = event.target instanceof Element ? event.target : null;
        if (!target) {
            return;
        }
        const handle = target.closest("[data-column-drag-handle]");
        if (!handle || !boardEl.contains(handle)) {
            return;
        }
        if (
            handle.hidden ||
            handle.disabled ||
            handle.dataset.canDrag !== "true"
        ) {
            return;
        }
        const columnEl = handle.closest(".board-column");
        if (!columnEl) {
            return;
        }
        const columnId = columnEl.dataset.columnId;
        if (!columnId) {
            return;
        }
        event.preventDefault();
        pending = {
            pointerId: event.pointerId,
            startX: event.clientX,
            startY: event.clientY,
            columnEl,
            columnId,
        };
        window.addEventListener("pointermove", handlePointerMove, { passive: false });
        window.addEventListener("pointerup", handlePointerUp);
        window.addEventListener("pointercancel", handlePointerCancel);
        window.addEventListener("keydown", handleKeyDown, true);
        window.addEventListener("blur", handleBlur);
    };

    boardEl.addEventListener("pointerdown", handlePointerDown);
}
