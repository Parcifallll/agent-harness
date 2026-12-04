import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from . import CONTRACT_VERSION

SOURCES = ("telegram", "web")
ORIGINS = ("telegram", "web", "scheduler")
REPLY_TYPES = ("answer", "user_message", "reminder", "error")


def _now() -> datetime:
    return datetime.now(UTC)


def _utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class Task:
    task_id: str
    user_id: int
    source: str
    text: str
    created_at: datetime

    @classmethod
    def from_json(cls, raw: bytes | str) -> "Task":
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError("task payload must be a json object")
        if data.get("v") != CONTRACT_VERSION:
            raise ValueError(f"unsupported contract version: {data.get('v')}")
        for field in ("task_id", "user_id", "source", "text", "created_at"):
            if field not in data:
                raise ValueError(f"task is missing field {field}")
        if data["source"] not in SOURCES:
            raise ValueError(f"unknown source: {data['source']}")
        if not isinstance(data["text"], str) or not data["text"]:
            raise ValueError("task text is empty")
        raw_user_id = data["user_id"]
        if isinstance(raw_user_id, bool) or not isinstance(raw_user_id, int):
            raise TypeError("task user_id must be an integer")
        if not isinstance(data["task_id"], str) or not data["task_id"]:
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(data["created_at"], str):
            raise TypeError("task created_at must be an ISO string")
        return cls(
            task_id=data["task_id"],
            user_id=raw_user_id,
            source=data["source"],
            text=data["text"],
            created_at=datetime.fromisoformat(data["created_at"]),
        )


@dataclass(frozen=True, slots=True)
class Reply:
    reply_id: str
    task_id: str | None
    user_id: int
    origin: str
    type: str
    text: str
    created_at: datetime

    def __post_init__(self):
        if self.origin not in ORIGINS:
            raise ValueError(f"unknown origin: {self.origin}")
        if self.type not in REPLY_TYPES:
            raise ValueError(f"unknown reply type: {self.type}")

    def to_json(self) -> str:
        return json.dumps(
            {
                "v": CONTRACT_VERSION,
                "reply_id": self.reply_id,
                "task_id": self.task_id,
                "user_id": self.user_id,
                "origin": self.origin,
                "type": self.type,
                "text": self.text,
                "created_at": _utc(self.created_at),
            },
            ensure_ascii=False,
        )

    @classmethod
    def answer(cls, task: Task, text: str) -> "Reply":
        return cls(
            reply_id=str(uuid.uuid4()),
            task_id=task.task_id,
            user_id=task.user_id,
            origin=task.source,
            type="answer",
            text=text,
            created_at=_now(),
        )

    @classmethod
    def error(cls, task: Task, text: str) -> "Reply":
        return cls(
            reply_id=str(uuid.uuid4()),
            task_id=task.task_id,
            user_id=task.user_id,
            origin=task.source,
            type="error",
            text=text,
            created_at=_now(),
        )

    @classmethod
    def reminder(cls, user_id: int, text: str) -> "Reply":
        return cls(
            reply_id=str(uuid.uuid4()),
            task_id=None,
            user_id=user_id,
            origin="scheduler",
            type="reminder",
            text=text,
            created_at=_now(),
        )
