"""Contract tests for the per-device runtime projection.

These cover the ownership guarantee directly rather than through the desktop
window: every device event lands in the projection, whether or not the device
is the one on screen.
"""

from dataclasses import dataclass, replace
from datetime import datetime

import pytest

from all_protocol.application.contracts import (
    Command,
    ConnectionState,
    DeviceEvent,
    JournalEntry,
    Point,
    ReadUpdate,
    SessionState,
    SubscriptionHealth,
    TableReadUpdate,
)
from all_protocol.application.projection import RuntimeProjection


@dataclass(frozen=True)
class FakeTarget:
    label: str


def command(label="holding:0") -> Command:
    return Command(FakeTarget(label))


def entry(operation="读取", *, error=None, detail="", outcome="成功") -> JournalEntry:
    return JournalEntry(
        request_id=1,
        time=datetime(2026, 12, 1, 12, 0, 0),
        operation=operation,
        target="holding:0",
        function="ReadHoldingRegisters",
        elapsed_ms=3,
        outcome=outcome,
        error=error,
        detail=detail,
    )


def event(device_id, payload, *, generation=1, runtime_id="run-1", config=None) -> DeviceEvent:
    return DeviceEvent(device_id, "session-1", generation, runtime_id, payload, config)


def read_update(label="holding:0", value=7, *, generation=1) -> ReadUpdate:
    return ReadUpdate(command(label), entry(), (Point("0", "p", value),), generation)


def online(endpoint="127.0.0.1:502", *, generation=1, polling=False) -> SessionState:
    return SessionState(
        connection=ConnectionState.ONLINE,
        endpoint=endpoint,
        generation=generation,
        polling=polling,
        device_id="mb",
    )


def test_state_is_recorded_for_background_devices_too():
    projection = RuntimeProjection()

    outcome = projection.apply(
        event("bg", online("10.0.0.2:502")), bound_device_id="fg", tables=()
    )

    assert outcome.accepted
    assert not outcome.bound
    assert outcome.state_changed
    assert projection.connection("bg") == ConnectionState.ONLINE
    assert projection.state("bg").endpoint == "10.0.0.2:502"


def test_bound_and_background_devices_follow_one_path():
    """The old split gave the on-screen device a separate code path; both must
    now be recorded identically, with only the ``bound`` flag differing."""
    projection = RuntimeProjection()
    update = read_update(value=42)

    bound = projection.apply(event("fg", update), bound_device_id="fg", tables=())
    background = projection.apply(event("bg", update), bound_device_id="fg", tables=())

    assert bound.accepted and bound.bound
    assert background.accepted and not background.bound
    assert projection.last_read("fg") == projection.last_read("bg") == update
    assert projection.quick_values("fg") == projection.quick_values("bg")


def test_retired_runtime_events_are_dropped():
    projection = RuntimeProjection()
    projection.apply(event("mb", online()), bound_device_id=None, tables=())
    assert projection.tokens()["mb"] == "run-1"

    projection.retire("mb")
    assert "run-1" in projection.retired()

    stale = projection.apply(
        event("mb", online("10.0.0.9:502"), generation=2), bound_device_id=None, tables=()
    )
    assert not stale.accepted
    assert projection.state("mb").endpoint == "127.0.0.1:502"


def test_a_different_runtime_id_is_dropped_until_the_old_one_is_retired():
    projection = RuntimeProjection()
    projection.apply(event("mb", online(), runtime_id="run-1"), bound_device_id=None, tables=())

    # A runtime id is fixed for the lifetime of one registration, so anything
    # else is a late event from a session that is already gone.
    assert not projection.apply(
        event("mb", online("1.1.1.1:1"), runtime_id="run-0"), bound_device_id=None, tables=()
    ).accepted
    assert projection.state("mb").endpoint == "127.0.0.1:502"

    # Only retiring the old runtime lets a replacement be adopted.
    projection.retire("mb")
    assert projection.apply(
        event("mb", online("1.1.1.1:1"), runtime_id="run-2"), bound_device_id=None, tables=()
    ).accepted
    assert projection.tokens()["mb"] == "run-2"


