import { useState } from "react";

const DEFAULT_USER_ID = 1345636491;

export default function TelegramLogin({ onAuth }) {
    const [userId, setUserId] = useState(String(DEFAULT_USER_ID));
    const [loading, setLoading] = useState(false);

    async function handleSubmit(e) {
        e.preventDefault();
        const parsedId = Number(userId);
        if (!Number.isInteger(parsedId) || parsedId <= 0 || loading) return;

        setLoading(true);
        try {
            const res = await fetch("/api/auth/telegram", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    id: parsedId,
                    first_name: "User",
                    username: "telegram_user",
                    auth_date: Math.floor(Date.now() / 1000),
                    hash: "dev-bypass",
                }),
            });

            if (res.ok) {
                const verified = await res.json();
                onAuth({
                    ...verified,
                    user_id: verified.user_id ?? verified.id ?? parsedId,
                });
            } else {
                alert("Ошибка проверки входа");
            }
        } finally {
            setLoading(false);
        }
    }

    return (
        <form
            onSubmit={handleSubmit}
            style={{
                display: "flex",
                flexDirection: "column",
                gap: 10,
                maxWidth: 320,
                margin: "0 auto",
            }}
        >
            <input
                type="number"
                value={userId}
                onChange={(e) => setUserId(e.target.value)}
                placeholder="Telegram user_id"
                style={{
                    padding: "10px 12px",
                    borderRadius: 8,
                    border: "1px solid rgba(148, 163, 184, 0.35)",
                    background: "#0f172a",
                    color: "#f8fafc",
                    fontSize: 14,
                }}
            />
            <button
                type="submit"
                disabled={loading}
                style={{
                    padding: "10px 16px",
                    borderRadius: 8,
                    border: "none",
                    background: loading ? "#475569" : "#2563eb",
                    color: "#ffffff",
                    fontWeight: 600,
                    fontSize: 14,
                    cursor: loading ? "not-allowed" : "pointer",
                }}
            >
                {loading ? "Вход..." : "Войти по user_id"}
            </button>
        </form>
    );
}