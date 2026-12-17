import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any
from unittest.mock import MagicMock, call

import pytest
import requests
from document_indexer_service.document_indexer_service import DocumentIndexerQueueService
from document_indexer_service.indexer_handler import IndexerHandler
from ht_queue_service.queue_message import MessageResult, Outcome, QueueMessage
from ht_queue_service.retry_policy import RetryPolicy
from ht_utils.ht_logger import get_ht_logger
from ht_utils.testing import assert_log_entry, capture_logs, find_log_entry


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the backoff waits instead of really sleeping."""
    recorded: list[float] = []
    monkeypatch.setattr(time, "sleep", recorded.append)
    return recorded


class FakeHTSolrConnection:
    """A Solr client that answers from a list instead of calling Solr.

    Each argument is one answer, used for one request in order: a status code (200 means Solr
    accepted the documents, 400 or more raises HTTPError, like the real index_documents) or an
    exception to raise (for example a ConnectionError). The last answer repeats for every later
    request. With no answers, Solr accepts everything.
    `bad_document` is a function that says which documents Solr rejects: a request that contains
    one of them fails with 400.
    """

    def __init__(
        self,
        *answers: int | Exception,
        bad_document: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self.answers: list[int | Exception] = list(answers) or [200]
        self.bad_document = bad_document
        self.requests: list[list[dict[str, Any]]] = []

    @property
    def call_count(self) -> int:
        return len(self.requests)

    def index_documents(
        self, list_documents: list[dict[str, Any]], solr_url_json: str = "/update/json/docs"
    ) -> requests.Response:
        # A copy: the service empties its batch list after it is done
        self.requests.append(list(list_documents))
        answer: int | Exception
        if self.bad_document and any(self.bad_document(doc) for doc in list_documents):
            answer = 400
        else:
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code = answer
        response.url = f"http://solr{solr_url_json}"
        response.raise_for_status()
        return response


def _make_service(solr_conn: Any) -> tuple[DocumentIndexerQueueService, MagicMock]:
    """DocumentIndexerQueueService.__init__ connects to a live RabbitMQ broker via its
    parent class, which isn't needed to exercise process_batch's own logic. Build the
    instance without running __init__ and set only what process_batch actually touches.
    Returns the channel mock separately (typed as MagicMock, not Channel | None)
    so tests can assert on it without a None-narrowing check.
    """
    service = DocumentIndexerQueueService.__new__(DocumentIndexerQueueService)
    channel = MagicMock()
    service.channel = channel
    service.queue_manager = MagicMock(dead_letter_queue_name="dlq_name")
    service.requeue_message = False
    service.retry_policy = RetryPolicy(max_retries=5)
    service.retried_in_batch = 0
    service.consecutive_retry_batches = 0
    service.logger = get_ht_logger("indexer_test").bind()
    service.handler = IndexerHandler(solr_conn, service.logger)
    return service, channel


def _handle(solr_conn: Any, documents: list[dict[str, Any]]) -> list[MessageResult]:
    """Run the handler on its own: no channel, connection or consumer."""
    handler = IndexerHandler(solr_conn, get_ht_logger("indexer_test").bind())
    messages = [QueueMessage(document, tag) for tag, document in enumerate(documents)]
    return list(handler.handle_batch(messages))


# list of solr documents
def _batch() -> list[dict[str, Any]]:
    return [{"id": "test.item1"}, {"id": "test.item2"}]


def _acked_tags(channel: MagicMock) -> list[int]:
    return [call.kwargs["delivery_tag"] for call in channel.basic_ack.call_args_list]


def _retried_tags(channel: MagicMock) -> list[int]:
    return [call.kwargs["delivery_tag"] for call in channel.basic_nack.call_args_list]


def _dead_lettered_tags(channel: MagicMock) -> list[int]:
    return [call.kwargs["delivery_tag"] for call in channel.basic_reject.call_args_list]


def test_process_batch_returns_true_and_acks_on_success() -> None:
    solr_conn = FakeHTSolrConnection()
    service, channel = _make_service(solr_conn)
    batch = _batch()
    delivery_tags = [10, 11]

    result = service.process_batch(batch, delivery_tags)

    assert result is True
    assert channel.basic_ack.call_count == 2
    assert batch == []
    assert delivery_tags == []


def test_process_batch_acks_good_documents_and_dead_letters_only_the_bad_one() -> None:
    """Acceptance criterion: a batch of 3 with 1 bad document leads to 2 acks and 1 reject."""

    # Like Solr: a request containing the bad document fails with 400.
    solr_conn = FakeHTSolrConnection(bad_document=lambda doc: bool(doc.get("bad")))
    service, channel = _make_service(solr_conn)
    batch: list[dict[str, Any]] = [{"id": "1"}, {"id": "2", "bad": True}, {"id": "3"}]
    delivery_tags = [10, 11, 12]

    result = service.process_batch(batch, delivery_tags)

    assert result is False
    assert _acked_tags(channel) == [10, 12]
    assert _dead_lettered_tags(channel) == [11]
    assert channel.basic_reject.call_args.kwargs["requeue"] is False
    assert channel.basic_nack.call_count == 0
    assert batch == []
    assert delivery_tags == []


def test_process_batch_keeps_messages_on_queue_when_solr_is_unreachable() -> None:
    solr_conn = FakeHTSolrConnection(requests.exceptions.ConnectionError("refused"))
    service, channel = _make_service(solr_conn)
    batch = _batch()
    delivery_tags = [10, 11]

    result = service.process_batch(batch, delivery_tags)

    assert result is False
    assert _retried_tags(channel) == [10, 11]
    assert channel.basic_reject.call_count == 0
    assert channel.basic_ack.call_count == 0
    # One request for the batch; per-document retries would fail the same way.
    assert solr_conn.call_count == 1
    assert batch == []
    assert delivery_tags == []


@pytest.mark.parametrize(
    "status_code",
    [pytest.param(401, id="unauthorized"), pytest.param(403, id="forbidden")],
)
def test_process_batch_keeps_messages_on_queue_when_solr_rejects_credentials(
    status_code: int,
) -> None:
    solr_conn = FakeHTSolrConnection(status_code)
    service, channel = _make_service(solr_conn)

    result = service.process_batch(_batch(), [10, 11])

    assert result is False
    assert _retried_tags(channel) == [10, 11]
    assert channel.basic_reject.call_count == 0
    assert solr_conn.call_count == 1


def test_process_batch_retries_documents_one_by_one_when_solr_answers_with_a_server_error() -> None:
    solr_conn = FakeHTSolrConnection(500)
    service, channel = _make_service(solr_conn)

    result = service.process_batch(_batch(), [10, 11])

    assert result is False
    # 1 request for the batch + 1 per document; a 5xx might be caused by a single document.
    assert solr_conn.call_count == 3
    assert _retried_tags(channel) == [10, 11]
    assert channel.basic_reject.call_count == 0


def test_process_batch_acks_everything_when_the_server_error_was_momentary() -> None:
    solr_conn = FakeHTSolrConnection(
        500,
        200,
        200,
    )
    service, channel = _make_service(solr_conn)

    result = service.process_batch(_batch(), [10, 11])

    assert result is True
    assert _acked_tags(channel) == [10, 11]
    assert channel.basic_nack.call_count == 0
    assert channel.basic_reject.call_count == 0


def test_process_batch_stops_posting_when_solr_goes_down_during_the_one_by_one_retry() -> None:
    solr_conn = FakeHTSolrConnection(
        400,  # the batch
        200,  # document 1
        requests.exceptions.ConnectionError("refused"),  # document 2
    )
    service, channel = _make_service(solr_conn)
    outcomes: list[Outcome] = []

    class RecordingHandler(IndexerHandler):
        """Keeps each yielded outcome, so the test can tell BACKOFF from RETRY (both nack)."""

        def handle_batch(self, messages: Sequence[QueueMessage]) -> Iterator[MessageResult]:
            for message_result in super().handle_batch(messages):
                outcomes.append(message_result.outcome)
                yield message_result

    service.handler = RecordingHandler(service.handler.solr_conn, service.logger)
    batch = [{"id": "1"}, {"id": "2"}, {"id": "3"}]

    result = service.process_batch(batch, [10, 11, 12])

    assert outcomes == [Outcome.ACK, Outcome.BACKOFF, Outcome.BACKOFF]
    assert result is False
    assert _acked_tags(channel) == [10]
    assert _retried_tags(channel) == [11, 12]
    assert channel.basic_reject.call_count == 0
    # Document 3 was not posted: Solr had just stopped answering.
    assert solr_conn.call_count == 3


def test_process_batch_dead_letters_a_document_that_fails_with_an_unknown_error() -> None:
    """Unknown errors are treated as the document's fault. The dead-letter queue is replayable."""
    solr_conn = FakeHTSolrConnection(RuntimeError("???"))
    service, channel = _make_service(solr_conn)

    result = service.process_batch(_batch(), [10, 11])

    assert result is False
    assert _dead_lettered_tags(channel) == [10, 11]
    assert channel.basic_nack.call_count == 0


