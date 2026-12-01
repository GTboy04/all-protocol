"""Contract tests for the layered operation result.

``Session.execute`` used to return a single bool, so "the device rejected the
write", "the write went through but the read-back disagrees" and "the device
never answered" were indistinguishable to any caller.
"""

from datetime import datetime

from all_protocol.application.contracts import (
    Command,
    ErrorKind,
    JournalEntry,
    OperationResult,
    VerificationResult,
    VerificationStatus,
    WriteResult,
    WriteStatus,
)


class FakeTarget:
    label = "holding:0"


def write(status: WriteStatus) -> WriteResult:
    return WriteResult(status, (1,), FakeTarget())


def verification(status: VerificationStatus) -> VerificationResult:
    return VerificationResult(status, "session-1", 7, (1,), (1,))


def entry(**overrides) -> JournalEntry:
    base = dict(
        request_id=7,
        time=datetime(2026, 12, 1, 12, 0, 0),
        operation="写入",
        target="holding:0",
        function="WriteSingleRegister",
        elapsed_ms=3,
        outcome="成功",
    )
    base.update(overrides)
    return JournalEntry(**base)


def test_the_old_bit_is_preserved_verbatim():
    assert bool(OperationResult.from_entry(entry()))
    assert not bool(OperationResult.from_entry(entry(error=ErrorKind.TIMEOUT)))
    assert bool(OperationResult()) is True


def test_acknowledged_write_with_mismatched_readback_is_still_successful_but_not_verified():
    result = OperationResult.from_entry(
        entry(write=write(WriteStatus.ACKNOWLEDGED), verification=verification(VerificationStatus.MISMATCH))
    )

    assert bool(result)
    assert result.answered is True
    assert result.accepted is True
    assert result.verified is False


def test_rejected_write_is_an_answer_that_was_not_accepted():
    result = OperationResult.from_entry(entry(error=ErrorKind.PROTOCOL, write=write(WriteStatus.REJECTED)))

    assert not bool(result)
    assert result.answered is True
    assert result.accepted is False
    assert result.verified is None


def test_write_never_sent_was_not_answered():
    result = OperationResult.from_entry(entry(error=ErrorKind.DISCONNECTED, write=write(WriteStatus.NOT_SENT)))

    assert result.answered is False
    assert result.accepted is False


def test_a_plain_read_has_no_write_layers():
    result = OperationResult.from_entry(entry(operation="读取", function="ReadHoldingRegisters"))

    assert (result.answered, result.accepted, result.verified) == (None, None, None)


def test_merge_keeps_the_first_failure_and_the_first_evidence():
    ok = OperationResult.from_entry(entry(write=write(WriteStatus.ACKNOWLEDGED)))
    failed = OperationResult.from_entry(
        entry(request_id=8, target="holding:1", error=ErrorKind.TIMEOUT, detail="响应超时")
    )

    merged = ok.merge(failed)

    assert not merged
    assert merged.error is ErrorKind.TIMEOUT
    assert merged.detail == "响应超时"
    assert merged.target == "holding:0"  # first non-empty wins
    assert merged.write is not None  # evidence from the item that carried it


def test_merge_is_false_as_soon_as_one_item_fails():
    first = OperationResult(successful=True)
    second = OperationResult(successful=False)

    assert not first.merge(second)
    assert not second.merge(first)
