import json
from datetime import UTC, datetime

import pytest

from core.models import Reply, Task

TASK = {
    "v": 1,
    "task_id": "7b0c1f2e-4a53-4d1e-9a7e-1c2d3e4f5a6b",
    "user_id": 123,
    "source": "telegram",
    "text": "привет",
    "created_at": "2026-12-02T12:00:00Z",
}


def test_task_from_json():
    task = Task.from_json(json.dumps(TASK))
    assert task.task_id == TASK["task_id"]
    assert task.user_id == 123
    assert task.source == "telegram"
    assert task.text == "привет"
    assert task.created_at == datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "field", ["task_id", "user_id", "source", "text", "created_at"]
)
def test_task_missing_field(field):
    broken = dict(TASK)
    del broken[field]
    with pytest.raises(ValueError, match=field):
        Task.from_json(json.dumps(broken))


def test_task_wrong_version():
    broken = dict(TASK, v=2)
    with pytest.raises(ValueError, match="version"):
        Task.from_json(json.dumps(broken))


def test_task_unknown_source():
    broken = dict(TASK, source="sms")
    with pytest.raises(ValueError, match="source"):
        Task.from_json(json.dumps(broken))


def test_reply_answer_roundtrip():
    task = Task.from_json(json.dumps(TASK))
    reply = Reply.answer(task, "привет-ответ")

    data = json.loads(reply.to_json())
    assert data["v"] == 1
    assert data["task_id"] == task.task_id
    assert data["user_id"] == 123
    assert data["origin"] == "telegram"
    assert data["type"] == "answer"
    assert data["text"] == "привет-ответ"
    assert data["created_at"].endswith("Z")
    assert data["reply_id"]


def test_reply_error_and_reminder():
    task = Task.from_json(json.dumps(TASK))
    error = Reply.error(task, "упало")
    assert error.type == "error"
    assert error.origin == "telegram"

    reminder = Reply.reminder(123, "пора работать")
    assert reminder.type == "reminder"
    assert reminder.origin == "scheduler"
    assert reminder.task_id is None


def test_reply_rejects_unknown_type():
    task = Task.from_json(json.dumps(TASK))
    reply = Reply.answer(task, "x")
    with pytest.raises(ValueError, match="type"):
        Reply(
            reply_id=reply.reply_id,
            task_id=task.task_id,
            user_id=123,
            origin="telegram",
            type="mystery",
            text="x",
            created_at=reply.created_at,
        )


def test_task_rejects_non_object_and_bad_types():
    with pytest.raises(TypeError, match="object"):
        Task.from_json("[]")
    with pytest.raises(ValueError, match="empty"):
        Task.from_json(json.dumps(dict(TASK, text="")))
    with pytest.raises(TypeError, match="user_id"):
        Task.from_json(json.dumps(dict(TASK, user_id=True)))
    with pytest.raises(TypeError, match="user_id"):
        Task.from_json(json.dumps(dict(TASK, user_id="123")))
    with pytest.raises(TypeError, match="created_at"):
        Task.from_json(json.dumps(dict(TASK, created_at=12345)))


def test_reply_rejects_unknown_origin():
    task = Task.from_json(json.dumps(TASK))
    reply = Reply.answer(task, "x")
    with pytest.raises(ValueError, match="origin"):
        Reply(
            reply_id=reply.reply_id,
            task_id=task.task_id,
            user_id=123,
            origin="discord",
            type="answer",
            text="x",
            created_at=reply.created_at,
        )
