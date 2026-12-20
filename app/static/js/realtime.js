const INITIAL_RECONNECT_DELAY = 1000;
const MAX_RECONNECT_DELAY = 30000;
const RECONNECT_FACTOR = 1.8;
const STABLE_CONNECTION_MS = 5000;
const MAX_RECONNECT_ATTEMPTS_FOR_DELAY = 20;
const MAX_INCOMING_MESSAGE_LENGTH = 65536;
const FATAL_CLOSE_CODES = new Set([1008, 4001, 4003, 4004]);

let activeRealtime = null;

function buildBoardWebSocketUrl(projectId) {
    const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${scheme}//${window.location.host}/api/v1/projects/${encodeURIComponent(projectId)}/board/ws`;
}

export function initBoardRealtime({
    projectId,
    onOpen,
    onMessage,
    onClose,
    onResume,
    onAuthLost,
}) {
    if (activeRealtime && activeRealtime.projectId === projectId && !activeRealtime.isStopped()) {
        return activeRealtime;
    }
    if (activeRealtime) {
        activeRealtime.stop({ reason: "replaced" });
    }

    const socketUrl = buildBoardWebSocketUrl(projectId);
    let socket = null;
    let stopped = false;
    let everOpened = false;
    let reconnectAttempts = 0;
    let reconnectTimer = null;
    let stableResetTimer = null;
    let suppressClose = false;
    let pageHiddenForUnload = false;

    const setRealtimeState = (value) => {
        if (typeof document !== "undefined" && document.body) {
            document.body.dataset.realtimeState = value;
        }
    };

    const clearReconnectTimer = () => {
        if (reconnectTimer !== null) {
            window.clearTimeout(reconnectTimer);
            reconnectTimer = null;
        }
    };

    const clearStableResetTimer = () => {
        if (stableResetTimer !== null) {
            window.clearTimeout(stableResetTimer);
            stableResetTimer = null;
        }
    };

    const scheduleReconnect = () => {
        if (stopped || reconnectTimer !== null || pageHiddenForUnload) {
            return;
        }
        const attempt = Math.min(reconnectAttempts, MAX_RECONNECT_ATTEMPTS_FOR_DELAY);
        const base = Math.min(
            INITIAL_RECONNECT_DELAY * RECONNECT_FACTOR ** attempt,
            MAX_RECONNECT_DELAY,
        );
        const jittered = Math.round(base * (0.8 + Math.random() * 0.4));
        const delay = Math.min(MAX_RECONNECT_DELAY, Math.max(250, jittered));
        reconnectAttempts = Math.min(reconnectAttempts + 1, 1000);
        reconnectTimer = window.setTimeout(() => {
            reconnectTimer = null;
            connect();
        }, delay);
    };

    const handleSocketClose = (event) => {
        socket = null;
        clearStableResetTimer();
        if (stopped || suppressClose || pageHiddenForUnload) {
            return;
        }
        setRealtimeState("disconnected");
        const code = Number(event.code);
        const fatal = FATAL_CLOSE_CODES.has(code);
        const attemptBefore = reconnectAttempts;
        if (typeof onClose === "function") {
            onClose({
                code,
                wasClean: Boolean(event.wasClean),
                reconnecting: !fatal,
                willRetry: !fatal && attemptBefore === 0,
            });
        }
        if (code === 4001 || code === 4003 || code === 4004) {
            stopped = true;
            return;
        }
        if (!fatal) {
            scheduleReconnect();
        }
    };

    const connect = () => {
        if (stopped || pageHiddenForUnload) {
            return;
        }
        if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
            return;
        }
        clearReconnectTimer();
        setRealtimeState("connecting");
        let ws;
        try {
            ws = new WebSocket(socketUrl);
        } catch {
            scheduleReconnect();
            if (typeof onClose === "function") {
                onClose({ code: 1006, wasClean: false, reconnecting: true, willRetry: false });
            }
            return;
        }
        socket = ws;
        ws.addEventListener("open", () => {
            if (socket !== ws || stopped) {
                return;
            }
            clearStableResetTimer();
            stableResetTimer = window.setTimeout(() => {
                stableResetTimer = null;
                if (socket === ws && !stopped) {
                    reconnectAttempts = 0;
                }
            }, STABLE_CONNECTION_MS);
            setRealtimeState("connected");
            const reconnected = everOpened;
            everOpened = true;
            if (typeof onOpen === "function") {
                onOpen({ reconnected });
            }
        });
        ws.addEventListener("message", (event) => {
            if (socket !== ws || stopped) {
                return;
            }
            if (typeof event.data !== "string" || event.data.length > MAX_INCOMING_MESSAGE_LENGTH) {
                return;
            }
            let payload;
            try {
                payload = JSON.parse(event.data);
            } catch {
                return;
            }
            if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
                return;
            }
            if (typeof onMessage === "function") {
                onMessage(payload);
            }
        });
        ws.addEventListener("close", (event) => {
            if (socket === ws) {
                handleSocketClose(event);
            }
        });
        ws.addEventListener("error", () => {
            // The close event handles status and reconnection.
        });
    };

    const notifyResume = () => {
        if (stopped || pageHiddenForUnload) {
            return;
        }
        if (typeof onResume === "function") {
            onResume();
        }
    };

    const handleVisibilityChange = () => {
        if (stopped || pageHiddenForUnload) {
            return;
        }
        if (document.visibilityState === "visible") {
            if (!socket || socket.readyState === WebSocket.CLOSED) {
                reconnectAttempts = 0;
                connect();
            }
            notifyResume();
        }
    };

    const handleOnline = () => {
        if (stopped || pageHiddenForUnload) {
            return;
        }
        if (!socket || socket.readyState === WebSocket.CLOSED) {
            reconnectAttempts = 0;
            connect();
        }
        notifyResume();
    };

    const handlePageHide = () => {
        pageHiddenForUnload = true;
        clearReconnectTimer();
        clearStableResetTimer();
        suppressClose = true;
        if (socket) {
            try {
                socket.close(1000, "pagehide");
            } catch {
                // Socket may already be closing.
            }
            socket = null;
        }
        window.setTimeout(() => {
            suppressClose = false;
        }, 0);
    };

    const handlePageShow = (event) => {
        if (!event.persisted) {
            return;
        }
        pageHiddenForUnload = false;
        reconnectAttempts = 0;
        connect();
        notifyResume();
    };

    if (typeof document !== "undefined") {
        document.addEventListener("visibilitychange", handleVisibilityChange);
    }
    window.addEventListener("online", handleOnline);
    window.addEventListener("pagehide", handlePageHide);
    window.addEventListener("pageshow", handlePageShow);

    const controller = {
        projectId,
        isConnected: () => Boolean(socket && socket.readyState === WebSocket.OPEN),
        isStopped: () => stopped,
        reconnectNow: () => {
            if (stopped || pageHiddenForUnload) {
                return;
            }
            if (socket && socket.readyState === WebSocket.OPEN) {
                return;
            }
            clearReconnectTimer();
            reconnectAttempts = 0;
            connect();
        },
        stop: ({ reason = "stopped" } = {}) => {
            if (stopped) {
                return;
            }
            stopped = true;
            setRealtimeState("stopped");
            clearReconnectTimer();
            clearStableResetTimer();
            suppressClose = true;
            if (typeof document !== "undefined") {
                document.removeEventListener("visibilitychange", handleVisibilityChange);
            }
            window.removeEventListener("online", handleOnline);
            window.removeEventListener("pagehide", handlePageHide);
            window.removeEventListener("pageshow", handlePageShow);
            if (socket) {
                try {
                    socket.close(1000, reason);
                } catch {
                    // Ignore close errors for an already closed socket.
                }
                socket = null;
            }
            if (activeRealtime === controller) {
                activeRealtime = null;
            }
        },
    };

    activeRealtime = controller;
    connect();
    return controller;
}
