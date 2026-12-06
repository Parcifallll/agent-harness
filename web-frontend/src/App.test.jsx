import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import App from "./App.jsx";

class MockWebSocket {
    static instances = [];

    constructor(url) {
        this.url = url;
        this.readyState = 1;
        this.sent = [];
        MockWebSocket.instances.push(this);
    }

    send(data) {
        this.sent.push(data);
    }

    close() {
        this.readyState = 3;
        if (this.onclose) this.onclose({ type: "close" });
    }

    emitMessage(rawData) {
        if (this.onmessage) {
            this.onmessage({
                data: typeof rawData === "string" ? rawData : JSON.stringify(rawData),
            });
        }
    }
}

describe("web-frontend chat and WebSocket flow", () => {
    beforeEach(() => {
        MockWebSocket.instances = [];
        vi.stubGlobal("WebSocket", MockWebSocket);
        vi.stubGlobal(
            "fetch",
            vi.fn(async () => ({
                ok: true,
                json: async () => ({ status: "ok" }),
            }))
        );
    });

    afterEach(() => {
        cleanup();
        vi.unstubAllGlobals();
        vi.restoreAllMocks();
    });

    it("logs in via test button, connects WebSocket for user_id, and posts task to /api/tasks", async () => {
        render(<App />);

        expect(screen.getByText(/Войди через Telegram/i)).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: /Войти как тестовый юзер/i }));

        expect(await screen.findByText(/ID: 10001/i)).toBeInTheDocument();

        await waitFor(() => {
            expect(MockWebSocket.instances).toHaveLength(1);
        });
        expect(MockWebSocket.instances[0].url).toContain("/ws/10001");

        const input = screen.getByPlaceholderText(/Напиши сообщение/i);
        fireEvent.change(input, { target: { value: "привет агент" } });
        fireEvent.click(screen.getByRole("button", { name: /Отправить/i }));

        expect(input.value).toBe("");
        expect(screen.getByText(/\[web \/ user_message\]/i)).toBeInTheDocument();
        expect(screen.getByText(/привет агент/i)).toBeInTheDocument();

        await waitFor(() => {
            expect(fetch).toHaveBeenCalledWith("/api/tasks", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ user_id: 10001, text: "привет агент" }),
            });
        });
    });

    it("renders answer, reminder, and error WebSocket messages and ignores malformed frames", async () => {
        render(<App />);
        fireEvent.click(screen.getByRole("button", { name: /Войти как тестовый юзер/i }));

        await waitFor(() => {
            expect(MockWebSocket.instances).toHaveLength(1);
        });

        const ws = MockWebSocket.instances[0];
        ws.emitMessage("{not-valid-json");
        ws.emitMessage({ origin: "agent", type: "answer", text: "Готово!" });
        ws.emitMessage({ origin: "scheduler", type: "reminder", text: "Пора на созвон" });
        ws.emitMessage({ origin: "agent", type: "error", text: "Сбой модели" });

        expect(await screen.findByText(/Готово!/i)).toBeInTheDocument();
        expect(screen.getByText(/Пора на созвон/i)).toBeInTheDocument();
        expect(screen.getByText(/Сбой модели/i)).toBeInTheDocument();
        expect(screen.getByText(/\[agent \/ answer\]/i)).toBeInTheDocument();
        expect(screen.getByText(/\[scheduler \/ reminder\]/i)).toBeInTheDocument();
        expect(screen.getByText(/\[agent \/ error\]/i)).toBeInTheDocument();
    });
});