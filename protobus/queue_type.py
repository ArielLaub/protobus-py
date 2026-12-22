"""
The RabbitMQ queue type a service declares its durable queues with.

RabbitMQ fixes a queue's type at declare time, and a redeclare whose
``x-queue-type`` differs from the existing queue's is a 406
PRECONDITION_FAILED ("inequivalent arg 'x-queue-type'"). A declare WITHOUT
the argument is compared against the vhost's default queue type, so a service
that never names a type cannot start against a quorum queue on a vhost whose
default is classic. Naming the type removes that dependency on the vhost.

Applies to every durable NAMED queue protobus declares for a service: the
request queue ``<Svc>``, the event queue ``<Svc>.Events``, and the retry
ladder of each (``.Retry``, ``.DLQ``). Anonymous queues (RPC replies, stream
cancels) are exclusive and auto-delete, which a quorum queue cannot be, so
they never carry it.

Left unset (the default), no ``x-queue-type`` argument is sent at all, which
is byte-identical to every version before 2.1.0. Mirrors ``lib/queue_type.ts``
of the TypeScript port (2.7.0).
"""

import json
from typing import Any, Dict, Literal, Optional, Tuple

from .errors import InvalidQueueTypeError

QueueType = Literal["quorum", "classic"]

__all__ = [
    "QueueType", "QUEUE_TYPES", "InvalidQueueTypeError", "validate_queue_type",
    "parse_queue_type_env", "assert_queue_type_allows_max_priority", "with_queue_type",
]

QUEUE_TYPES: Tuple[str, ...] = ("quorum", "classic")


def validate_queue_type(value: Any, label: str = "queue_type") -> Optional[QueueType]:
    """Validate an explicitly configured ``queue_type`` option. ``None`` means unset."""
    if value is None:
        return None
    if isinstance(value, str) and value in QUEUE_TYPES:
        return value  # type: ignore[return-value]
    allowed = ", ".join(f"'{t}'" for t in QUEUE_TYPES)
    try:
        shown = json.dumps(value)
    except (TypeError, ValueError):
        shown = repr(value)
    raise InvalidQueueTypeError(f"{label} must be one of {allowed} or unset, got {shown}")


def parse_queue_type_env(raw: Optional[str]) -> Optional[QueueType]:
    """
    Parse ``PROTOBUS_QUEUE_TYPE``. Unset, empty and ``off`` mean "no
    x-queue-type"; ``quorum`` / ``classic`` (any case) name the type; anything
    else is refused, so a typo fails the service at startup instead of quietly
    declaring the vhost's default type.
    """
    if raw is None:
        return None
    v = raw.strip().lower()
    if v in ("", "off"):
        return None
    return validate_queue_type(v, "PROTOBUS_QUEUE_TYPE")


def assert_queue_type_allows_max_priority(queue_type: Optional[str], max_priority: Optional[int]) -> None:
    """
    Quorum queues have no ``x-max-priority``: they carry two built-in levels
    (a message ``priority`` of 5 or more is high, anything else normal), and
    RabbitMQ 4.x rejects the argument on a quorum queue outright. Asking for
    both is refused rather than resolved silently either way: dropping the
    priority changes ordering the service asked for, and sending it fails the
    declare.
    """
    if queue_type == "quorum" and max_priority is not None:
        raise InvalidQueueTypeError(
            f"queue_type 'quorum' cannot be combined with max_priority ({max_priority}): "
            "a quorum queue does not accept x-max-priority. Quorum queues have two built-in "
            "priority levels (message priority >= 5 is high). Drop max_priority, or use "
            "queue_type 'classic'."
        )


def with_queue_type(arguments: Dict[str, Any], queue_type: Optional[str]) -> Dict[str, Any]:
    """``arguments`` plus ``x-queue-type`` when a queue type is configured."""
    if queue_type is None:
        return arguments
    return {**arguments, "x-queue-type": queue_type}
