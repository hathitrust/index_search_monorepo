from typing import Any

import pytest
import requests
from conftest import FakeHTSolrConnection, two_documents
from document_indexer_service.indexer_handler import IndexerHandler
from ht_queue_service.queue_message import MessageResult, Outcome, QueueMessage
from ht_utils.ht_logger import get_ht_logger
from ht_utils.testing import assert_log_entry, capture_logs, find_log_entry


def _handle(solr_conn: Any, documents: list[dict[str, Any]]) -> list[MessageResult]:
    """Run the handler on its own: no channel, connection or consumer."""
    handler = IndexerHandler(solr_conn, get_ht_logger("indexer_test").bind())
    messages = [QueueMessage(document, tag) for tag, document in enumerate(documents)]
    return list(handler.handle_batch(messages))


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        pytest.param((200,), [Outcome.ACK], id="indexed"),
        pytest.param(
            (500, 200), [Outcome.ACK], id="server-error-on-the-batch-but-the-document-alone-works"
        ),
        pytest.param(
            (requests.exceptions.ConnectionError("refused"),), [Outcome.BACKOFF], id="unreachable"
        ),
        pytest.param((requests.exceptions.ReadTimeout("slow"),), [Outcome.BACKOFF], id="timeout"),
        pytest.param((401,), [Outcome.BACKOFF], id="credentials-rejected"),
        pytest.param((404,), [Outcome.BACKOFF], id="core-not-found"),
        pytest.param((503,), [Outcome.BACKOFF], id="unavailable"),
        pytest.param((500,), [Outcome.RETRY], id="server-error-on-the-document-alone"),
        pytest.param((400,), [Outcome.DEAD_LETTER], id="bad-document"),
        pytest.param((RuntimeError("???"),), [Outcome.DEAD_LETTER], id="unknown-error"),
    ],
)
def test_handle_batch_yields_expected_outcomes(
    answers: tuple[int | Exception, ...], expected: list[Outcome]
) -> None:
    """RETRY and BACKOFF both requeue; only RETRY counts towards max_retries, so they must differ."""
    results = _handle(FakeHTSolrConnection(*answers), [{"id": "1"}])

    assert [result.outcome for result in results] == expected


# --- Structured log lines (alert contract) ---
# Loki alert rules match on these lines. If one of these tests has to change, the alert rules
# need to change with it.


def test_handle_batch_logs_indexed_document_ids() -> None:
    solr_conn = FakeHTSolrConnection()

    with capture_logs() as entries:
        _handle(solr_conn, two_documents())

        assert_log_entry(entries, ht_id="test.item1", event="document_indexed")
        assert_log_entry(entries, ht_id="test.item2", event="document_indexed")


def test_rejected_batch_does_not_log_document_indexed() -> None:
    solr_conn = FakeHTSolrConnection(requests.exceptions.ConnectionError("refused"))

    with capture_logs() as entries:
        _handle(solr_conn, two_documents())

        assert not any(entry["event"] == "document_indexed" for entry in entries)


def test_success_is_logged_as_documents_indexed() -> None:
    solr_conn = FakeHTSolrConnection()

    with capture_logs() as entries:
        _handle(solr_conn, two_documents())

        entry = find_log_entry(entries, event="batch_indexed", item_count=2, http_status=200)

        assert entry is not None
        assert entry["seconds"] is not None


def test_bad_credentials_are_logged_as_config_error() -> None:
    solr_conn = FakeHTSolrConnection(401)

    with capture_logs() as entries:
        _handle(solr_conn, two_documents())

        assert_log_entry(
            entries,
            event="solr_request_failed",
            scope="batch",
            docs=2,
            failure_kind="config_error",
            failure_type="http_401",
        )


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
