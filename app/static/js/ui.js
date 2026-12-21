import { apiRequest } from "./api.js";

const FOCUSABLE_SELECTOR = [
    "a[href]",
    "button:not([disabled])",
    "input:not([disabled]):not([type='hidden'])",
    "select:not([disabled])",
    "textarea:not([disabled])",
    "[tabindex]:not([tabindex='-1'])",
].join(",");

const COLLAPSE_STORAGE_KEY = "brighttodo.sidebarCollapsed";

export function showToast(message, options = {}) {
    const { type = "info", duration = 5000 } = options;
    const region = document.getElementById("toast-region");
    if (!region) {
        return;
    }
    while (region.children.length >= 4) {
        region.firstElementChild.remove();
    }
    const toast = document.createElement("div");
    toast.className = `toast toast-${type}`;
    toast.setAttribute("role", type === "error" ? "alert" : "status");

    const text = document.createElement("span");
    text.className = "toast-message";
    text.textContent = message;

    const closeButton = document.createElement("button");
    closeButton.type = "button";
    closeButton.className = "toast-close";
    closeButton.setAttribute("aria-label", "Закрыть уведомление");
    closeButton.textContent = "×";

    let timer = null;
    const remove = () => {
        if (timer) {
            window.clearTimeout(timer);
        }
        if (!toast.isConnected) {
            return;
        }
        toast.classList.add("is-leaving");
        window.setTimeout(() => toast.remove(), 180);
    };
    closeButton.addEventListener("click", remove);
    toast.addEventListener("mouseenter", () => {
        if (timer) {
            window.clearTimeout(timer);
            timer = null;
        }
    });
    toast.addEventListener("mouseleave", () => {
        if (!timer && duration > 0) {
            timer = window.setTimeout(remove, 1800);
        }
    });

    toast.append(text, closeButton);
    region.append(toast);
    if (duration > 0) {
        timer = window.setTimeout(remove, duration);
    }
    return toast;
}

function readCollapsedPreference() {
    try {
        return window.localStorage.getItem(COLLAPSE_STORAGE_KEY) === "1";
    } catch {
        return false;
    }
}

function storeCollapsedPreference(collapsed) {
    try {
        window.localStorage.setItem(COLLAPSE_STORAGE_KEY, collapsed ? "1" : "0");
    } catch {
        // localStorage may be unavailable; collapse still works for the session.
    }
}

function getFocusable(dialog) {
    return Array.from(dialog.querySelectorAll(FOCUSABLE_SELECTOR)).filter((element) => {
        if (element.hasAttribute("hidden") || element.closest("[hidden]")) {
            return false;
        }
        if (element.getClientRects().length === 0) {
            return false;
        }
        return true;
    });
}

export function trapFocusWithin(container, event) {
    if (event.key !== "Tab") {
        return;
    }
    const focusable = getFocusable(container);
    if (focusable.length === 0) {
        event.preventDefault();
        return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const active = document.activeElement;
    if (event.shiftKey) {
        if (active === first || !container.contains(active)) {
            event.preventDefault();
            last.focus();
        }
    } else if (active === last || !container.contains(active)) {
        event.preventDefault();
        first.focus();
    }
}

export function syncBodyScrollLock() {
    const hasOpenDialog = Boolean(document.querySelector("dialog[open]"));
    document.body.classList.toggle("modal-open", hasOpenDialog);
}

const dialogCloseBound = new WeakSet();

export function openDialog(dialog, { focus = null } = {}) {
    if (!dialog || dialog.open) {
        return;
    }
    dialog._previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!dialogCloseBound.has(dialog)) {
        dialogCloseBound.add(dialog);
        dialog.addEventListener("close", syncBodyScrollLock);
    }
    if (typeof dialog.showModal === "function") {
        dialog.showModal();
    } else {
        dialog.setAttribute("open", "");
    }
    syncBodyScrollLock();
    const target =
        focus ||
        dialog.querySelector("[autofocus]") ||
        getFocusable(dialog).find((element) => !element.classList.contains("modal-close")) ||
        getFocusable(dialog)[0];
    if (target instanceof HTMLElement) {
        window.requestAnimationFrame(() => {
            if (dialog.open && document.contains(target)) {
                target.focus();
            }
        });
    }
}

