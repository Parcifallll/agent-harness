import json
import logging
import math
import re
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import asyncpg
import redis.asyncio as aioredis

log = logging.getLogger("memory")

DEFAULT_MAX_DONE = 10_000
DEFAULT_CACHE_TTL = 3600
_WORD_RE = re.compile(r"\w+", re.UNICODE)

SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS processed_tasks (
    task_id TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS messages (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    task_id TEXT,
    source TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tokens INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_messages_user_id ON messages (user_id, id);

CREATE TABLE IF NOT EXISTS context_summaries (
    user_id BIGINT PRIMARY KEY,
    summary TEXT NOT NULL,
    covered_until_id BIGINT NOT NULL,
    tokens INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS memory_entries (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    content TEXT NOT NULL,
    embedding vector,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_memory_entries_user ON memory_entries (user_id, id DESC);
"""


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 2) // 3)


def _format_pgvector(vector: Sequence[float]) -> str:
    values: list[str] = []
    for item in vector:
        num = float(item)
        if not math.isfinite(num):
            raise ValueError("embedding vector contains non-finite value")
        values.append(f"{num:.6f}")
    return "[" + ",".join(values) + "]"


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _keyword_score(query: str, text: str) -> float:
    q_words = set(_WORD_RE.findall(query.lower()))
    if not q_words:
        return 0.0
    t_lower = text.lower()
    t_words = set(_WORD_RE.findall(t_lower))
    overlap = len(q_words & t_words) / len(q_words)
    if query.lower().strip() in t_lower:
        overlap = max(overlap, 0.8)
    return overlap


@dataclass(frozen=True, slots=True)
class ChatMessage:
    id: int
    user_id: int
    role: str
    content: str
    source: str = "telegram"
    task_id: str | None = None
    tokens: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "role": self.role,
            "content": self.content,
            "source": self.source,
            "task_id": self.task_id,
            "tokens": self.tokens,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ChatMessage":
        return cls(
            id=int(data["id"]),
            user_id=int(data["user_id"]),
            role=str(data["role"]),
            content=str(data["content"]),
            source=str(data.get("source", "telegram")),
            task_id=data.get("task_id"),
            tokens=int(data.get("tokens", 0)),
        )


@dataclass(frozen=True, slots=True)
class ContextSummary:
    user_id: int
    summary: str
    covered_until_id: int
    tokens: int = 0

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "summary": self.summary,
            "covered_until_id": self.covered_until_id,
            "tokens": self.tokens,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ContextSummary":
        return cls(
            user_id=int(data["user_id"]),
            summary=str(data["summary"]),
            covered_until_id=int(data["covered_until_id"]),
            tokens=int(data.get("tokens", 0)),
        )


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    id: int
    user_id: int
    content: str
    score: float = 0.0


@dataclass(frozen=True, slots=True)
class UserContext:
    summary: ContextSummary | None
    messages: tuple[ChatMessage, ...]

    def to_json(self) -> str:
        return json.dumps(
            {
                "summary": self.summary.to_dict() if self.summary is not None else None,
                "messages": [msg.to_dict() for msg in self.messages],
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> "UserContext":
        data = json.loads(raw)
        raw_summary = data.get("summary")
        summary = ContextSummary.from_dict(raw_summary) if raw_summary is not None else None
        messages = tuple(ChatMessage.from_dict(item) for item in data.get("messages", []))
        return cls(summary=summary, messages=messages)


class MemoryRepository(Protocol):
    async def init(self) -> None: ...

    async def close(self) -> None: ...

    async def is_task_done(self, task_id: str) -> bool: ...

    async def mark_task_done(self, task_id: str, user_id: int) -> None: ...

    async def append_message(
        self,
        user_id: int,
        role: str,
        content: str,
        source: str = "telegram",
        task_id: str | None = None,
        tokens: int | None = None,
    ) -> ChatMessage: ...

    async def get_recent_messages(
        self, user_id: int, after_id: int = 0, limit: int = 100
    ) -> list[ChatMessage]: ...

    async def get_summary(self, user_id: int) -> ContextSummary | None: ...

    async def save_summary(
        self,
        user_id: int,
        summary: str,
        covered_until_id: int,
        tokens: int | None = None,
    ) -> ContextSummary: ...

    async def save_memory(
        self,
        user_id: int,
        content: str,
        embedding: Sequence[float] | None = None,
    ) -> MemoryEntry: ...

    async def search_memory(
        self,
        user_id: int,
        query: str,
        query_embedding: Sequence[float] | None = None,
        limit: int = 5,
    ) -> list[MemoryEntry]: ...


class InMemoryRepository:
    def __init__(self, max_done: int = DEFAULT_MAX_DONE):
        self._max_done = max(1, max_done)
        self._done: OrderedDict[str, None] = OrderedDict()
        self._msg_seq = 0
        self._mem_seq = 0
        self._messages: dict[int, list[ChatMessage]] = {}
        self._summaries: dict[int, ContextSummary] = {}
        self._memories: dict[int, list[tuple[MemoryEntry, tuple[float, ...] | None]]] = {}

    async def init(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def is_task_done(self, task_id: str) -> bool:
        return task_id in self._done

    async def mark_task_done(self, task_id: str, user_id: int) -> None:
        if task_id in self._done:
            self._done.move_to_end(task_id)
            return
        self._done[task_id] = None
        while len(self._done) > self._max_done:
            self._done.popitem(last=False)

    async def append_message(
        self,
        user_id: int,
        role: str,
        content: str,
        source: str = "telegram",
        task_id: str | None = None,
        tokens: int | None = None,
    ) -> ChatMessage:
        self._msg_seq += 1
        msg = ChatMessage(
            id=self._msg_seq,
            user_id=user_id,
            role=role,
            content=content,
            source=source,
            task_id=task_id,
            tokens=estimate_tokens(content) if tokens is None else int(tokens),
        )
        self._messages.setdefault(user_id, []).append(msg)
        return msg

    async def get_recent_messages(
        self, user_id: int, after_id: int = 0, limit: int = 100
    ) -> list[ChatMessage]:
        items = [m for m in self._messages.get(user_id, []) if m.id > after_id]
        if len(items) > limit:
            items = items[-limit:]
        return items

    async def get_summary(self, user_id: int) -> ContextSummary | None:
        return self._summaries.get(user_id)

    async def save_summary(
        self,
        user_id: int,
        summary: str,
        covered_until_id: int,
        tokens: int | None = None,
    ) -> ContextSummary:
        record = ContextSummary(
            user_id=user_id,
            summary=summary,
            covered_until_id=covered_until_id,
            tokens=estimate_tokens(summary) if tokens is None else int(tokens),
        )
        self._summaries[user_id] = record
        return record

    async def save_memory(
        self,
        user_id: int,
        content: str,
        embedding: Sequence[float] | None = None,
    ) -> MemoryEntry:
        self._mem_seq += 1
        entry = MemoryEntry(id=self._mem_seq, user_id=user_id, content=content)
        vec = tuple(float(v) for v in embedding) if embedding is not None else None
        self._memories.setdefault(user_id, []).append((entry, vec))
        return entry

    async def search_memory(
        self,
        user_id: int,
        query: str,
        query_embedding: Sequence[float] | None = None,
        limit: int = 5,
    ) -> list[MemoryEntry]:
        records = self._memories.get(user_id, [])
        if not records or limit <= 0:
            return []

        scored: list[MemoryEntry] = []
        if query_embedding is not None:
            for entry, vec in records:
                if vec is not None:
                    score = _cosine_similarity(query_embedding, vec)
                    if score > 0.0:
                        scored.append(
                            MemoryEntry(
                                id=entry.id,
                                user_id=entry.user_id,
                                content=entry.content,
                                score=score,
                            )
                        )
        if not scored:
            for entry, _ in records:
                score = _keyword_score(query, entry.content)
                if score > 0.0:
                    scored.append(
                        MemoryEntry(
                            id=entry.id,
                            user_id=entry.user_id,
                            content=entry.content,
                            score=score,
                        )
                    )
        scored.sort(key=lambda item: (item.score, item.id), reverse=True)
        return scored[:limit]


class PostgresRepository:
    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10):
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None

    async def init(self) -> None:
        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=self._min_size,
            max_size=self._max_size,
        )
        async with self._pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def is_task_done(self, task_id: str) -> bool:
        row = await self._pool.fetchrow(
            "SELECT 1 FROM processed_tasks WHERE task_id = $1", task_id
        )
        return row is not None

    async def mark_task_done(self, task_id: str, user_id: int) -> None:
        await self._pool.execute(
            "INSERT INTO processed_tasks (task_id, user_id) VALUES ($1, $2) "
            "ON CONFLICT (task_id) DO NOTHING",
            task_id,
            user_id,
        )

    async def append_message(
        self,
        user_id: int,
        role: str,
        content: str,
        source: str = "telegram",
        task_id: str | None = None,
        tokens: int | None = None,
    ) -> ChatMessage:
        tok = estimate_tokens(content) if tokens is None else int(tokens)
        row = await self._pool.fetchrow(
            "INSERT INTO messages (user_id, task_id, source, role, content, tokens) "
            "VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            user_id,
            task_id,
            source,
            role,
            content,
            tok,
        )
        return ChatMessage(
            id=int(row["id"]),
            user_id=user_id,
            role=role,
            content=content,
            source=source,
            task_id=task_id,
            tokens=tok,
        )

    async def get_recent_messages(
        self, user_id: int, after_id: int = 0, limit: int = 100
    ) -> list[ChatMessage]:
        rows = await self._pool.fetch(
            "SELECT id, user_id, task_id, source, role, content, tokens "
            "FROM messages WHERE user_id = $1 AND id > $2 "
            "ORDER BY id DESC LIMIT $3",
            user_id,
            after_id,
            limit,
        )
        return [
            ChatMessage(
                id=int(r["id"]),
                user_id=int(r["user_id"]),
                task_id=r["task_id"],
                source=str(r["source"]),
                role=str(r["role"]),
                content=str(r["content"]),
                tokens=int(r["tokens"]),
            )
            for r in reversed(rows)
        ]

    async def get_summary(self, user_id: int) -> ContextSummary | None:
        row = await self._pool.fetchrow(
            "SELECT user_id, summary, covered_until_id, tokens "
            "FROM context_summaries WHERE user_id = $1",
            user_id,
        )
        if row is None:
            return None
        return ContextSummary(
            user_id=int(row["user_id"]),
            summary=str(row["summary"]),
            covered_until_id=int(row["covered_until_id"]),
            tokens=int(row["tokens"]),
        )

    async def save_summary(
        self,
        user_id: int,
        summary: str,
        covered_until_id: int,
        tokens: int | None = None,
    ) -> ContextSummary:
        tok = estimate_tokens(summary) if tokens is None else int(tokens)
        await self._pool.execute(
            "INSERT INTO context_summaries (user_id, summary, covered_until_id, tokens, updated_at) "
            "VALUES ($1, $2, $3, $4, NOW()) "
            "ON CONFLICT (user_id) DO UPDATE SET "
            "summary = EXCLUDED.summary, "
            "covered_until_id = EXCLUDED.covered_until_id, "
            "tokens = EXCLUDED.tokens, "
            "updated_at = NOW()",
            user_id,
            summary,
            covered_until_id,
            tok,
        )
        return ContextSummary(
            user_id=user_id,
            summary=summary,
            covered_until_id=covered_until_id,
            tokens=tok,
        )

    async def save_memory(
        self,
        user_id: int,
        content: str,
        embedding: Sequence[float] | None = None,
    ) -> MemoryEntry:
        if embedding is not None:
            vec_literal = _format_pgvector(embedding)
            row = await self._pool.fetchrow(
                "INSERT INTO memory_entries (user_id, content, embedding) "
                "VALUES ($1, $2, $3::vector) RETURNING id",
                user_id,
                content,
                vec_literal,
            )
        else:
            row = await self._pool.fetchrow(
                "INSERT INTO memory_entries (user_id, content) VALUES ($1, $2) RETURNING id",
                user_id,
                content,
            )
        return MemoryEntry(id=int(row["id"]), user_id=user_id, content=content)

    async def search_memory(
        self,
        user_id: int,
        query: str,
        query_embedding: Sequence[float] | None = None,
        limit: int = 5,
    ) -> list[MemoryEntry]:
        if limit <= 0:
            return []
        rows = []
        if query_embedding is not None:
            vec_literal = _format_pgvector(query_embedding)
            rows = await self._pool.fetch(
                "SELECT id, user_id, content, 1 - (embedding <=> $2::vector) AS score "
                "FROM memory_entries "
                "WHERE user_id = $1 AND embedding IS NOT NULL "
                "ORDER BY embedding <=> $2::vector LIMIT $3",
                user_id,
                vec_literal,
                limit,
            )
        if not rows and query.strip():
            rows = await self._pool.fetch(
                "SELECT id, user_id, content, "
                "ts_rank(to_tsvector('simple', content), plainto_tsquery('simple', $2)) AS score "
                "FROM memory_entries "
                "WHERE user_id = $1 AND ("
                "to_tsvector('simple', content) @@ plainto_tsquery('simple', $2) "
                "OR content ILIKE '%' || $2 || '%'"
                ") ORDER BY score DESC, id DESC LIMIT $3",
                user_id,
                query.strip(),
                limit,
            )
        return [
            MemoryEntry(
                id=int(r["id"]),
                user_id=int(r["user_id"]),
                content=str(r["content"]),
                score=float(r["score"] or 0.0),
            )
            for r in rows
        ]


class ContextCache(Protocol):
    async def get(self, user_id: int) -> UserContext | None: ...

    async def set(self, user_id: int, context: UserContext) -> None: ...

    async def invalidate(self, user_id: int) -> None: ...

    async def close(self) -> None: ...


class NoopContextCache:
    async def get(self, user_id: int) -> UserContext | None:
        return None

    async def set(self, user_id: int, context: UserContext) -> None:
        return None

    async def invalidate(self, user_id: int) -> None:
        return None

    async def close(self) -> None:
        return None


class RedisContextCache:
    def __init__(
        self,
        url: str,
        ttl_seconds: int = DEFAULT_CACHE_TTL,
        client: aioredis.Redis | None = None,
    ):
        self._ttl = max(30, ttl_seconds)
        self._client = client if client is not None else aioredis.from_url(url, decode_responses=True)

    @staticmethod
    def key(user_id: int) -> str:
        return f"ctx:user:{user_id}"

    async def get(self, user_id: int) -> UserContext | None:
        try:
            raw = await self._client.get(self.key(user_id))
            if not raw:
                return None
            return UserContext.from_json(raw)
        except (aioredis.RedisError, OSError, ValueError, KeyError, TypeError) as error:
            log.warning("redis context cache get failed for user %d: %s", user_id, error)
            return None

    async def set(self, user_id: int, context: UserContext) -> None:
        try:
            await self._client.set(self.key(user_id), context.to_json(), ex=self._ttl)
        except (aioredis.RedisError, OSError) as error:
            log.warning("redis context cache set failed for user %d: %s", user_id, error)

    async def invalidate(self, user_id: int) -> None:
        try:
            await self._client.delete(self.key(user_id))
        except (aioredis.RedisError, OSError) as error:
            log.warning("redis context cache delete failed for user %d: %s", user_id, error)

    async def close(self) -> None:
        await self._client.aclose()
