from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import Protocol


class ErrorKind(StrEnum):
    INPUT = "输入错误"
    CONNECT = "连接失败"
    TIMEOUT = "请求超时"
    DISCONNECTED = "连接中断"
    PROTOCOL = "协议异常"
    RESPONSE = "响应无效"
    INTERNAL = "内部错误"


class ClientError(Exception):
    def __init__(self, kind: ErrorKind, detail: str, code: int | None = None, *, write_rejected: bool = False,
                 write_sent: bool | None = None):
        super().__init__(detail)
        self.kind = kind
        self.code = code
        self.write_rejected = write_rejected
        self.write_sent = write_sent


class ConnectionState(StrEnum):
    OFFLINE = "未连接"
    CONNECTING = "连接中"
    ONLINE = "已连接"
    CLOSING = "断开中"
    WAITING = "等待重试"


class Target(Protocol):
    @property
    def label(self) -> str: ...


type Value = int | bool | float | str


@dataclass(frozen=True, slots=True)
class VerificationOptions:
    delay_ms: int | None = 0
    absolute_tolerance: float = 1e-6
    relative_tolerance: float = 1e-6

    def __post_init__(self):
        if self.delay_ms is not None and (type(self.delay_ms) is not int or not 0 <= self.delay_ms <= 5000):
            raise ValueError("回读延迟须在 0–5000 ms 之间")
        for tolerance in (self.absolute_tolerance, self.relative_tolerance):
            try:
                valid = type(tolerance) in (float, int) and isfinite(tolerance) and tolerance >= 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("浮点容差须为非负有限数值")


@dataclass(frozen=True, slots=True)
class Command:
    target: Target
    values: tuple[Value, ...] | None = None
    verification: VerificationOptions | None = None
    engineering_values: tuple[str, ...] = ()

    @property
    def operation(self) -> str:
        return "读取" if self.values is None else "写入"


@dataclass(frozen=True, slots=True)
class ValueMetadata:
    status_code: int
    status_name: str
    quality: str
    source_timestamp: datetime | None = None
    server_timestamp: datetime | None = None

    @property
    def summary(self):
        parts = [f"{self.quality} · {self.status_name} (0x{self.status_code:08X})"]
        if self.source_timestamp:
            parts.append("源 " + self.source_timestamp.isoformat())
        if self.server_timestamp:
            parts.append("服务端 " + self.server_timestamp.isoformat())
        return " · ".join(parts)


@dataclass(frozen=True, slots=True)
class Point:
    address: str
    label: str
    value: Value
    hex_value: str = ""
    metadata: ValueMetadata | None = None


@dataclass(frozen=True, slots=True)
class SessionState:
    connection: ConnectionState = ConnectionState.OFFLINE
    endpoint: str = ""
    busy: bool = False
    polling: bool = False
    generation: int = 0
    queued: int = 0
    queue_capacity: int = 32
    polling_groups: tuple[str, ...] = ()
    manual_tables: tuple[str, ...] = ()
    device_id: str = ""
    session_id: str = ""

    subscription_groups: tuple[str, ...] = ()
    recovery_attempt: int = 0
    recovery_limit: int = 0
    next_retry_at: datetime | None = None
    recovery_error: str = ""
    last_communication_at: datetime | None = None
    recovering_tables: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SubscriptionHealth:
    table_id: str
    generation: int
    alive: bool
    last_publish_at: datetime | None
    last_notification_at: datetime | None
    max_silence_ms: float
    detail: str = ""


class WriteStatus(StrEnum):
    ACKNOWLEDGED = "设备已应答"
    REJECTED = "设备已拒绝"
    UNKNOWN = "写入结果未知"
    NOT_SENT = "写入未发送"


class VerificationStatus(StrEnum):
    MATCH = "回读一致"
    MISMATCH = "回读不一致"
    UNAVAILABLE = "无法验证"


@dataclass(frozen=True, slots=True)
class WriteResult:
    status: WriteStatus
    values: tuple[Value, ...]
    target: Target | None = None
    options: VerificationOptions | None = None
    engineering_values: tuple[str, ...] = ()
    error_code: int | None = None


@dataclass(frozen=True, slots=True)
class VerificationResult:
    status: VerificationStatus
    write_session_id: str
    write_request_id: int
    expected: tuple[Value, ...]
    observed: tuple[Value, ...] = ()
    mismatches: tuple[int, ...] = ()
    independent: bool = False


