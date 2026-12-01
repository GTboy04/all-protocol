"""IoBridge submit contract: a handle, or an explicit drop - never silence."""

from all_protocol.ui.io_bridge import IoBridge


async def answer(value):
    return value * 2


def test_submit_returns_a_handle_that_carries_the_result():
    bridge = IoBridge()
    try:
        future = bridge.submit(answer(21))

        assert future is not None
        assert future.result(timeout=5) == 42
        assert bridge.submitted_operations == 1
        assert bridge.dropped_operations == 0
    finally:
        bridge.join()


def test_work_submitted_after_shutdown_is_reported_not_swallowed():
    bridge = IoBridge()
    bridge.join()

    assert bridge.submit(answer(1)) is None
    assert bridge.dropped_operations == 1
    assert bridge.submitted_operations == 0
