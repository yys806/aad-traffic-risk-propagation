"""Message lifecycle records for the AAD 0.7 five-stage controller.

The logger is deliberately independent from the controller.  A record is
created for every message/receiver pair, including rejected and placebo
messages, so that a missing decision cannot be confused with a missing log.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Iterable, Optional


STATES = {
    "GENERATED",
    "SENT",
    "DELIVERED",
    "DROPPED",
    "EXPIRED",
    "ADMISSIBLE",
    "REJECTED",
    "ADOPTED",
    "ACTIONABLE",
    "SUPPRESSED",
    "SAFETY_OVERRIDE",
}
REJECT_CODES = {"R_PAYLOAD", "R_ELIGIBLE", "R_BEHIND", "R_STALE"}
_STICKY_STATES = {"SUPPRESSED", "SAFETY_OVERRIDE"}
EXIT_REASONS = {"TTL", "PASSED_SRC", "BELOW_TGT"}


@dataclass(frozen=True)
class Message:
    """A source message using the protocol-lock field names."""

    event_id: int
    message_id: int
    kind: str
    t_evt: float
    t_gen: float
    t_send: float
    t_recv: float
    x_src: float
    v_src: float
    # AAD v2（2026-12-07）：事件所在车道与消息有效期。
    # lane_src 让控制器能判断「我是否在被堵车道」并选目标车道；
    # ttl 防止堵车恢复后仍按旧消息动作（stale 泄漏换形式回来）。
    lane_src: int = 0
    ttl: float = 1.0e9

    def __post_init__(self) -> None:
        if self.kind not in {"RISK", "PLACEBO"}:
            raise ValueError("kind must be RISK or PLACEBO")


@dataclass
class LifecycleRecord:
    event_id: int
    message_id: int
    vehicle_id: int
    kind: str
    state: str = "GENERATED"
    reject_code: Optional[str] = None
    suppress_code: Optional[str] = None
    t_gen: Optional[float] = None
    t_send: Optional[float] = None
    t_recv: Optional[float] = None
    t_adopt: Optional[float] = None
    v_base: Optional[float] = None
    v_tgt: Optional[float] = None
    t_resp: Optional[float] = None
    censored: bool = False
    exit_reason: Optional[str] = None

    def update_state(self, state: str) -> None:
        if state not in STATES:
            raise ValueError(f"unknown lifecycle state: {state}")
        # 状态只升不降：一旦记过 SUPPRESSED / SAFETY_OVERRIDE，后续帧的
        # ACTIONABLE 不得把它抹掉（否则日志出现 state=ACTIONABLE 却挂着
        # suppress_code=SUPPRESSED 的自相矛盾记录）。
        if state in _STICKY_STATES and self.state in _STICKY_STATES:
            return
        if state == "ACTIONABLE" and self.state in _STICKY_STATES:
            return
        self.state = state

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def validate_adoption(
    message: Message,
    *,
    vehicle_id: int,
    vehicle_position: float,
    eligible_vehicles: Iterable[int],
    t_adopt: float,
    ttl_net: float,
    ttl_info: float,
) -> Optional[str]:
    """Return the first failed A1--A4 code, or ``None`` when admissible."""

    required = (
        message.event_id,
        message.message_id,
        message.t_evt,
        message.t_gen,
        message.t_send,
        message.t_recv,
        message.x_src,
        message.v_src,
        vehicle_position,
        t_adopt,
        ttl_net,
        ttl_info,
    )
    if not all(_finite(value) for value in required):
        return "R_PAYLOAD"
    if not (message.t_evt <= message.t_gen <= message.t_recv):
        return "R_PAYLOAD"
    if not (0.0 < message.v_src <= 60.0):
        return "R_PAYLOAD"
    if vehicle_id not in set(eligible_vehicles):
        return "R_ELIGIBLE"
    if not (message.x_src > vehicle_position + 1.0):
        return "R_BEHIND"
    if message.t_recv - message.t_gen > ttl_net:
        return "R_STALE"
    if t_adopt - message.t_evt > ttl_info:
        return "R_STALE"
    return None


class MessageLifecycle:
    """Owns the independently queryable message log."""

    def __init__(self) -> None:
        self.records: list[LifecycleRecord] = []

    def create(self, message: Message, vehicle_id: int) -> LifecycleRecord:
        record = LifecycleRecord(
            event_id=message.event_id,
            message_id=message.message_id,
            vehicle_id=int(vehicle_id),
            kind=message.kind,
            t_gen=message.t_gen,
            t_send=message.t_send,
            t_recv=message.t_recv,
        )
        self.records.append(record)
        return record

    def adopt(
        self,
        message: Message,
        *,
        vehicle_id: int,
        vehicle_position: float,
        eligible_vehicles: Iterable[int],
        t_adopt: float,
        ttl_net: float,
        ttl_info: float,
    ) -> LifecycleRecord:
        record = self.create(message, vehicle_id)
        record.update_state("SENT")
        record.update_state("DELIVERED")
        reject_code = validate_adoption(
            message,
            vehicle_id=vehicle_id,
            vehicle_position=vehicle_position,
            eligible_vehicles=eligible_vehicles,
            t_adopt=t_adopt,
            ttl_net=ttl_net,
            ttl_info=ttl_info,
        )
        if reject_code is not None:
            record.reject_code = reject_code
            record.update_state("REJECTED")
            return record
        record.update_state("ADMISSIBLE")
        record.t_adopt = float(t_adopt)
        record.update_state("ADOPTED")
        return record

    def by_vehicle(self, vehicle_id: int) -> list[LifecycleRecord]:
        return [record for record in self.records if record.vehicle_id == vehicle_id]

    def find(self, event_id: int, vehicle_id: int) -> list[LifecycleRecord]:
        return [
            record
            for record in self.records
            if record.event_id == event_id and record.vehicle_id == vehicle_id
        ]

    def as_dicts(self) -> list[dict[str, Any]]:
        return [record.as_dict() for record in self.records]


def mark_right_censored(record: LifecycleRecord) -> None:
    """Mark a response as right-censored without manufacturing a time value."""

    if record.t_resp is None:
        record.censored = True


__all__ = [
    "EXIT_REASONS",
    "LifecycleRecord",
    "Message",
    "MessageLifecycle",
    "REJECT_CODES",
    "STATES",
    "mark_right_censored",
    "validate_adoption",
]
