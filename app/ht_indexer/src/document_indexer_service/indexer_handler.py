import time
from collections.abc import Iterator, Sequence
from typing import Any

import requests
import structlog
from ht_queue_service.queue_message import MessageResult, Outcome, QueueMessage
from ht_utils.ht_solr import HTSolrConnection
from ht_utils.ht_utils import get_queue_message_id

from .failure_classifier import (
    UNAVAILABLE_STATUS_CODES,
    FailureKind,
    classify_failure,
    failure_type,
)


class IndexerHandler:
    """Sends messages to Solr and decides what should happen to each one. It never touches the
    queue: the caller acks, requeues or dead-letters according to the yielded results.
    """

    # A failed request logs at most this many ids. --batch_size can be up to 65535, and a line that
    # long may be dropped by the log system. `docs` always has the full count.
    MAX_LOGGED_IDS = 100

    def __init__(self, solr_conn: HTSolrConnection, logger: structlog.stdlib.BoundLogger) -> None:
        """
        :param solr_conn: The Solr connection for full-text indexing
        :param logger: The caller's logger, so the `logger` field of the log lines stays the same
        """
        self.solr_conn = solr_conn
        self.logger = logger

    def handle_batch(self, messages: Sequence[QueueMessage]) -> Iterator[MessageResult]:
        """Index the batch in one request, or each document on its own if that fails.

        A generator on purpose: each result is yielded before the next document is sent to Solr,
        so the caller can ack an indexed document right away.
        """
        documents = [message.body for message in messages]
        try:
            self._index(documents)
        except Exception as error:
            self._log_solr_failure("batch", documents, error)
            if _solr_cannot_be_used(error):
                # Posting each document alone would fail the same way.
                for message in messages:
                    yield MessageResult(message, Outcome.BACKOFF, error)
            else:
                yield from self._handle_one_by_one(messages)
        else:
            for message in messages:
                yield MessageResult(message, Outcome.ACK)

    def _handle_one_by_one(self, messages: Sequence[QueueMessage]) -> Iterator[MessageResult]:
        # Set once Solr stops being usable mid-way, so the rest are put back without a request.
        blocked_by: Exception | None = None
        for message in messages:
            if blocked_by is not None:
                yield MessageResult(message, Outcome.BACKOFF, blocked_by)
                continue
            result = self._handle_document(message)
            if result.outcome is Outcome.BACKOFF:
                blocked_by = result.error
            yield result

    def _handle_document(self, message: QueueMessage) -> MessageResult:
        try:
            self._index([message.body])
        except Exception as error:
            self._log_solr_failure("document", [message.body], error)
            if classify_failure(error) is FailureKind.PERMANENT:
                return MessageResult(message, Outcome.DEAD_LETTER, error)
            if _solr_cannot_be_used(error):
                return MessageResult(message, Outcome.BACKOFF, error)
            # Any other 5xx: one bad document can cause it, so the attempt counts against it
            return MessageResult(message, Outcome.RETRY, error)
        return MessageResult(message, Outcome.ACK)

    def _index(self, documents: list[dict[str, Any]]) -> None:
        """Send documents to Solr in one request. Raises if the request or the response fails."""
        start_time = time.time()
        response = self.solr_conn.index_documents(documents)

        for document in documents:
            self.logger.info("document_indexed", ht_id=get_queue_message_id(document))

        self.logger.info(
            "batch_indexed",
            item_count=len(documents),
            http_status=response.status_code,
            seconds=time.time() - start_time,
        )

    def _log_solr_failure(
        self, scope: str, documents: list[dict[str, Any]], error: Exception
    ) -> None:
        """Log a failed request to Solr with the ids of the messages that were in it (the first
        MAX_LOGGED_IDS), so a timeout or an outage can be traced to the items it affected.
        """
        self.logger.error(
            "solr_request_failed",
            scope=scope,
            docs=len(documents),
            ht_ids=[
                get_queue_message_id(document) for document in documents[: self.MAX_LOGGED_IDS]
            ],
            failure_kind=classify_failure(error).value,
            failure_type=failure_type(error),
            error=str(error),
        )


def _solr_cannot_be_used(error: Exception) -> bool:
    """True when retrying a single document is pointless: Solr is unreachable (no HTTP answer at
    all), says it is unavailable (429/502/503/504), or is refusing our credentials. Any other 5xx
    answer is not included, since one bad document can cause it.
    """
    kind = classify_failure(error)
    if kind is FailureKind.CONFIG_ERROR:
        return True
    if kind is not FailureKind.TRANSIENT:
        return False
    if not isinstance(error, requests.exceptions.HTTPError):
        return True
    return error.response is not None and error.response.status_code in UNAVAILABLE_STATUS_CODES
