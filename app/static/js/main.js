import { initProjectBoard } from "./board.js";
import { initCopyButtons, initFloatingMenus, initProjectDialogs, initSidebar } from "./ui.js";

function initApp() {
    document.body.classList.add("js-ready");
    initSidebar();
    initFloatingMenus();
    initProjectDialogs();
    initCopyButtons();
    initProjectBoard();
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initApp, { once: true });
} else {
    initApp();
}