def test_process_batch_settles_each_message_before_the_next_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash mid-batch must not redeliver indexed documents, and no message is held during the wait."""

    class RecordingSolrConnection(FakeHTSolrConnection):
        """Records each request on the channel mock, so requests and acks share one timeline."""

        def index_documents(
            self, list_documents: list[dict[str, Any]], solr_url_json: str = "/update/json/docs"
        ) -> requests.Response:
            channel.index([document["id"] for document in list_documents])
            return super().index_documents(list_documents, solr_url_json)

    solr_conn = RecordingSolrConnection(
        500,  # the batch
        200,  # document 1
        500,  # document 2
    )
    service, channel = _make_service(solr_conn)
    monkeypatch.setattr(time, "sleep", channel.sleep)

    service.process_batch([{"id": "1"}, {"id": "2"}], [10, 11])

    assert channel.mock_calls == [
        call.index(["1", "2"]),
        call.index(["1"]),
        call.basic_ack(delivery_tag=10),
        call.index(["2"]),
        call.basic_nack(delivery_tag=11, requeue=True),
        call.sleep(1.0),
    ]


# --- Bounded retry and backoff ---------------------------------------------------------------


def test_message_that_keeps_getting_a_server_error_is_dead_lettered_after_max_retries() -> None:
    """A poison message cannot be put back forever (ETT-1894)."""
    solr_conn = FakeHTSolrConnection(500)
    service, channel = _make_service(solr_conn)
    service.retry_policy.max_retries = 2

    # The queue hands the same message back each time, with a new delivery tag.
    for delivery_tag in (10, 11, 12):
        service.process_batch([{"id": "1"}], [delivery_tag])

    assert _retried_tags(channel) == [10, 11]
    assert _dead_lettered_tags(channel) == [12]
    # Its count is cleared once it has left the queue.
    assert service.retry_policy.attempts == {}


def test_outage_never_uses_up_a_messages_retries() -> None:
    """Good messages must survive any outage: being unreachable is not the message's fault."""
    solr_conn = FakeHTSolrConnection(requests.exceptions.ConnectionError("refused"))
    service, channel = _make_service(solr_conn)
    service.retry_policy.max_retries = 2

    for delivery_tag in range(10, 20):
        service.process_batch([{"id": "1"}], [delivery_tag])

    assert len(_retried_tags(channel)) == 10
    assert channel.basic_reject.call_count == 0
    assert service.retry_policy.attempts == {}


