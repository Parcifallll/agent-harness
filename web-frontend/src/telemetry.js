const TELEMETRY_ENDPOINT = "/api/telemetry";

function sendTelemetry(payload) {
    const body = JSON.stringify({
        service: "web-frontend",
        ts: new Date().toISOString(),
        ...payload,
    });

    try {
        if (navigator.sendBeacon) {
            const blob = new Blob([body], { type: "application/json" });
            navigator.sendBeacon(TELEMETRY_ENDPOINT, blob);
            return;
        }
    } catch {
        // Fallback to fetch below
    }

    fetch(TELEMETRY_ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
        keepalive: true,
    }).catch(() => {
        // Не ломаем UI, если эндпоинт телеметрии ещё не поднят на мосту
    });
}

export function trackEvent(eventName, meta = {}) {
    sendTelemetry({ kind: "event", event: eventName, ...meta });
}

export function trackError(errorName, details = {}) {
    sendTelemetry({ kind: "error", error: errorName, ...details });
}

export function installGlobalErrorHandlers() {
    const onError = (event) => {
        trackError("window_error", {
            message: event?.message || "unknown_error",
            source: event?.filename || "inline",
            line: event?.lineno || 0,
            col: event?.colno || 0,
        });
    };

    const onRejection = (event) => {
        const reason = event?.reason;
        trackError("unhandled_rejection", {
            message: typeof reason === "string" ? reason : reason?.message || "promise_rejected",
        });
    };

    window.addEventListener("error", onError);
    window.addEventListener("unhandledrejection", onRejection);

    return () => {
        window.removeEventListener("error", onError);
        window.removeEventListener("unhandledrejection", onRejection);
    };
}