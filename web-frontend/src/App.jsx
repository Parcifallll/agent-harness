import { useEffect, useRef, useState } from "react";
import TelegramLogin from "./TelegramLogin";
import { installGlobalErrorHandlers, trackError, trackEvent } from "./telemetry";

const BOT_USERNAME = import.meta.env.VITE_BOT_USERNAME;

export default function App() {
    const [user, setUser] = useState(null);
    const [messages, setMessages] = useState([]);
    const [text, setText] = useState("");
    const [wsStatus, setWsStatus] = useState("idle"); // idle | connecting | open | closed | error
    const [sending, setSending] = useState(false);
    const wsRef = useRef(null);
    const listEndRef = useRef(null);

    useEffect(() => installGlobalErrorHandlers(), []);

    useEffect(() => {
        listEndRef.current?.scrollIntoView({ behavior: "smooth" });
    }, [messages]);

    useEffect(() => {
        if (!user?.user_id) {
            setWsStatus("idle");
            return;
        }

        let active = true;
        setWsStatus("connecting");
        trackEvent("ws_connect_start", { user_id: user.user_id });

        const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
        const ws = new WebSocket(`${proto}//${window.location.host}/ws/${user.user_id}`);
        wsRef.current = ws;

        ws.onopen = () => {
            if (!active) return;
            setWsStatus("open");
            trackEvent("ws_connected", { user_id: user.user_id });
        };

        ws.onmessage = (event) => {
            if (!active) return;
            try {
                const data = JSON.parse(event.data);
                trackEvent("ws_reply_received", {
                    user_id: user.user_id,
                    origin: data?.origin || "unknown",
                    type: data?.type || "unknown",
                    task_id: data?.task_id || null,
                });

                setMessages((prev) => {
                    if (data?.reply_id && prev.some((m) => m.reply_id === data.reply_id)) {
                        return prev;
                    }
                    return [
                        ...prev,
                        {
                            ...data,
                            reply_id: data?.reply_id || crypto.randomUUID(),
                            created_at: data?.created_at || new Date().toISOString(),
                        },
                    ];
                });
            } catch {
                trackError("ws_invalid_json", { user_id: user.user_id });
            }
        };

        ws.onerror = () => {
            if (!active) return;
            setWsStatus("error");
            trackError("ws_error", { user_id: user.user_id });
        };

        ws.onclose = (ev) => {
            if (!active) return;
            setWsStatus("closed");
            trackEvent("ws_closed", {
                user_id: user.user_id,
                code: ev?.code ?? null,
                wasClean: Boolean(ev?.wasClean),
            });
        };

        return () => {
            active = false;
            ws.close();
        };
    }, [user]);

    async function handleSend(e) {
        e.preventDefault();
        const clean = text.trim();
        if (!clean || !user?.user_id || sending) return;

        const taskId = crypto.randomUUID();
        setText("");
        setSending(true);

        setMessages((prev) => [
            ...prev,
            {
                reply_id: taskId,
                task_id: taskId,
                user_id: user.user_id,
                origin: "web",
                type: "user_message",
                text: clean,
                created_at: new Date().toISOString(),
            },
        ]);

        trackEvent("task_send_attempt", { user_id: user.user_id, task_id: taskId });

        try {
            const res = await fetch("/api/tasks", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-Request-Id": taskId,
                },
                body: JSON.stringify({
                    user_id: user.user_id,
                    text: clean,
                    task_id: taskId,
                }),
            });

            if (!res.ok) {
                trackError("task_send_http_error", {
                    user_id: user.user_id,
                    task_id: taskId,
                    status: res.status,
                });
                setMessages((prev) => [
                    ...prev,
                    {
                        reply_id: crypto.randomUUID(),
                        task_id: taskId,
                        user_id: user.user_id,
                        origin: "web",
                        type: "error",
                        text: `Не удалось отправить сообщение (HTTP ${res.status})`,
                        created_at: new Date().toISOString(),
                    },
                ]);
            } else {
                trackEvent("task_send_ok", { user_id: user.user_id, task_id: taskId });
            }
        } catch (err) {
            trackError("task_send_network_error", {
                user_id: user.user_id,
                task_id: taskId,
                message: err?.message || "network_error",
            });
            setMessages((prev) => [
                ...prev,
                {
                    reply_id: crypto.randomUUID(),
                    task_id: taskId,
                    user_id: user.user_id,
                    origin: "web",
                    type: "error",
                    text: "Ошибка сети при отправке сообщения",
                    created_at: new Date().toISOString(),
                },
            ]);
        } finally {
            setSending(false);
        }
    }

    const statusMeta = {
        idle: { label: "Ожидание входа", dot: "#94a3b8" },
        connecting: { label: "Подключение WS...", dot: "#f59e0b" },
        open: { label: "WS синк активен", dot: "#10b981" },
        closed: { label: "WS закрыт", dot: "#64748b" },
        error: { label: "Ошибка WS", dot: "#ef4444" },
    }[wsStatus] || { label: wsStatus, dot: "#94a3b8" };

    return (
        <div
            style={{
                minHeight: "100vh",
                background: "radial-gradient(circle at top, #1e293b 0%, #0f172a 60%)",
                color: "#f8fafc",
                fontFamily: "Inter, system-ui, -apple-system, sans-serif",
                padding: "28px 16px",
            }}
        >
            <div
                style={{
                    maxWidth: 820,
                    margin: "0 auto",
                    background: "rgba(15, 23, 42, 0.88)",
                    border: "1px solid rgba(148, 163, 184, 0.18)",
                    borderRadius: 18,
                    boxShadow: "0 24px 60px rgba(0, 0, 0, 0.45)",
                    overflow: "hidden",
                }}
            >
                <header
                    style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                        padding: "18px 22px",
                        borderBottom: "1px solid rgba(148, 163, 184, 0.14)",
                        background: "rgba(30, 41, 59, 0.55)",
                    }}
                >
                    <div>
                        <h1 style={{ margin: 0, fontSize: 20, fontWeight: 700, letterSpacing: "-0.01em" }}>
                            Loki · Agent Chat
                        </h1>
                        <div style={{ fontSize: 12, color: "#94a3b8", marginTop: 2 }}>
                            Синхронизация Web ↔ Telegram через RabbitMQ
                        </div>
                    </div>

                    <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
            <span
                style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 7,
                    padding: "6px 12px",
                    borderRadius: 999,
                    fontSize: 12,
                    background: "rgba(15, 23, 42, 0.75)",
                    border: "1px solid rgba(148, 163, 184, 0.2)",
                }}
            >
              <span
                  style={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      background: statusMeta.dot,
                  }}
              />
                {statusMeta.label}
            </span>

                        {user && (
                            <>
                <span
                    style={{
                        fontSize: 12,
                        color: "#cbd5e1",
                        padding: "6px 10px",
                        borderRadius: 8,
                        background: "rgba(51, 65, 85, 0.55)",
                    }}
                >
                  ID: {user.user_id}
                </span>
                                <button
                                    type="button"
                                    onClick={() => {
                                        trackEvent("logout", { user_id: user.user_id });
                                        setUser(null);
                                        setMessages([]);
                                    }}
                                    style={{
                                        padding: "6px 10px",
                                        fontSize: 12,
                                        borderRadius: 8,
                                        border: "1px solid rgba(148, 163, 184, 0.25)",
                                        background: "transparent",
                                        color: "#e2e8f0",
                                        cursor: "pointer",
                                    }}
                                >
                                    Выйти
                                </button>
                            </>
                        )}
                    </div>
                </header>

                {!user ? (
                    <div style={{ padding: "48px 24px", textAlign: "center" }}>
                        <div style={{ fontSize: 16, fontWeight: 600, marginBottom: 8 }}>
                            Вход в общий чат агента
                        </div>
                        <p style={{ color: "#94a3b8", fontSize: 14, maxWidth: 420, margin: "0 auto 24px" }}>
                            Войди под своим аккаунтом, чтобы видеть сообщения из веба и Telegram в одном потоке.
                        </p>
                        <div style={{ display: "inline-flex", justifyContent: "center" }}>
                            <TelegramLogin
                                botUsername={BOT_USERNAME}
                                onAuth={(authUser) => {
                                    trackEvent("login_success", { user_id: authUser?.user_id });
                                    setUser(authUser);
                                }}
                            />
                        </div>
                    </div>
                ) : (
                    <div style={{ padding: 20 }}>
                        <div
                            style={{
                                border: "1px solid rgba(148, 163, 184, 0.16)",
                                borderRadius: 14,
                                padding: 16,
                                height: 440,
                                overflowY: "auto",
                                background: "rgba(2, 6, 23, 0.55)",
                                display: "flex",
                                flexDirection: "column",
                                gap: 10,
                            }}
                        >
                            {messages.length === 0 && (
                                <div style={{ color: "#64748b", fontSize: 14, margin: "auto", textAlign: "center" }}>
                                    Сообщений пока нет. Напиши в веб или отправь сообщение боту в Telegram.
                                </div>
                            )}

                            {messages.map((m, idx) => {
                                const isUser = m.type === "user_message";
                                const isError = m.type === "error";
                                const badgeBg = isError
                                    ? "rgba(239, 68, 68, 0.18)"
                                    : isUser
                                        ? "rgba(59, 130, 246, 0.18)"
                                        : "rgba(16, 185, 129, 0.16)";
                                const badgeBorder = isError
                                    ? "rgba(239, 68, 68, 0.45)"
                                    : isUser
                                        ? "rgba(59, 130, 246, 0.4)"
                                        : "rgba(16, 185, 129, 0.35)";

                                return (
                                    <div
                                        key={m.reply_id || idx}
                                        style={{
                                            alignSelf: isUser ? "flex-end" : "flex-start",
                                            maxWidth: "82%",
                                            padding: "10px 14px",
                                            borderRadius: 12,
                                            background: badgeBg,
                                            border: `1px solid ${badgeBorder}`,
                                        }}
                                    >
                                        <div
                                            style={{
                                                display: "flex",
                                                justifyContent: "space-between",
                                                gap: 12,
                                                fontSize: 11,
                                                color: "#94a3b8",
                                                marginBottom: 4,
                                            }}
                                        >
                      <span>
                        [{m.origin || "agent"} / {m.type || "message"}]
                      </span>
                                            {m.created_at && (
                                                <span>
                          {new Date(m.created_at).toLocaleTimeString([], {
                              hour: "2-digit",
                              minute: "2-digit",
                              second: "2-digit",
                          })}
                        </span>
                                            )}
                                        </div>
                                        <div style={{ fontSize: 14, lineHeight: 1.45, whiteSpace: "pre-wrap" }}>
                                            {m.text}
                                        </div>
                                    </div>
                                );
                            })}
                            <div ref={listEndRef} />
                        </div>

                        <form onSubmit={handleSend} style={{ display: "flex", gap: 10, marginTop: 14 }}>
                            <input
                                type="text"
                                value={text}
                                onChange={(e) => setText(e.target.value)}
                                placeholder="Напиши сообщение агенту..."
                                style={{
                                    flex: 1,
                                    padding: "12px 14px",
                                    borderRadius: 12,
                                    border: "1px solid rgba(148, 163, 184, 0.25)",
                                    background: "rgba(15, 23, 42, 0.9)",
                                    color: "#f8fafc",
                                    fontSize: 14,
                                    outline: "none",
                                }}
                            />
                            <button
                                type="submit"
                                disabled={sending}
                                style={{
                                    padding: "12px 20px",
                                    borderRadius: 12,
                                    border: "none",
                                    background: sending ? "#475569" : "#2563eb",
                                    color: "#ffffff",
                                    fontWeight: 600,
                                    fontSize: 14,
                                    cursor: sending ? "not-allowed" : "pointer",
                                }}
                            >
                                {sending ? "Отправка..." : "Отправить"}
                            </button>
                        </form>
                    </div>
                )}
            </div>
        </div>
    );
}