def test_retry_count_is_cleared_when_the_message_is_finally_indexed() -> None:
    solr_conn = FakeHTSolrConnection(
        500,  # batch
        500,  # the document alone
        200,  # next delivery
    )
    service, channel = _make_service(solr_conn)

    service.process_batch([{"id": "1"}], [10])
    assert service.retry_policy.attempts == {"1": 1}
    service.process_batch([{"id": "1"}], [11])

    assert service.retry_policy.attempts == {}
    assert _acked_tags(channel) == [11]


def test_backoff_doubles_while_batches_keep_failing_and_resets_after_a_clean_one(
    sleeps: list[float],
) -> None:
    solr_conn = FakeHTSolrConnection(
        requests.exceptions.ConnectionError("refused"),
        requests.exceptions.ConnectionError("refused"),
        requests.exceptions.ConnectionError("refused"),
        200,  # Solr is back
        requests.exceptions.ConnectionError("refused"),
    )
    service, _ = _make_service(solr_conn)

    for delivery_tag in range(5):
        service.process_batch([{"id": str(delivery_tag)}], [delivery_tag])

    assert sleeps == [1.0, 2.0, 4.0, 1.0]


def test_backoff_is_capped(sleeps: list[float]) -> None:
    solr_conn = FakeHTSolrConnection(requests.exceptions.ConnectionError("refused"))
    service, _ = _make_service(solr_conn)
    # A very long outage: 2 ** 1000 would overflow a float if the exponent were not limited
    service.consecutive_retry_batches = 1000

    service.process_batch([{"id": "1"}], [10])

    assert sleeps == [60.0]


