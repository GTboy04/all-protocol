"""Per-device runtime state owned by the application layer, not by a window.

Before this module the desktop window kept nine parallel dictionaries keyed by
``device_id`` (state, last read, quick values, sample stores, sample
definitions, error text, connection config, runtime tokens, retired tokens) and
served the *bound* device through a second, separate code path that wrote
straight into widgets.  Any background consumer - trends, recording, automated
cases, fault capture - therefore had to either duplicate those dictionaries or
drive the widgets, which is why none of them could be built.

``RuntimeProjection`` makes one per-device record the single owner.  Every
device event is applied here first, for every device, and the window renders
whatever the projection holds for the device it is currently showing.

Two deliberate asymmetries remain and are marked ``TODO(kernel)``:

* The sample store of the bound device still has its generation advanced by
  :class:`~all_protocol.ui.point_table_pane.PointTablePane`, because that pane
  consumes the returned "dirty keys" set to repaint.  Advancing it here first
  would swallow that signal.  Unifying the two is a follow-up once the pane
  reads from the projection directly.
* ``MainWindow._last_read`` stays a window working copy so that the results
  table keeps showing what it is showing until a matching read arrives; the
  projection holds the authoritative per-device cache that the copy is
  restored from.
"""

from dataclasses import dataclass, field, replace

from .contracts import (
    ConnectionState,
    DeviceEvent,
    JournalEntry,
    Point,
    ReadUpdate,
    SessionState,
    SubscriptionHealth,
    TableReadUpdate,
)
from .sampling import SampleStore

# Operations whose successful completion clears the device's sticky error text.
_CLEARING_OPERATIONS = frozenset({"连接", "读取", "写入", "断开"})


@dataclass(slots=True)
class _DeviceSlot:
    """Everything the workbench knows about one device at runtime."""

    state: SessionState = field(default_factory=SessionState)
    last_read: ReadUpdate | None = None
    quick_values: tuple[Point, ...] = ()
    error: str = ""
    config: object | None = None
    samples: SampleStore = field(default_factory=SampleStore)
    # Identity of the point-table tuple last synced into ``samples``; identity
    # comparison is what keeps ``sync`` off the hot path.
    tables: object | None = None


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """Immutable view of one device slot, safe to hand to any consumer."""

    device_id: str | None
    state: SessionState
    last_read: ReadUpdate | None
    quick_values: tuple[Point, ...]
    error: str
    config: object | None


@dataclass(frozen=True, slots=True)
class ProjectionOutcome:
    """What a caller should do after :meth:`RuntimeProjection.apply`."""

    accepted: bool = False
    """False when the event was stale, belonged to a retired runtime, or was
    otherwise not worth rendering."""

    bound: bool = False
    """True when the event belongs to the device the caller is displaying."""

    state_changed: bool = False
    error_changed: bool = False


