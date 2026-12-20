import { initProjectBoard } from "./board.js";
import {
    initCopyButtons,
    initFloatingMenus,
    initProfileEditor,
    initProjectDialogs,
    initSidebar,
} from "./ui.js";

function initApp() {
    document.body.classList.add("js-ready");
    initSidebar();
    initFloatingMenus();
    initProfileEditor();
    initProjectDialogs();
    initCopyButtons();
    initProjectBoard();
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initApp, { once: true });
} else {
    initApp();
}
