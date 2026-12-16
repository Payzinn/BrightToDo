document.addEventListener("DOMContentLoaded", () => {
    const yearElement = document.querySelector("[data-current-year]");

    if (yearElement) {
        yearElement.textContent = String(new Date().getFullYear());
    }

    document.body.classList.add("js-ready");
});