def test_no_backoff_when_nothing_was_put_back(sleeps: list[float]) -> None:
    solr_conn = FakeHTSolrConnection(
        400,  # batch with a bad document
        400,  # the bad document alone: dead-lettered, not put back
    )
    service, _ = _make_service(solr_conn)

    service.process_batch([{"id": "1"}], [10])

    assert sleeps == []


# --- Structured log lines (alert contract) ---------------------------------------------------
# Loki alert rules match on these lines. If one of these tests has to change, the alert rules
# need to change with it.


def test_handle_batch_logs_indexed_document_ids() -> None:
    solr_conn = FakeHTSolrConnection()

    with capture_logs() as entries:
        _handle(solr_conn, _batch())

        assert_log_entry(entries, ht_id="test.item1", event="document_indexed")
        assert_log_entry(entries, ht_id="test.item2", event="document_indexed")


def test_rejected_batch_does_not_log_document_indexed() -> None:
    solr_conn = FakeHTSolrConnection(requests.exceptions.ConnectionError("refused"))

    with capture_logs() as entries:
        _handle(solr_conn, _batch())

        assert not any(entry["event"] == "document_indexed" for entry in entries)


def test_success_is_logged_as_documents_indexed() -> None:
    solr_conn = FakeHTSolrConnection()

    with capture_logs() as entries:
        _handle(solr_conn, _batch())

        entry = find_log_entry(entries, event="batch_indexed", item_count=2, http_status=200)

        assert entry is not None
        assert entry["seconds"] is not None


def test_solr_outage_is_logged_as_a_transient_solr_request_failure() -> None:
    solr_conn = FakeHTSolrConnection(requests.exceptions.ConnectionError("refused"))
    service, _ = _make_service(solr_conn)

    with capture_logs() as entries:
        service.process_batch(_batch(), [10, 11])

        assert_log_entry(
            entries,
            event="message_retried",
            ht_id="test.item1",
            failure_kind="transient",
            error="refused",
        )
        assert not any(entry["event"] == "message_dead_lettered" for entry in entries)


def test_bad_document_is_logged_as_permanent_and_dead_lettered() -> None:
    solr_conn = FakeHTSolrConnection(400)
    service, _ = _make_service(solr_conn)

    with capture_logs() as entries:
        service.process_batch([{"id": "test.always_bad"}], [10])

        failures = [e for e in entries if e["event"] == "solr_request_failed"]

        assert len(failures) == 2
        assert_log_entry(
            failures,
            event="solr_request_failed",
            scope="batch",
            docs=1,
            failure_kind="permanent",
            failure_type="http_400",
        )

        assert_log_entry(
            failures,
            event="solr_request_failed",
            scope="document",
            docs=1,
            failure_kind="permanent",
            failure_type="http_400",
        )

        specific_error = find_log_entry(
            entries,
            event="message_dead_lettered",
            ht_id="test.always_bad",
            reason="bad_document",
            queue="dlq_name",
            failure_kind="permanent",
        )
        assert specific_error is not None
        assert specific_error["error_detail"] != ""