export function closeDialog(dialog) {
    if (!dialog || !dialog.open) {
        return;
    }
    const previous = dialog._previousFocus;
    if (typeof dialog.close === "function") {
        dialog.close();
    } else {
        dialog.removeAttribute("open");
    }
    dialog._previousFocus = null;
    syncBodyScrollLock();
    if (previous instanceof HTMLElement && previous.isConnected) {
        window.requestAnimationFrame(() => previous.focus());
    }
}

export function bindModal(dialog, { onRequestClose } = {}) {
    if (!dialog) {
        return;
    }
    const requestClose = () => {
        if (typeof onRequestClose === "function") {
            onRequestClose();
        } else {
            closeDialog(dialog);
        }
    };
    dialog.addEventListener("cancel", (event) => {
        event.preventDefault();
        requestClose();
    });
    dialog.addEventListener("click", (event) => {
        if (event.target === dialog) {
            requestClose();
        }
    });
    dialog.addEventListener("keydown", (event) => trapFocusWithin(dialog, event));
}

export function confirmDialog({
    title = "Подтвердите действие",
    message = "",
    confirmLabel = "Подтвердить",
    cancelLabel = "Отмена",
    danger = false,
} = {}) {
    return new Promise((resolve) => {
        const dialog = document.createElement("dialog");
        dialog.className = "modal confirm-modal";
        dialog.setAttribute("aria-labelledby", "confirm-dialog-title");

        const card = document.createElement("div");
        card.className = "modal-card";

        const header = document.createElement("header");
        header.className = "modal-header";
        const heading = document.createElement("h2");
        heading.id = "confirm-dialog-title";
        heading.textContent = title;
        header.append(heading);

        const body = document.createElement("div");
        body.className = "modal-body";
        const text = document.createElement("p");
        text.className = "confirm-message";
        text.textContent = message;
        body.append(text);

        const footer = document.createElement("footer");
        footer.className = "modal-footer";
        const cancelButton = document.createElement("button");
        cancelButton.type = "button";
        cancelButton.className = "button button-secondary";
        cancelButton.textContent = cancelLabel;
        const confirmButton = document.createElement("button");
        confirmButton.type = "button";
        confirmButton.className = danger ? "button button-danger" : "button";
        confirmButton.textContent = confirmLabel;
        footer.append(cancelButton, confirmButton);

        card.append(header, body, footer);
        dialog.append(card);
        document.body.append(dialog);

        let settled = false;
        const finish = (result) => {
            if (settled) {
                return;
            }
            settled = true;
            const previous = dialog._previousFocus;
            if (dialog.open) {
                dialog.close();
            }
            dialog.remove();
            syncBodyScrollLock();
            if (previous instanceof HTMLElement && previous.isConnected) {
                window.requestAnimationFrame(() => previous.focus());
            }
            resolve(result);
        };
        cancelButton.addEventListener("click", () => finish(false));
        confirmButton.addEventListener("click", () => finish(true));
        dialog.addEventListener("cancel", (event) => {
            event.preventDefault();
            finish(false);
        });
        dialog.addEventListener("click", (event) => {
            if (event.target === dialog) {
                finish(false);
            }
        });
        dialog.addEventListener("keydown", (event) => trapFocusWithin(dialog, event));

        openDialog(dialog, { focus: cancelButton });
    });
}

