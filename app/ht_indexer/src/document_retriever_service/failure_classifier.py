"""Classify why the retriever failed to publish an item, so an operator can tell "Catalog or
RabbitMQ was down; run it again" from "this record is bad".

Reuses the indexer's FailureKind and its Solr/requests rules, and adds rules for the queue
producer's errors, which are HTErrors rather than pika's AMQPError. Today the kind is used only
for logging and the run summary; ETT-2051 will use it to decide ack, retry or dead-letter.
"""

from document_indexer_service import failure_classifier as indexer_classifier
from document_indexer_service.failure_classifier import FailureKind
from ht_queue_service.queue_producer import (
    MessageTooLargeError,
    PublishConnectionError,
    PublishRefusedError,
    PublishUnroutableError,
)
from pika.exceptions import (
    AMQPError,
    AuthenticationError,
    ProbableAccessDeniedError,
    ProbableAuthenticationError,
)

# The broker refused our login or our permissions: a rerun will not help until someone fixes the
# configuration. All of them are AMQPConnectionErrors, so they must be told apart from an outage.
_LOGIN_REFUSED_ERRORS = (
    AuthenticationError,
    ProbableAuthenticationError,
    ProbableAccessDeniedError,
)

__all__ = [
    "FailureKind",
    "MessageSerializationError",
    "QueueSetupError",
    "classify_failure",
    "failure_log_fields",
    "failure_type",
    "queue_setup_failure",
]


class QueueSetupError(Exception):
    """The queue producer could not be built for a reason other than a lost connection
    (e.g. a missing or invalid queue setting)."""


class MessageSerializationError(Exception):
    """A message could not be serialized to JSON. The producer raises a plain TypeError or
    ValueError, which would be indistinguishable from other errors, so the retriever wraps it."""


# Producer errors the indexer's classifier does not know about: (kind, failure_type label).
# Do not rename the labels without checking the Loki alert rules.
_PRODUCER_FAILURES: dict[type[Exception], tuple[FailureKind, str]] = {
    # Queue settings missing or invalid: someone must fix the configuration.
    QueueSetupError: (FailureKind.CONFIG_ERROR, "queue_setup"),
    # The metadata cannot be turned into JSON: it will never be published.
    MessageSerializationError: (FailureKind.PERMANENT, "serialization"),
    # RabbitMQ connection or channel lost: a rerun will help.
    PublishConnectionError: (FailureKind.TRANSIENT, "publish_connection"),
    # The broker nacked the message (e.g. a disk alarm): a rerun will help.
    PublishRefusedError: (FailureKind.TRANSIENT, "publish_refused"),
    # No queue is bound to receive the message: someone must fix the configuration.
    PublishUnroutableError: (FailureKind.CONFIG_ERROR, "publish_unroutable"),
    # The record's metadata is larger than the queue allows: it will never be published.
    MessageTooLargeError: (FailureKind.PERMANENT, "message_too_large"),
}


def queue_setup_failure(exc: Exception) -> Exception:
    """Say why the queue producer could not be built, so the failure can be classified.

    QueueConnection wraps both an unreachable broker and a refused login in one HTError, with the
    pika error as __cause__. A refused login or an unknown error is a QueueSetupError
    (CONFIG_ERROR); an unreachable broker is a PublishConnectionError (TRANSIENT). A
    PublishConnectionError from the producer itself is returned as is.
    """
    if isinstance(exc, PublishConnectionError):
        return exc
    original = exc.__cause__ if exc.__cause__ is not None else exc
    wrapped: Exception
    if isinstance(original, TimeoutError):
        # The broker did not answer the connection request: a rerun may help
        wrapped = PublishConnectionError(str(exc))
    elif isinstance(original, AMQPError) and not isinstance(original, _LOGIN_REFUSED_ERRORS):
        wrapped = PublishConnectionError(str(exc))
    else:
        wrapped = QueueSetupError(str(exc))
    wrapped.__cause__ = exc
    return wrapped


def _producer_failure(exc: Exception) -> tuple[FailureKind, str] | None:
    for exc_type, result in _PRODUCER_FAILURES.items():
        if isinstance(exc, exc_type):
            return result
    return None


def classify_failure(exc: Exception) -> FailureKind:
    """Decide whether a retriever failure is transient, permanent or a config error.

    Solr (Catalog) errors follow the indexer's rules: unreachable or 5xx is TRANSIENT,
    401/403/404 is CONFIG_ERROR. Errors building an item's metadata are unknown exceptions,
    so they are PERMANENT: the record is bad.
    """
    producer_failure = _producer_failure(exc)
    if producer_failure is not None:
        return producer_failure[0]
    return indexer_classifier.classify_failure(exc)


def failure_type(exc: Exception) -> str:
    """A short, stable label for the failure, used in log lines.

    The indexer's labels (http_<status>, timeout, connection, amqp, serialization, unknown)
    plus publish_connection, publish_refused, publish_unroutable, message_too_large and
    queue_setup. serialization also covers the producer's JSON errors (see
    MessageSerializationError).
    """
    producer_failure = _producer_failure(exc)
    if producer_failure is not None:
        return producer_failure[1]
    return indexer_classifier.failure_type(exc)


def failure_log_fields(exc: Exception) -> dict[str, str]:
    """The fields every retriever failure log line carries: failure_kind, failure_type, error."""
    return {
        "failure_kind": classify_failure(exc).value,
        "failure_type": failure_type(exc),
        "error": str(exc),
    }