@dataclass(frozen=True, slots=True)
class JournalEntry:
    request_id: int
    time: datetime
    operation: str
    target: str
    function: str
    elapsed_ms: int
    outcome: str
    error: ErrorKind | None = None
    detail: str = ""
    packets: tuple[tuple[bool, bytes], ...] = ()
    protocol: str = ""
    endpoint: str = ""
    operation_id: int | None = None
    device_id: str = ""
    session_id: str = ""
    generation: int = 0
    write: WriteResult | None = None
    verification: VerificationResult | None = None
    value_metadata: tuple[ValueMetadata, ...] = ()


@dataclass(frozen=True, slots=True)
class OperationResult:
    """What one queued operation actually achieved.

    ``Session.execute`` used to return ``entry.error is None``, which collapses
    three separate questions into one bit:

    * did the device answer the write (:attr:`answered` / :attr:`accepted`),
    * did the read-back agree (:attr:`verified`),
    * did the caller's expectation hold - not modelled in this codebase yet,
      and deliberately not invented here.

    ``successful`` keeps the old bit verbatim so ``if await session.execute(...)``
    behaves exactly as before; the layers add information without changing it.
    """

    successful: bool = True
    operation: str = ""
    target: str = ""
    error: ErrorKind | None = None
    detail: str = ""
    request_id: int | None = None
    write: WriteResult | None = None
    verification: VerificationResult | None = None

    def __bool__(self) -> bool:
        return self.successful

    @property
    def answered(self) -> bool | None:
        """Whether the device replied to the write; None when nothing was written."""
        if self.write is None:
            return None
        return self.write.status in (WriteStatus.ACKNOWLEDGED, WriteStatus.REJECTED)

    @property
    def accepted(self) -> bool | None:
        """Whether the device accepted the write; None when nothing was written."""
        if self.write is None:
            return None
        return self.write.status == WriteStatus.ACKNOWLEDGED

    @property
    def verified(self) -> bool | None:
        """Whether the read-back agreed; None when no verification ran."""
        if self.verification is None:
            return None
        return self.verification.status == VerificationStatus.MATCH

    def merge(self, other: "OperationResult") -> "OperationResult":
        """Fold one item's result into an operation-level summary.

        The first failure wins, because that is the one worth reporting; the
        first write or verification seen is kept so a table snapshot still
        surfaces evidence for the item that carried it.
        """
        return OperationResult(
            successful=self.successful and other.successful,
            operation=self.operation or other.operation,
            target=self.target or other.target,
            error=self.error if self.error is not None else other.error,
            detail=self.detail or other.detail,
            request_id=self.request_id if self.request_id is not None else other.request_id,
            write=self.write if self.write is not None else other.write,
            verification=self.verification if self.verification is not None else other.verification,
        )

    @classmethod
    def from_entry(cls, entry: JournalEntry) -> "OperationResult":
        return cls(
            successful=entry.error is None,
            operation=entry.operation,
            target=entry.target,
            error=entry.error,
            detail=entry.detail,
            request_id=entry.request_id,
            write=entry.write,
            verification=entry.verification,
        )


@dataclass(frozen=True, slots=True)
class ReadUpdate:
    command: Command
    entry: JournalEntry
    points: tuple[Point, ...] | None
    generation: int = 0


@dataclass(frozen=True, slots=True)
class TableReadUpdate:
    table_id: str
    point_id: str
    update: ReadUpdate


@dataclass(frozen=True, slots=True)
class OperationRejected:
    operation: str
    detail: str
    generation: int
    table_id: str = ""


@dataclass(frozen=True, slots=True)
class DeviceEvent:
    device_id: str
    session_id: str
    generation: int
    runtime_id: str
    payload: object
    config: object | None = None


@dataclass(frozen=True, slots=True)
class DeviceRemoved:
    pass


@dataclass(frozen=True, slots=True)
class DeviceResult:
    device_id: str
    successful: bool
    detail: str = ""


@dataclass(frozen=True, slots=True)
class BatchResult:
    operation: str
    results: tuple[DeviceResult, ...]


class Client(Protocol):
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    def function(self, command: Command) -> str: ...
    async def read(self, target: Target) -> tuple[Point, ...]: ...


class WritableClient(Client, Protocol):
    async def write(self, target: Target, values: tuple[Value, ...]) -> None: ...


@dataclass(frozen=True, slots=True)
class ClientEvents:
    packet: Callable[[bool, bytes], None]
    disconnected: Callable[[], None]


@dataclass(frozen=True, slots=True)
class ProtocolRegistration:
    key: str
    label: str
    create_client: Callable[[object, ClientEvents], Client]
    writable: bool = False