function createSvgIcon(width = 18, height = 18, path = "") {
    const namespace = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(namespace, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const pathElement = document.createElementNS(namespace, "path");
    pathElement.setAttribute("d", path);
    pathElement.setAttribute("fill", "none");
    pathElement.setAttribute("stroke", "currentColor");
    pathElement.setAttribute("stroke-width", "2");
    pathElement.setAttribute("stroke-linecap", "round");
    pathElement.setAttribute("stroke-linejoin", "round");
    svg.append(pathElement);
    return svg;
}

function renderLazyCompanySwitcher(container, companies) {
    container.replaceChildren();

    const createAvatar = (label) => {
        const avatar = document.createElement("span");
        avatar.className = "company-avatar";
        avatar.setAttribute("aria-hidden", "true");
        if (label) {
            avatar.textContent = label;
        } else {
            avatar.append(createSvgIcon(18, 18, "M4 21V8l8-5 8 5v13M9 21v-6h6v6"));
        }
        return avatar;
    };

    const createTextWrap = (captionText, nameText) => {
        const textWrap = document.createElement("span");
        textWrap.className = "company-switch-text";
        const caption = document.createElement("span");
        caption.className = "company-switch-caption";
        caption.textContent = captionText;
        const name = document.createElement("span");
        name.className = "company-switch-name";
        name.textContent = nameText;
        textWrap.append(caption, name);
        return textWrap;
    };

    if (companies.length === 0) {
        const link = document.createElement("a");
        link.className = "company-switch-trigger";
        link.href = "/companies/new";
        link.title = "Создать компанию";
        const plus = createSvgIcon(16, 16, "M12 5v14M5 12h14");
        plus.classList.add("company-switch-chevron");
        link.append(
            createAvatar(""),
            createTextWrap("Компания", "Создать компанию"),
            plus,
        );
        container.append(link);
        return;
    }

    const details = document.createElement("details");
    details.className = "company-switch";
    details.dataset.companyMenu = "";

    const summary = document.createElement("summary");
    summary.className = "company-switch-trigger";
    summary.setAttribute("aria-label", "Переключить компанию");
    summary.title = "Выбрать компанию";
    const chevron = createSvgIcon(16, 16, "M7 10l5 5 5-5");
    chevron.classList.add("company-switch-chevron");
    summary.append(createAvatar("К"), createTextWrap("Компания", "Выбрать компанию"), chevron);

    const menu = document.createElement("div");
    menu.className = "company-switch-menu sidebar-popover";
    const title = document.createElement("p");
    title.className = "company-switch-menu-title";
    title.textContent = "Мои компании";
    const list = document.createElement("ul");
    list.className = "company-switch-list";
    for (const company of companies) {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.className = "company-option";
        link.href = `/companies/${encodeURIComponent(company.id)}`;
        link.title = company.name;
        const optionName = document.createElement("span");
        optionName.className = "company-option-name";
        optionName.textContent = company.name;
        const meta = document.createElement("span");
        meta.className = "company-option-meta";
        meta.textContent = company.role_name;
        link.append(optionName, meta);
        item.append(link);
        list.append(item);
    }
    menu.append(title, list);

    const allLink = document.createElement("a");
    allLink.className = "company-switch-all";
    allLink.href = "/dashboard";
    allLink.textContent = "Все компании";
    menu.append(allLink);

    details.append(summary, menu);
    container.append(details);
}

export function initSidebar() {
    const shell = document.querySelector("[data-app-shell]");
    if (!shell) {
        return;
    }
    const sidebar = shell.querySelector("[data-sidebar]");
    const toggle = shell.querySelector("[data-sidebar-toggle]");
    const backdrop = shell.querySelector("[data-sidebar-backdrop]");
    const collapseButton = shell.querySelector("[data-sidebar-collapse]");
    const closeButton = shell.querySelector("[data-sidebar-close]");
    const mediaQuery = window.matchMedia("(min-width: 1024px)");

    let drawerOpen = false;
    const isDesktop = () => mediaQuery.matches;

    const closeDrawer = ({ restoreFocus = true } = {}) => {
        if (!drawerOpen) {
            return;
        }
        drawerOpen = false;
        shell.classList.remove("sidebar-open");
        document.body.classList.remove("drawer-open");
        if (toggle) {
            toggle.setAttribute("aria-expanded", "false");
            toggle.setAttribute("aria-label", "Открыть меню");
            if (restoreFocus) {
                toggle.focus();
            }
        }
    };

    const openDrawer = () => {
        if (drawerOpen || isDesktop()) {
            return;
        }
        drawerOpen = true;
        shell.classList.add("sidebar-open");
        document.body.classList.add("drawer-open");
        if (toggle) {
            toggle.setAttribute("aria-expanded", "true");
            toggle.setAttribute("aria-label", "Закрыть меню");
        }
        const firstFocus =
            closeButton ||
            (sidebar ? sidebar.querySelector("a[href], button:not([disabled])") : null);
        if (firstFocus instanceof HTMLElement) {
            window.requestAnimationFrame(() => firstFocus.focus());
        }
    };

    if (toggle) {
        toggle.addEventListener("click", () => {
            if (drawerOpen) {
                closeDrawer();
            } else {
                openDrawer();
            }
        });
    }
    if (closeButton) {
        closeButton.addEventListener("click", () => closeDrawer());
    }
    if (backdrop) {
        backdrop.addEventListener("click", () => closeDrawer());
    }
    if (sidebar) {
        sidebar.addEventListener("click", (event) => {
            const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
            if (link && !isDesktop()) {
                closeDrawer({ restoreFocus: false });
            }
        });
        sidebar.addEventListener("keydown", (event) => {
            if (!drawerOpen) {
                return;
            }
            if (event.key === "Escape") {
                if (sidebar.querySelector("details[open]")) {
                    return;
                }
                event.preventDefault();
                closeDrawer();
                return;
            }
            trapFocusWithin(sidebar, event);
        });
    }
    document.addEventListener("keydown", (event) => {
        if (
            event.key === "Escape" &&
            drawerOpen &&
            !(event.target instanceof Element && event.target.closest("details[open]"))
        ) {
            closeDrawer();
        }
    });

    const applyCollapsed = (collapsed) => {
        shell.classList.toggle("sidebar-collapsed", collapsed);
        if (collapseButton) {
            collapseButton.setAttribute("aria-expanded", collapsed ? "false" : "true");
            collapseButton.setAttribute("aria-label", collapsed ? "Развернуть боковую панель" : "Свернуть боковую панель");
            collapseButton.setAttribute("title", collapsed ? "Развернуть панель" : "Свернуть панель");
        }
    };
    applyCollapsed(readCollapsedPreference());
    if (collapseButton) {
        collapseButton.addEventListener("click", () => {
            const next = !shell.classList.contains("sidebar-collapsed");
            applyCollapsed(next);
            storeCollapsedPreference(next);
        });
    }
    const handleViewportChange = () => {
        if (isDesktop()) {
            closeDrawer({ restoreFocus: false });
        }
    };
    if (typeof mediaQuery.addEventListener === "function") {
        mediaQuery.addEventListener("change", handleViewportChange);
    } else if (typeof mediaQuery.addListener === "function") {
        mediaQuery.addListener(handleViewportChange);
    }

    const lazySwitcher = document.querySelector("[data-company-switcher-lazy]");
    if (lazySwitcher) {
        const url = lazySwitcher.getAttribute("data-companies-url");
        if (url) {
            apiRequest(url)
                .then((companies) => {
                    if (Array.isArray(companies)) {
                        renderLazyCompanySwitcher(lazySwitcher, companies);
                    }
                })
                .catch(() => {
                    // Keep the fallback link to the dashboard when loading fails.
                });
        }
    }
}

export function initCopyButtons() {
    for (const button of document.querySelectorAll("[data-copy-button]")) {
        button.addEventListener("click", async () => {
            const sourceId = button.getAttribute("data-copy-target");
            const source = sourceId
                ? document.getElementById(sourceId)
                : button.closest(".copy-row")?.querySelector("[data-copy-source], .copy-field");
            if (!source) {
                return;
            }
            const value = source instanceof HTMLInputElement ? source.value : source.textContent || "";
            try {
                await navigator.clipboard.writeText(value);
                showToast("Ссылка скопирована в буфер обмена.", { type: "success" });
            } catch {
                if (source instanceof HTMLInputElement) {
                    source.focus();
                    source.select();
                }
                showToast("Не удалось скопировать автоматически — скопируйте ссылку вручную.", {
                    type: "info",
                });
            }
        });
    }
}

export function initFloatingMenus() {
    const resetPopoverStyles = (popover) => {
        if (!(popover instanceof HTMLElement)) {
            return;
        }
        for (const property of ["position", "right", "left", "top", "bottom", "width", "zIndex"]) {
            popover.style[property] = "";
        }
    };

    const positionCardMenu = (details) => {
        const summary = details.querySelector(":scope > summary");
        const popover = details.querySelector(":scope > .menu-popover");
        if (!summary || !popover) {
            return;
        }
        popover.style.position = "fixed";
        popover.style.right = "auto";
        popover.style.left = "0px";
        popover.style.top = "0px";
        const rect = summary.getBoundingClientRect();
        const popRect = popover.getBoundingClientRect();
        const width = popRect.width || 204;
        const height = popRect.height || 200;
        let left = rect.right - width;
        left = Math.max(8, Math.min(left, window.innerWidth - width - 8));
        let top = rect.bottom + 4;
        if (top + height > window.innerHeight - 8) {
            top = Math.max(8, rect.top - height - 4);
        }
        popover.style.left = `${left}px`;
        popover.style.top = `${top}px`;
        popover.style.zIndex = "80";
    };

    const isSidebarCollapsed = () =>
        Boolean(document.querySelector("[data-app-shell]")?.classList.contains("sidebar-collapsed")) &&
        window.matchMedia("(min-width: 1024px)").matches;

    const positionSidebarMenu = (details) => {
        const summary = details.querySelector(":scope > summary");
        const popover = details.querySelector(":scope > .sidebar-popover");
        if (!summary || !popover) {
            return;
        }
        popover.style.position = "fixed";
        popover.style.right = "auto";
        popover.style.bottom = "auto";
        popover.style.left = "0px";
        popover.style.top = "0px";
        popover.style.width = "";
        const rect = summary.getBoundingClientRect();
        const popRect = popover.getBoundingClientRect();
        const margin = 8;
        const viewportWidth = window.innerWidth;
        const viewportHeight = window.innerHeight;
        const sidebar = document.querySelector(".sidebar");
        const sidebarWidth = sidebar ? sidebar.getBoundingClientRect().width : 240;
        const collapsed = isSidebarCollapsed();
        const preferredWidth = collapsed
            ? 232
            : Math.max(200, Math.min(276, sidebarWidth - 24));
        const width = Math.min(preferredWidth, viewportWidth - margin * 2);
        let left = rect.left;
        if (collapsed && rect.right + 16 + width <= viewportWidth - margin) {
            left = rect.right + 16;
        } else if (left + width > viewportWidth - margin) {
            left = Math.max(margin, viewportWidth - width - margin);
        }
        left = Math.max(margin, left);
        let top;
        if (details.classList.contains("user-menu")) {
            top = rect.top - popRect.height - 8;
            if (top < margin) {
                top = rect.bottom + 8;
            }
        } else {
            top = rect.top;
            if (top + popRect.height > viewportHeight - margin) {
                top = Math.max(margin, rect.top - popRect.height - 8);
            }
        }
        top = Math.max(margin, Math.min(top, viewportHeight - margin - popRect.height));
        popover.style.width = `${width}px`;
        popover.style.left = `${left}px`;
        popover.style.top = `${top}px`;
        popover.style.zIndex = "140";
    };

    const positionMenu = (details) => {
        if (details.classList.contains("card-menu")) {
            positionCardMenu(details);
        } else if (details.matches("details.company-switch, details.user-menu")) {
            positionSidebarMenu(details);
        }
    };

    const MENU_SELECTOR = "details.menu, details.company-switch, details.user-menu";
    const getPopover = (details) =>
        details.querySelector(":scope > .menu-popover, :scope > .sidebar-popover");

    document.addEventListener(
        "toggle",
        (event) => {
            const details = event.target;
            if (!(details instanceof HTMLDetailsElement)) {
                return;
            }
            const popover = getPopover(details);
            if (!popover) {
                return;
            }
            if (details.open) {
                if (details.matches("details.company-switch, details.user-menu")) {
                    positionSidebarMenu(details);
                    window.requestAnimationFrame(() => {
                        if (details.open) {
                            positionSidebarMenu(details);
                        }
                    });
                } else if (details.classList.contains("card-menu")) {
                    window.requestAnimationFrame(() => {
                        if (details.open) {
                            positionCardMenu(details);
                        }
                    });
                }
            } else {
                resetPopoverStyles(popover);
            }
        },
        true,
    );

    const closeDetails = (details) => {
        details.removeAttribute("open");
        resetPopoverStyles(getPopover(details));
    };

    const closeMenus = (except = null) => {
        for (const details of document.querySelectorAll(`${MENU_SELECTOR}[open]`)) {
            if (details !== except) {
                closeDetails(details);
            }
        }
    };

    document.addEventListener("click", (event) => {
        const target = event.target instanceof Element ? event.target : null;
        const currentMenu = target ? target.closest(MENU_SELECTOR) : null;
        if (target && target.closest("summary")) {
            closeMenus(currentMenu);
            return;
        }
        closeMenus(currentMenu);
    });

    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || document.querySelector("dialog[open]")) {
            return;
        }
        const openMenus = Array.from(document.querySelectorAll(`${MENU_SELECTOR}[open]`));
        if (!openMenus.length) {
            return;
        }
        event.preventDefault();
        for (const details of openMenus) {
            const hadFocus = details.contains(document.activeElement);
            closeDetails(details);
            if (hadFocus) {
                details.querySelector(":scope > summary")?.focus();
            }
        }
    });

    const closeCardMenus = () => {
        for (const details of document.querySelectorAll("details.card-menu[open]")) {
            closeDetails(details);
        }
    };
    const closeSidebarMenus = () => {
        for (const details of document.querySelectorAll(
            "details.company-switch[open], details.user-menu[open]",
        )) {
            closeDetails(details);
        }
    };
    document.addEventListener(
        "scroll",
        (event) => {
            closeCardMenus();
            if (event.target instanceof Element && event.target.closest(".sidebar-scroll")) {
                closeSidebarMenus();
            }
        },
        true,
    );
    window.addEventListener("resize", () => {
        closeCardMenus();
        closeSidebarMenus();
    });
}