def test_bad_credentials_are_logged_as_config_error() -> None:
    solr_conn = FakeHTSolrConnection(401)

    with capture_logs() as entries:
        _handle(solr_conn, _batch())

        assert_log_entry(
            entries,
            event="solr_request_failed",
            scope="batch",
            docs=2,
            failure_kind="config_error",
            failure_type="http_401",
        )


def test_counted_retries_log_the_attempt_and_exhaustion_is_the_dead_letter_reason() -> None:
    solr_conn = FakeHTSolrConnection(500)
    service, _ = _make_service(solr_conn)
    service.retry_policy.max_retries = 1

    with capture_logs() as entries:
        for delivery_tag in (10, 11):
            service.process_batch([{"id": "test.retryable"}], [delivery_tag])

        retried = find_log_entry(
            entries,
            event="message_retried",
            ht_id="test.retryable",
            failure_kind="transient",
            attempt="1/1",
        )
        assert retried is not None
        assert "500 Server Error" in retried["error"]

        assert_log_entry(
            entries,
            event="message_dead_lettered",
            ht_id="test.retryable",
            reason="retries_exhausted",
        )


def test_backoff_is_logged() -> None:
    solr_conn = FakeHTSolrConnection(requests.exceptions.ConnectionError("refused"))
    service, _ = _make_service(solr_conn)

    with capture_logs() as entries:
        service.process_batch(_batch(), [10, 11])

        assert_log_entry(
            entries,
            event="indexing_backoff",
            messages_put_back=2,
            consecutive_batches=1,
            wait_seconds=1.0,
        )


@pytest.mark.parametrize("status_code", [429, 502, 503, 504])
def test_unavailable_answers_keep_messages_on_the_queue_and_never_use_up_retries(
    status_code: int,
) -> None:
    """A proxy or Solr saying 'unavailable' during an outage must not dead-letter good messages."""
    solr_conn = FakeHTSolrConnection(status_code)
    service, channel = _make_service(solr_conn)
    service.retry_policy.max_retries = 2

    for delivery_tag in range(10, 20):
        service.process_batch([{"id": "1"}], [delivery_tag])

    assert len(_retried_tags(channel)) == 10
    assert channel.basic_reject.call_count == 0
    assert service.retry_policy.attempts == {}
    # One request per batch: posting each document alone would get the same answer
    assert solr_conn.call_count == 10


def test_wrong_solr_url_or_missing_core_keeps_messages_on_the_queue() -> None:
    solr_conn = FakeHTSolrConnection(404)
    service, channel = _make_service(solr_conn)

    with capture_logs() as entries:
        service.process_batch(_batch(), [10, 11])

        assert _retried_tags(channel) == [10, 11]
        assert channel.basic_reject.call_count == 0
        assert solr_conn.call_count == 1
        assert_log_entry(entries, failure_kind="config_error", failure_type="http_404")


def test_retries_are_keyed_by_the_document_id_not_by_the_whole_document() -> None:
    """Messages are Solr documents carrying the whole OCR text; it must not become a dict key."""
    solr_conn = FakeHTSolrConnection(500)
    service, _ = _make_service(solr_conn)
    document = {"id": "mdp.39015078560292", "ocr": "x" * 1_000_000}

    service.process_batch([document], [10])

    assert service.retry_policy.attempts == {"mdp.39015078560292": 1}


