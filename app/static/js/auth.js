function initPasswordToggles() {
    for (const button of document.querySelectorAll("[data-password-toggle]")) {
        const inputId = button.getAttribute("aria-controls");
        const input = inputId ? document.getElementById(inputId) : null;
        if (!(input instanceof HTMLInputElement)) {
            continue;
        }
        const setVisible = (visible) => {
            input.type = visible ? "text" : "password";
            button.setAttribute("aria-pressed", visible ? "true" : "false");
            const label = visible ? "Скрыть пароль" : "Показать пароль";
            button.setAttribute("aria-label", label);
            button.setAttribute("title", label);
        };
        setVisible(input.type === "text");
        button.addEventListener("click", () => {
            setVisible(input.type === "password");
        });
    }
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initPasswordToggles, { once: true });
} else {
    initPasswordToggles();
}
