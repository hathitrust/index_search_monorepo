"""What a batch handler and a queue consumer say to each other. Nothing here depends on pika."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Protocol


@dataclass(frozen=True)
class QueueMessage:
    body: dict[str, Any]  # Any: a decoded JSON document
    delivery_tag: int


class Outcome(Enum):
    ACK = auto()
    # Requeue, and count the attempt towards max_retries
    RETRY = auto()
    # Requeue without counting: the failure is not the message's fault
    BACKOFF = auto()
    DEAD_LETTER = auto()


@dataclass(frozen=True)
class MessageResult:
    message: QueueMessage
    outcome: Outcome
    error: Exception | None = None


class BatchHandler(Protocol):
    def handle_batch(self, messages: Sequence[QueueMessage]) -> Iterator[MessageResult]:
        """Yield one result per message. The consumer settles each one before asking for the next."""
        ...
