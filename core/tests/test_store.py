from core.store import Store


def test_mark_done_dedups():
    store = Store()
    assert not store.is_done("task-1")
    store.mark_done("task-1")
    assert store.is_done("task-1")
    assert not store.is_done("task-2")


def test_lock_is_per_user():
    store = Store()
    assert store.acquire(1)
    assert not store.acquire(1)
    assert store.acquire(2)


def test_release_allows_reacquire():
    store = Store()
    store.acquire(1)
    store.release(1)
    assert store.acquire(1)


def test_release_unknown_user_is_noop():
    store = Store()
    store.release(42)
    assert store.acquire(42)
