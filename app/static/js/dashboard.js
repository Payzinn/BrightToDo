const RECENT_PROJECTS_LIMIT = 5;
const RECENT_PROJECTS_STORAGE_PREFIX = "brighttodo.recentProjects.v1.";
const PROJECT_ID_PATTERN =
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function accountId() {
    return document.body?.dataset.accountId || "";
}

function storageKey(ownerId) {
    return `${RECENT_PROJECTS_STORAGE_PREFIX}${ownerId}`;
}

function readRecentIds(ownerId) {
    if (!ownerId) {
        return [];
    }
    try {
        const raw = window.localStorage.getItem(storageKey(ownerId));
        if (!raw) {
            return [];
        }
        const parsed = JSON.parse(raw);
        if (!Array.isArray(parsed)) {
            return [];
        }
        return parsed.filter(
            (value, index, values) =>
                typeof value === "string" &&
                PROJECT_ID_PATTERN.test(value) &&
                values.indexOf(value) === index,
        );
    } catch {
        return [];
    }
}

function writeRecentIds(ownerId, ids) {
    if (!ownerId) {
        return;
    }
    try {
        window.localStorage.setItem(
            storageKey(ownerId),
            JSON.stringify(ids.slice(0, RECENT_PROJECTS_LIMIT)),
        );
    } catch {
        // localStorage may be unavailable; recent projects are optional.
    }
}

function recordRecentProject(ownerId, projectId) {
    if (!ownerId || !PROJECT_ID_PATTERN.test(projectId)) {
        return;
    }
    const current = readRecentIds(ownerId);
    const next = [projectId, ...current.filter((id) => id !== projectId)];
    writeRecentIds(ownerId, next);
}

function renderRecentProjects(root, ownerId) {
    const template = root.querySelector("template[data-project-catalog]");
    const list = root.querySelector("[data-recent-projects-list]");
    const empty = root.querySelector("[data-recent-projects-empty]");
    if (!(template instanceof HTMLTemplateElement) || !(list instanceof HTMLElement)) {
        return;
    }
    const catalog = new Map();
    for (const link of template.content.querySelectorAll("[data-project-id]")) {
        const id = link.getAttribute("data-project-id") || "";
        const href = link.getAttribute("href") || "";
        const name = link.getAttribute("data-project-name") || link.textContent || "";
        if (PROJECT_ID_PATTERN.test(id) && href) {
            catalog.set(id, { href, name });
        }
    }
    const stored = readRecentIds(ownerId);
    const valid = stored.filter((id) => catalog.has(id)).slice(0, RECENT_PROJECTS_LIMIT);
    if (valid.length !== stored.length) {
        writeRecentIds(ownerId, valid);
    }
    list.replaceChildren();
    for (const id of valid) {
        const entry = catalog.get(id);
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.className = "dashboard-recent-link";
        link.href = entry.href;
        link.textContent = entry.name;
        link.dataset.projectId = id;
        item.append(link);
        list.append(item);
    }
    if (valid.length > 0) {
        list.hidden = false;
        if (empty instanceof HTMLElement) {
            empty.hidden = true;
        }
    } else {
        list.hidden = true;
        if (empty instanceof HTMLElement) {
            empty.hidden = false;
        }
    }
}

export function initDashboard() {
    const ownerId = accountId();
    const workspace = document.querySelector("[data-project-workspace][data-project-id]");
    if (workspace instanceof HTMLElement) {
        recordRecentProject(ownerId, workspace.dataset.projectId || "");
    }
    const recent = document.querySelector("[data-recent-projects]");
    if (recent instanceof HTMLElement) {
        renderRecentProjects(recent, ownerId);
    }
}