def test_a_message_without_an_id_is_dead_lettered_once_and_never_retried() -> None:
    """Solr rejects a document without an id (400), so it goes to the DLQ for examination."""
    solr_conn = FakeHTSolrConnection(400)
    service, channel = _make_service(solr_conn)

    result = service.process_batch([{"title": "no id", "ocr": "x" * 1_000_000}], [10])

    assert result is False
    assert _dead_lettered_tags(channel) == [10]
    assert channel.basic_nack.call_count == 0
    assert service.retry_policy.attempts == {}


def test_retry_log_shows_the_document_id_as_ht_id() -> None:
    solr_conn = FakeHTSolrConnection(500)
    service, _ = _make_service(solr_conn)

    with capture_logs() as entries:
        service.process_batch([{"id": "mdp.123", "ocr": "text"}], [10])

        assert_log_entry(entries, event="message_retried", ht_id="mdp.123")


# --- Timeouts (ETT-1944) ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "timeout_error",
    [
        requests.exceptions.ReadTimeout("Solr did not answer"),
        requests.exceptions.ConnectTimeout("Solr did not accept the connection"),
    ],
    ids=["read", "connect"],
)
def test_a_timeout_is_logged_with_the_batch_ids_and_the_messages_stay_on_the_queue(
    timeout_error: Exception,
) -> None:
    solr_conn = FakeHTSolrConnection(timeout_error)
    service, channel = _make_service(solr_conn)
    batch: list[dict[str, Any]] = [{"id": "mdp.1"}, {"id": "mdp.2"}, {"id": "mdp.3"}]

    with capture_logs() as entries:
        result = service.process_batch(batch, [10, 11, 12])

    assert result is False
    # Logged once, with the ids of every message in the batch
    (failure,) = [e for e in entries if e["event"] == "solr_request_failed"]
    assert failure["scope"] == "batch"
    assert failure["failure_kind"] == "transient"
    assert failure["failure_type"] == "timeout"
    assert failure["ht_ids"] == ["mdp.1", "mdp.2", "mdp.3"]
    # A temporary failure: nothing is dead-lettered, nothing uses up a retry
    assert _retried_tags(channel) == [10, 11, 12]
    assert channel.basic_reject.call_count == 0
    assert service.retry_policy.attempts == {}
    assert solr_conn.call_count == 1


def test_a_timeout_during_the_one_by_one_retry_is_logged_with_that_document_id() -> None:
    solr_conn = FakeHTSolrConnection(
        400,  # the batch
        requests.exceptions.ReadTimeout("Solr did not answer"),  # document mdp.1
    )
    service, channel = _make_service(solr_conn)

    with capture_logs() as entries:
        service.process_batch([{"id": "mdp.1"}, {"id": "mdp.2"}], [10, 11])

    timeouts = [e for e in entries if e.get("failure_type") == "timeout"]
    assert [(e["scope"], e["ht_ids"]) for e in timeouts] == [("document", ["mdp.1"])]
    # Solr stopped answering: both messages go back, and mdp.2 is not even tried
    assert _retried_tags(channel) == [10, 11]
    assert solr_conn.call_count == 2


def test_every_failure_log_line_lists_the_ids_in_the_request() -> None:
    solr_conn = FakeHTSolrConnection(400)

    with capture_logs() as entries:
        _handle(solr_conn, [{"id": "mdp.1"}])

    failures = [e for e in entries if e["event"] == "solr_request_failed"]
    assert [e["ht_ids"] for e in failures] == [["mdp.1"], ["mdp.1"]]


def test_the_failure_log_lists_at_most_the_first_100_ids_and_the_full_count() -> None:
    solr_conn = FakeHTSolrConnection(requests.exceptions.ReadTimeout("slow"))
    batch: list[dict[str, Any]] = [{"id": f"mdp.{n}"} for n in range(150)]

    with capture_logs() as entries:
        _handle(solr_conn, batch)

    (failure,) = [e for e in entries if e["event"] == "solr_request_failed"]
    assert failure["docs"] == 150
    assert failure["ht_ids"] == [f"mdp.{n}" for n in range(100)]
