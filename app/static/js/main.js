import { initProjectBoard } from "./board.js";
import { initDashboard } from "./dashboard.js";
import {
    initCopyButtons,
    initFloatingMenus,
    initProfileDialog,
    initProjectDialogs,
    initSidebar,
} from "./ui.js";

function initApp() {
    document.body.classList.add("js-ready");
    initSidebar();
    initFloatingMenus();
    initProfileDialog();
    initProjectDialogs();
    initCopyButtons();
    initProjectBoard();
    initDashboard();
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initApp, { once: true });
} else {
    initApp();
}