def test_stale_generation_is_dropped_but_journal_entries_still_append():
    projection = RuntimeProjection()
    projection.apply(event("mb", online(generation=5)), bound_device_id=None, tables=())

    assert not projection.apply(
        event("mb", online("9.9.9.9:9", generation=4), generation=4),
        bound_device_id=None,
        tables=(),
    ).accepted
    assert projection.state("mb").generation == 5

    stale_journal = projection.apply(
        event("mb", entry(error="timeout", detail="超时"), generation=4), bound_device_id=None, tables=()
    )
    assert stale_journal.accepted
    assert projection.error("mb") == ""


def test_error_is_sticky_until_a_clearing_operation_succeeds():
    projection = RuntimeProjection()

    projection.apply(
        event("mb", entry(error="timeout", detail="响应超时")), bound_device_id=None, tables=()
    )
    assert projection.error("mb") == "响应超时"

    # Operations outside the clearing set leave the sticky error alone.
    projection.apply(
        event("mb", entry(operation="订阅", detail="")), bound_device_id=None, tables=()
    )
    assert projection.error("mb") == "响应超时"

    projection.apply(event("mb", entry(operation="读取", detail="")), bound_device_id=None, tables=())
    assert projection.error("mb") == ""


def test_optimistic_update_is_visible_to_readers_and_keeps_identity():
    projection = RuntimeProjection()
    projection.apply(event("mb", online()), bound_device_id="mb", tables=())

    projection.update_state("mb", connection=ConnectionState.CLOSING, busy=True)

    state = projection.state("mb")
    assert state.connection == ConnectionState.CLOSING
    assert state.busy
    assert state.endpoint == "127.0.0.1:502"


def test_sample_store_resyncs_only_when_the_table_tuple_identity_changes():
    projection = RuntimeProjection()
    tables = (FakeTable("t1", "mb"),)

    store = projection.samples_for("mb", tables)
    assert projection.samples_for("mb", tables) is store
    assert ("t1", "p1") in store.samples

    # A new tuple with identical contents must trigger a resync; identity is
    # what the old window compared, and it stays the cheap check here.
    resynced = projection.samples_for("mb", (FakeTable("t1", "mb"),))
    assert resynced is store


@dataclass(frozen=True)
class FakePoint:
    id: str
    target: FakeTarget = FakeTarget("holding:0")


@dataclass(frozen=True)
class FakeTable:
    id: str
    device_id: str
    points: tuple = (FakePoint("p1"),)
    stale_after_ms: int = 5000


def test_table_read_for_a_background_device_updates_its_store():
    projection = RuntimeProjection()
    tables = (FakeTable("t1", "mb"),)
    projection.apply(event("mb", online()), bound_device_id="other", tables=tables)

    update = read_update(value=235)
    projection.apply(
        event("mb", TableReadUpdate("t1", "p1", update)),
        bound_device_id="other",
        tables=tables,
    )

    sample = projection.stores()["mb"].samples["t1", "p1"]
    assert sample.raw_value == 235


def test_forget_drops_state_samples_and_tokens():
    projection = RuntimeProjection()
    projection.apply(event("mb", online()), bound_device_id=None, tables=())
    projection.samples_for("mb", (FakeTable("t1", "mb"),))

    projection.forget("mb")

    assert not projection.has("mb")
    assert "mb" not in projection.states()
    assert "mb" not in projection.stores()
    assert "mb" not in projection.tokens()
    assert "run-1" in projection.retired()


def test_health_updates_apply_regardless_of_binding():
    projection = RuntimeProjection()
    tables = (FakeTable("t1", "mb"),)
    projection.apply(event("mb", online()), bound_device_id="mb", tables=tables)
    # The bound device's store generation is still advanced by the point-table
    # pane, which consumes the dirty-key set. Emulate that here; see the
    # TODO(kernel) note in the projection module.
    projection.samples_for("mb", tables).set_generation(1)

    projection.apply(
        event(
            "mb",
            SubscriptionHealth("t1", 1, True, None, None, max_silence_ms=1500),
        ),
        bound_device_id="mb",
        tables=tables,
    )

    assert "t1" in projection.stores()["mb"].subscription_health