export function initProfileDialog() {
    const dialog = document.getElementById("profile");
    if (!(dialog instanceof HTMLDialogElement)) {
        return;
    }
    const input = dialog.querySelector("#display_name");
    const cleanProfileUrl = () => {
        const url = new URL(window.location.href);
        const pathname = url.pathname === "/dashboard/profile" ? "/dashboard" : url.pathname;
        if (url.searchParams.has("profile")) {
            url.searchParams.delete("profile");
            const search = url.searchParams.toString();
            window.history.replaceState(null, "", `${pathname}${search ? `?${search}` : ""}`);
            return;
        }
        if (url.pathname === "/dashboard/profile" || window.location.hash === "#profile") {
            window.history.replaceState(null, "", `${pathname}${url.search}`);
        }
    };
    const closeProfile = () => {
        closeDialog(dialog);
        cleanProfileUrl();
    };
    bindModal(dialog, { onRequestClose: closeProfile });
    for (const close of dialog.querySelectorAll("[data-profile-cancel]")) {
        close.addEventListener("click", (event) => {
            event.preventDefault();
            closeProfile();
        });
    }
    const openProfile = () => {
        const focusTarget = input instanceof HTMLElement ? input : null;
        if (dialog.open) {
            dialog.close();
        }
        openDialog(dialog, { focus: focusTarget });
    };
    const openFromLocation = () => {
        const params = new URLSearchParams(window.location.search);
        if (params.get("profile") === "1" || window.location.hash === "#profile") {
            openProfile();
        }
    };
    if (dialog.open) {
        window.requestAnimationFrame(openProfile);
    } else {
        openFromLocation();
    }
    window.addEventListener("hashchange", () => {
        if (window.location.hash === "#profile" && !dialog.open) {
            openProfile();
        }
    });
}

