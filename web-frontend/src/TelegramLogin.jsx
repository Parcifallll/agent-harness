export default function TelegramLogin({ onAuth }) {
    return (
        <button
            type="button"
            onClick={() =>
                onAuth({
                    user_id: 10001,
                    id: 10001,
                    first_name: "DevUser",
                    username: "dev_user",
                    auth_date: Math.floor(Date.now() / 1000),
                    hash: "dev-bypass",
                })
            }
            style={{
                padding: "10px 18px",
                fontSize: "16px",
                cursor: "pointer",
                borderRadius: "6px",
                border: "1px solid #ccc",
            }}
        >
            Войти как тестовый юзер
        </button>
    );
}