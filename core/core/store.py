class Store:
    def __init__(self):
        self._done: set[str] = set()
        self._locked: set[int] = set()

    def is_done(self, task_id: str) -> bool:
        return task_id in self._done

    def mark_done(self, task_id: str) -> None:
        self._done.add(task_id)

    def acquire(self, user_id: int) -> bool:
        if user_id in self._locked:
            return False
        self._locked.add(user_id)
        return True

    def release(self, user_id: int) -> None:
        self._locked.discard(user_id)
