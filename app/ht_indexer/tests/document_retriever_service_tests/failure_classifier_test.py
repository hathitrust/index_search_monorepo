from unittest.mock import MagicMock

import pytest
import requests
from document_retriever_service.failure_classifier import (
    FailureKind,
    QueueSetupError,
    classify_failure,
    failure_type,
)
from ht_queue_service.queue_producer import (
    MessageSerializationError,
    MessageTooLargeError,
    PublishConnectionError,
    PublishRefusedError,
    PublishUnroutableError,
)


def _http_error(status_code: int) -> requests.exceptions.HTTPError:
    return requests.exceptions.HTTPError(response=MagicMock(status_code=status_code))


@pytest.mark.parametrize(
    ("exc", "expected_kind", "expected_type"),
    [
        # Catalog Solr unreachable, too slow, or unavailable: a rerun will help
        (requests.exceptions.ConnectionError("refused"), FailureKind.TRANSIENT, "connection"),
        (requests.exceptions.Timeout("slow"), FailureKind.TRANSIENT, "timeout"),
        (_http_error(503), FailureKind.TRANSIENT, "http_503"),
        (_http_error(429), FailureKind.TRANSIENT, "http_429"),
        # Catalog Solr refuses our credentials, or the URL/core is wrong
        (_http_error(401), FailureKind.CONFIG_ERROR, "http_401"),
        (_http_error(403), FailureKind.CONFIG_ERROR, "http_403"),
        (_http_error(404), FailureKind.CONFIG_ERROR, "http_404"),
        # Catalog Solr rejects the query
        (_http_error(400), FailureKind.PERMANENT, "http_400"),
        # RabbitMQ connection lost or the broker refused the message: a rerun will help
        (PublishConnectionError("lost"), FailureKind.TRANSIENT, "publish_connection"),
        (PublishRefusedError("nack"), FailureKind.TRANSIENT, "publish_refused"),
        # No queue bound to receive the message: configuration
        (PublishUnroutableError("no queue"), FailureKind.CONFIG_ERROR, "publish_unroutable"),
        # The record is too large to publish: it is bad
        (MessageTooLargeError("too big"), FailureKind.PERMANENT, "message_too_large"),
        # Queue settings missing or invalid: configuration
        (QueueSetupError("bad settings"), FailureKind.CONFIG_ERROR, "queue_setup"),
        # The record's metadata cannot be turned into JSON: it will never be published
        (MessageSerializationError("not serializable"), FailureKind.PERMANENT, "serialization"),
        # Building the record's metadata failed: it is bad
        (KeyError("title"), FailureKind.PERMANENT, "unknown"),
    ],
)
def test_classify_failure_returns_kind(
    exc: Exception, expected_kind: FailureKind, expected_type: str
) -> None:
    assert classify_failure(exc) is expected_kind
    assert failure_type(exc) == expected_type