class RuntimeProjection:
    """Owns per-device runtime state for one session manager."""

    def __init__(self) -> None:
        self._slots: dict[str | None, _DeviceSlot] = {}
        self._tokens: dict[str, str] = {}
        self._retired: set[str] = set()

    # -- slot access -----------------------------------------------------

    def _slot(self, device_id: str | None) -> _DeviceSlot:
        slot = self._slots.get(device_id)
        if slot is None:
            slot = _DeviceSlot(state=SessionState(device_id=device_id or ""))
            self._slots[device_id] = slot
        return slot

    def has(self, device_id: str | None) -> bool:
        return device_id in self._slots

    def device_ids(self) -> tuple[str, ...]:
        return tuple(key for key in self._slots if key is not None)

    def snapshot(self, device_id: str | None) -> RuntimeSnapshot:
        slot = self._slot(device_id)
        return RuntimeSnapshot(
            device_id=device_id,
            state=slot.state,
            last_read=slot.last_read,
            quick_values=slot.quick_values,
            error=slot.error,
            config=slot.config,
        )

    # -- state -----------------------------------------------------------

    def state(self, device_id: str | None) -> SessionState:
        return self._slot(device_id).state

    def set_state(self, device_id: str | None, state: SessionState) -> SessionState:
        self._slot(device_id).state = state
        return state

    def update_state(self, device_id: str | None, **changes) -> SessionState:
        """Apply an optimistic local change before the session confirms it."""
        slot = self._slot(device_id)
        slot.state = replace(slot.state, **changes)
        return slot.state

    def states(self) -> dict[str, SessionState]:
        return {key: slot.state for key, slot in self._slots.items() if key is not None}

    def connection(self, device_id: str | None) -> ConnectionState:
        return self._slot(device_id).state.connection

    def generation(self, device_id: str | None) -> int:
        return self._slot(device_id).state.generation

    # -- read cache ------------------------------------------------------

    def last_read(self, device_id: str | None) -> ReadUpdate | None:
        return self._slot(device_id).last_read

    def set_last_read(self, device_id: str | None, update: ReadUpdate | None) -> None:
        self._slot(device_id).last_read = update

    def quick_values(self, device_id: str | None) -> tuple[Point, ...]:
        return self._slot(device_id).quick_values

    def set_quick_values(self, device_id: str | None, points: tuple[Point, ...]) -> None:
        self._slot(device_id).quick_values = points

    # -- error and config ------------------------------------------------

    def error(self, device_id: str | None) -> str:
        return self._slot(device_id).error

    def errors(self) -> dict[str, str]:
        return {key: slot.error for key, slot in self._slots.items() if key is not None and slot.error}

    def set_error(self, device_id: str | None, detail: str) -> bool:
        slot = self._slot(device_id)
        if slot.error == detail:
            return False
        slot.error = detail
        return True

    def config(self, device_id: str | None) -> object | None:
        return self._slot(device_id).config

    def configs(self) -> dict[str, object]:
        return {key: slot.config for key, slot in self._slots.items() if key is not None and slot.config is not None}

    def set_config(self, device_id: str | None, config: object | None) -> None:
        self._slot(device_id).config = config

    # -- sample stores ---------------------------------------------------

    def samples_for(self, device_id: str | None, tables) -> SampleStore:
        """Return the device's sample store, resyncing it when point tables change."""
        slot = self._slot(device_id)
        if slot.tables is not tables:
            slot.samples.sync(tuple(table for table in tables if table.device_id == device_id))
            slot.tables = tables
        return slot.samples

    def stores(self) -> dict[str, SampleStore]:
        return {key: slot.samples for key, slot in self._slots.items() if key is not None}

    # -- runtime token gating --------------------------------------------

    def accept(self, device_id: str, runtime_id: str) -> bool:
        """Reject events from a retired or superseded runtime.

        Generation ordering is a separate question and is checked in
        :meth:`apply`, because journal entries deliberately bypass it.
        """
        if runtime_id and runtime_id in self._retired:
            return False
        expected = self._tokens.get(device_id)
        if runtime_id and expected is not None and runtime_id != expected:
            return False
        if runtime_id:
            self._tokens[device_id] = runtime_id
        return True

    def tokens(self) -> dict[str, str]:
        """Current runtime token per device, for diagnostics and tests."""
        return dict(self._tokens)

    def retired(self) -> frozenset[str]:
        """Runtime tokens that must no longer be applied, for diagnostics."""
        return frozenset(self._retired)

    def retire(self, device_id: str | None) -> None:
        """Forget a runtime so its in-flight events stop being applied."""
        token = self._tokens.pop(device_id, None) if device_id is not None else None
        if token:
            self._retired.add(token)

    def forget(self, device_id: str | None) -> None:
        """Drop every trace of a removed device."""
        self.retire(device_id)
        self._slots.pop(device_id, None)

    # -- event application -----------------------------------------------

    def apply(self, event: DeviceEvent, *, bound_device_id: str | None, tables) -> ProjectionOutcome:
        """Record one device event.

        Always updates the projection.  The caller decides whether to render by
        checking :attr:`ProjectionOutcome.bound`; that is what removes the old
        "bound device takes one path, background devices another" split.
        """
        device_id = event.device_id
        if not self.accept(device_id, event.runtime_id):
            return ProjectionOutcome()
        slot = self._slot(device_id)
        payload = event.payload
        bound = device_id == bound_device_id

        if isinstance(payload, JournalEntry):
            return self._apply_journal(slot, event, bound)

        if event.generation < slot.state.generation:
            return ProjectionOutcome()

        if isinstance(payload, SessionState):
            slot.state = payload
            if event.config is not None:
                slot.config = event.config
            if not bound:
                # TODO(kernel): let the projection own the bound store's
                # generation too, once the pane no longer needs the dirty set.
                store = self.samples_for(device_id, tables)
                store.set_generation(payload.generation)
                if payload.connection != ConnectionState.ONLINE:
                    store.disconnect()
            return ProjectionOutcome(accepted=True, bound=bound, state_changed=True)

        if isinstance(payload, ReadUpdate):
            previous = slot.last_read
            if payload.points is not None:
                slot.last_read = payload
                slot.quick_values = payload.points
            elif previous is not None and previous.command.target == payload.command.target:
                slot.last_read = replace(previous, points=None)
            return ProjectionOutcome(accepted=True, bound=bound)

        if isinstance(payload, TableReadUpdate):
            if not bound:
                store = self.samples_for(device_id, tables)
                store.set_generation(slot.state.generation)
                store.update(payload)
            return ProjectionOutcome(accepted=True, bound=bound)

        if isinstance(payload, SubscriptionHealth):
            self.samples_for(device_id, tables).update_health(payload)
            return ProjectionOutcome(accepted=True, bound=bound)

        return ProjectionOutcome(accepted=True, bound=bound)

    def _apply_journal(self, slot: _DeviceSlot, event: DeviceEvent, bound: bool) -> ProjectionOutcome:
        payload = event.payload
        assert isinstance(payload, JournalEntry)
        # A journal entry is always reported as accepted, even from a
        # superseded generation: the window has always shown every line the
        # device produced, and only the sticky error text is generation-gated.
        if event.generation < slot.state.generation:
            return ProjectionOutcome(accepted=True, bound=bound)
        error_changed = False
        if payload.error:
            error_changed = self.set_error(event.device_id, payload.detail or payload.outcome)
        elif payload.operation in _CLEARING_OPERATIONS:
            error_changed = self.set_error(event.device_id, "")
        return ProjectionOutcome(accepted=True, bound=bound, error_changed=error_changed)