export function initProjectDialogs() {
    const source = document.querySelector("[data-project-admin-source]");
    const settingsContent = document.querySelector("[data-project-settings-content]");
    const membersContent = document.querySelector("[data-project-members-content]");
    if (source) {
        if (settingsContent) {
            for (const id of [
                "#project-settings-section",
                "#project-restore-section",
                "#project-delete-section",
            ]) {
                const section = source.querySelector(id);
                if (section) {
                    settingsContent.append(section);
                }
            }
        }
        if (membersContent) {
            const membersSection = source.querySelector("#project-members-section");
            if (membersSection) {
                membersContent.append(membersSection);
            }
        }
        if (source.childElementCount === 0) {
            source.remove();
        }
    }

    const dialogs = {
        info: document.getElementById("project-info-dialog"),
        settings: document.getElementById("project-settings-dialog"),
        members: document.getElementById("project-members-dialog"),
    };

    for (const dialog of Object.values(dialogs)) {
        if (!dialog) {
            continue;
        }
        bindModal(dialog, { onRequestClose: () => closeDialog(dialog) });
        for (const button of dialog.querySelectorAll("[data-dialog-close]")) {
            button.addEventListener("click", () => closeDialog(dialog));
        }
    }

    const projectMenuSummary = document.querySelector(".project-menu > summary");

    const openTargetDialog = (dialog, { focus = null } = {}) => {
        if (!dialog) {
            return;
        }
        if (projectMenuSummary instanceof HTMLElement) {
            projectMenuSummary.focus({ preventScroll: true });
        }
        openDialog(dialog, { focus });
    };

    document.addEventListener("click", (event) => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) {
            return;
        }
        const infoTrigger = target.closest("[data-open-project-info]");
        if (infoTrigger) {
            event.preventDefault();
            for (const details of document.querySelectorAll("details.menu[open]")) {
                details.removeAttribute("open");
            }
            openTargetDialog(dialogs.info, {
                focus: dialogs.info?.querySelector("[data-dialog-close]"),
            });
            return;
        }
        const settingsTrigger = target.closest("[data-open-project-settings]");
        if (settingsTrigger) {
            event.preventDefault();
            for (const details of document.querySelectorAll("details.menu[open]")) {
                details.removeAttribute("open");
            }
            const focusDanger = settingsTrigger.hasAttribute("data-focus-danger");
            const dialog = dialogs.settings;
            let focusTarget = null;
            if (dialog) {
                focusTarget = focusDanger
                    ? dialog.querySelector(".danger-zone input:not([type='hidden'])") ||
                      dialog.querySelector(".danger-zone .button")
                    : dialog.querySelector(
                          ".modal-body input:not([type='hidden']), .modal-body select, .modal-body textarea",
                      ) || dialog.querySelector("[data-dialog-close]");
            }
            openTargetDialog(dialog, { focus: focusTarget });
            if (focusDanger && dialog) {
                window.requestAnimationFrame(() => {
                    const dangerZone = dialog.querySelector(".danger-zone");
                    if (dangerZone) {
                        dangerZone.classList.add("is-highlighted");
                        dangerZone.scrollIntoView({ block: "center" });
                    }
                });
            }
            return;
        }
        const membersTrigger = target.closest("[data-open-project-members]");
        if (membersTrigger) {
            event.preventDefault();
            for (const details of document.querySelectorAll("details.menu[open]")) {
                details.removeAttribute("open");
            }
            openTargetDialog(dialogs.members, {
                focus:
                    dialogs.members?.querySelector(".modal-body select") ||
                    dialogs.members?.querySelector("[data-dialog-close]"),
            });
        }
    });
}

export function localTodayIso() {
    const now = new Date();
    const year = now.getFullYear();
    const month = String(now.getMonth() + 1).padStart(2, "0");
    const day = String(now.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
}

export function formatShortDate(isoDate) {
    if (!isoDate || typeof isoDate !== "string") {
        return "";
    }
    const datePart = isoDate.slice(0, 10);
    const [year, month, day] = datePart.split("-");
    if (!year || !month || !day) {
        return isoDate;
    }
    return `${day}.${month}.${year}`;
}

export function formatDateTime(isoDateTime) {
    if (!isoDateTime) {
        return "";
    }
    const date = new Date(isoDateTime);
    if (Number.isNaN(date.getTime())) {
        return isoDateTime;
    }
    const day = String(date.getUTCDate()).padStart(2, "0");
    const month = String(date.getUTCMonth() + 1).padStart(2, "0");
    const year = date.getUTCFullYear();
    const hours = String(date.getUTCHours()).padStart(2, "0");
    const minutes = String(date.getUTCMinutes()).padStart(2, "0");
    return `${day}.${month}.${year} ${hours}:${minutes} UTC`;
}

export function isHtmlElement(value) {
    return value instanceof HTMLElement;
}
