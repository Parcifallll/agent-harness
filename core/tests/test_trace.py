from core.trace import TRACEPARENT_RE, child_traceparent


def test_child_keeps_trace_id():
    parent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    child = child_traceparent(parent)

    assert TRACEPARENT_RE.match(child)
    assert child.split("-")[1] == parent.split("-")[1]
    assert child.split("-")[2] != parent.split("-")[2]


def test_child_of_invalid_parent_starts_new_trace():
    child = child_traceparent("not-a-traceparent")
    other = child_traceparent(None)

    assert TRACEPARENT_RE.match(child)
    assert TRACEPARENT_RE.match(other)
    assert child.split("-")[1] != other.split("-")[1]


def test_child_accepts_bytes_header():
    parent = b"00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    child = child_traceparent(parent)
    assert TRACEPARENT_RE.match(child)
    assert child.split("-")[1] == "0af7651916cd43dd8448eb211c80319c"
