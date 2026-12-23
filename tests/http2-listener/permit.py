"""The /permit handler echoes the request body or reports a busy limiter."""
import time


def recovered(status, body, deadline, payload=b''):
    assert time.monotonic() < deadline, 'permit recovery deadline expired'
    if status == '429':
        assert body == b'busy', body
        return False
    assert status == '200' and body == b'42|h2|' + payload, (status, body)
    return True
