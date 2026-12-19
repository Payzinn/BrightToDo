export class ApiError extends Error {
    constructor(status, message, data = null) {
        super(message);
        this.name = "ApiError";
        this.status = status;
        this.data = data;
    }
}

export function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
}

export function extractErrorMessage(payload, fallback = "Не удалось выполнить действие") {
    if (payload && typeof payload === "object") {
        if (typeof payload.detail === "string" && payload.detail.trim()) {
            return payload.detail;
        }
        if (Array.isArray(payload.detail) && payload.detail.length > 0) {
            const first = payload.detail[0];
            if (first && typeof first.msg === "string" && first.msg.trim()) {
                return first.msg.replace(/^Value error,\s*/, "");
            }
        }
        if (typeof payload.message === "string" && payload.message.trim()) {
            return payload.message;
        }
    }
    return fallback;
}

function fallbackMessageForStatus(status) {
    if (status === 401) {
        return "Требуется авторизация. Войдите снова.";
    }
    if (status === 403) {
        return "Недостаточно прав для выполнения действия.";
    }
    if (status === 404) {
        return "Ресурс не найден.";
    }
    if (status === 409) {
        return "Состояние уже изменилось. Обновите данные и повторите действие.";
    }
    if (status === 422) {
        return "Некорректные данные запроса.";
    }
    if (status >= 500) {
        return "Внутренняя ошибка сервера. Попробуйте позже.";
    }
    return "Не удалось выполнить действие.";
}

export async function apiRequest(url, options = {}) {
    const {
        method = "GET",
        body,
        headers = {},
        csrf = false,
        signal,
        credentials = "same-origin",
    } = options;
    const requestHeaders = { Accept: "application/json", ...headers };
    const init = { method, credentials, headers: requestHeaders };
    if (body !== undefined) {
        requestHeaders["Content-Type"] = "application/json";
        init.body = JSON.stringify(body);
    }
    const upperMethod = method.toUpperCase();
    const isMutation = upperMethod !== "GET" && upperMethod !== "HEAD";
    if (csrf && isMutation) {
        requestHeaders["X-CSRF-Token"] = getCsrfToken();
    }
    if (signal) {
        init.signal = signal;
    }
    let response;
    try {
        response = await fetch(url, init);
    } catch (error) {
        if (error && error.name === "AbortError") {
            throw error;
        }
        let message = "Не удалось связаться с сервером. Проверьте подключение и повторите попытку.";
        if (isMutation) {
            message =
                typeof navigator !== "undefined" && navigator.onLine === false
                    ? "Связь с сервером потеряна. Результат последнего действия пока не подтверждён."
                    : "Не удалось подтвердить результат операции. Обновляем данные с сервера.";
        }
        throw new ApiError(0, message);
    }
    let payload = null;
    if (response.status !== 204) {
        const contentType = response.headers.get("content-type") || "";
        if (contentType.includes("application/json")) {
            try {
                payload = await response.json();
            } catch {
                payload = null;
            }
        } else {
            try {
                payload = await response.text();
            } catch {
                payload = null;
            }
        }
    }
    if (!response.ok) {
        throw new ApiError(
            response.status,
            extractErrorMessage(payload, fallbackMessageForStatus(response.status)),
            payload,
        );
    }
    return payload;
}
