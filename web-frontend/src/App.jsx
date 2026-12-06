import TelegramLogin from "./TelegramLogin.jsx";
import { useEffect, useRef, useState } from "react";

const BOT_USERNAME = import.meta.env.VITE_BOT_USERNAME || "loki";

export default function App() {
    const [user, setUser] = useState(null);
    const [messages, setMessages] = useState([]);
    const [text, setText] = useState("");
    const wsRef = useRef(null);

    useEffect(() => {
        if (!user?.user_id) return;

        const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
        const ws = new WebSocket(`${proto}//${window.location.host}/ws/${user.user_id}`);
        wsRef.current = ws;

        ws.onmessage = (event) => {
            try {
                const data = JSON.parse(event.data);
                // Показываем всё, что пришло из replies.web (answer, user_message, reminder, error)
                setMessages((prev) => [...prev, data]);
            } catch {
                // Игнорируем битый кадр
            }
        };

        return () => {
            ws.close();
        };
    }, [user]);

    async function handleSend(e) {
        e.preventDefault();
        const clean = text.trim();
        if (!clean || !user?.user_id) return;

        setText("");
        setMessages((prev) => [
            ...prev,
            {
                reply_id: crypto.randomUUID(),
                user_id: user.user_id,
                origin: "web",
                type: "user_message",
                text: clean,
                created_at: new Date().toISOString(),
            },
        ]);

        await fetch("/api/tasks", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ user_id: user.user_id, text: clean }),
        });
    }

    return (
        <div style={{ maxWidth: 720, margin: "40px auto", fontFamily: "sans-serif" }}>
            <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <h1>Loki</h1>
                {user && <span>ID: {user.user_id}</span>}
            </header>

            {!user ? (
                <div style={{ marginTop: 32 }}>
                    <p>Войди через Telegram, чтобы открыть общий чат:</p>
                    <TelegramLogin botUsername={BOT_USERNAME} onAuth={setUser} />
                </div>
            ) : (
                <>
                    <div
                        style={{
                            border: "1px solid #ccc",
                            borderRadius: 8,
                            padding: 16,
                            height: 420,
                            overflowY: "auto",
                            marginTop: 16,
                        }}
                    >
                        {messages.map((m, idx) => (
                            <div key={m.reply_id || idx} style={{ marginBottom: 10 }}>
                                <strong>[{m.origin} / {m.type}]</strong>: {m.text}
                            </div>
                        ))}
                    </div>

                    <form onSubmit={handleSend} style={{ display: "flex", gap: 8, marginTop: 12 }}>
                        <input
                            type="text"
                            value={text}
                            onChange={(e) => setText(e.target.value)}
                            placeholder="Напиши сообщение..."
                            style={{ flex: 1, padding: 10 }}
                        />
                        <button type="submit" style={{ padding: "10px 18px" }}>
                            Отправить
                        </button>
                    </form>
                </>
            )}
        </div>
    );
}
