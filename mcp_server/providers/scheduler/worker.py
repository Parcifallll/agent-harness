import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from croniter import croniter

from telemetry import tracer

from .publisher import ReminderPublisher
from .store import Reminder, ReminderStore

logger = logging.getLogger("scheduler.worker")

DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_BATCH_SIZE = 20


def compute_next_cron_fire(cron_expr: str, tz_name: str, *, after: datetime) -> datetime:
    tz = ZoneInfo(tz_name)
    local_after = after.astimezone(tz)
    next_local = croniter(cron_expr, local_after).get_next(datetime)
    if next_local.tzinfo is None:
        next_local = next_local.replace(tzinfo=tz)
    return next_local.astimezone(UTC)


class SchedulerWorker:
    def __init__(
        self,
        store: ReminderStore,
        publisher: ReminderPublisher,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        batch_size: int = DEFAULT_BATCH_SIZE,
        now_fn: Callable[[], datetime] | None = None,
    ):
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        self._store = store
        self._publisher = publisher
        self._poll_interval = poll_interval
        self._batch_size = batch_size
        self._now = now_fn or (lambda: datetime.now(UTC))

    async def tick(self) -> int:
        processed = 0
        for _ in range(self._batch_size):
            now = self._now().astimezone(UTC)

            async def on_due(reminder: Reminder, fired_at: datetime = now) -> datetime | None:
                with tracer.start_as_current_span(
                    "reminder.fire",
                    attributes={
                        "reminder_id": reminder.reminder_id,
                        "telegram.user_id": reminder.user_id,
                        "reminder.recurring": reminder.cron_expr is not None,
                    },
                ):
                    reply_id = await self._publisher.publish_reminder(
                        reminder, fired_at=fired_at
                    )
                logger.info(
                    "reminder dispatched reminder_id=%s reply_id=%s user_id=%d recurring=%s",
                    reminder.reminder_id,
                    reply_id,
                    reminder.user_id,
                    reminder.cron_expr is not None,
                )
                if reminder.cron_expr is None:
                    return None
                return compute_next_cron_fire(
                    reminder.cron_expr, reminder.timezone, after=fired_at
                )

            handled = await self._store.process_due_reminder(now, on_due)
            if not handled:
                break
            processed += 1
        return processed

    async def run_forever(self) -> None:
        logger.info("scheduler worker started poll_interval=%.1fs", self._poll_interval)
        while True:
            try:
                processed = await self.tick()
            except asyncio.CancelledError:
                logger.info("scheduler worker stopped")
                raise
            except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                logger.warning("scheduler tick failed (%s)", type(exc).__name__)
                processed = 0

            if processed < self._batch_size:
                await asyncio.sleep(self._poll_interval)
            else:
                await asyncio.sleep(0)
