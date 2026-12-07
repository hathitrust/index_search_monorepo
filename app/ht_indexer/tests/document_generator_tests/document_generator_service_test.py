import contextlib
from typing import Any, cast
from unittest.mock import ANY, MagicMock, Mock, call, patch

import pytest
import sqlalchemy.exc
from document_generator.document_generator_service import DocumentGeneratorService
from document_generator.full_text_document_generator import FullTextDocumentGenerator
from ht_queue_service.queue_producer import (
    PublishConnectionError,
    PublishRefusedError,
    PublishUnroutableError,
)
from ht_utils.testing import capture_logs, find_log_entry


def _make_service_with_mocks(db_conn: Mock) -> DocumentGeneratorService:
    """DocumentGeneratorService.__init__ connects to a live RabbitMQ broker via its
    parent class (QueueMultipleConsumer), which isn't needed to exercise generate_document's
    own logic. Build the instance without running __init__ and set only what
    generate_document/log_error_document_generator_service actually touch -- mirrors the
    pattern in document_indexer_service_test.py's _make_service.
    """
    service = DocumentGeneratorService.__new__(DocumentGeneratorService)
    service.db_conn = db_conn
    service.document_repository = "pairtree"
    service.tgt_queue_producer = Mock()
    service.channel = MagicMock()
    service.requeue_message = False
    service.consecutive_refusals = 0
    return service


VALID_MESSAGE: dict[str, Any] = {"ht_id": "mdp.39015078560292"}
GENERATED_DOCUMENT: dict[str, Any] = {"id": "mdp.39015078560292"}


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the backoff waits instead of sleeping."""
    recorded: list[float] = []
    monkeypatch.setattr("document_generator.document_generator_service.time.sleep", recorded.append)
    return recorded


class TestDocumentGeneratorService:
    def _make_service(self) -> tuple[DocumentGeneratorService, Mock]:
        db_conn = Mock()
        service = _make_service_with_mocks(db_conn)
        return service, db_conn

    @pytest.mark.parametrize(
        ("failing_method", "error", "expected_calls"),
        [
            pytest.param(
                None,
                None,
                [call.publish_messages(GENERATED_DOCUMENT), call.positive_acknowledge(ANY, 1)],
                id="success-acks-after-publish-returns",
            ),
            pytest.param(
                "generate_full_text_entry",
                FileNotFoundError("zip not found"),
                [call.reject_message(ANY, 1)],
                id="failure-rejects-message",
            ),
        ],
    )
    def test_generate_document_ack_or_reject(
        self,
        failing_method: str | None,
        error: Exception | None,
        expected_calls: list[Any],  # Any: unittest.mock's _Call is private
    ) -> None:
        service, _ = self._make_service()
        message = {"ht_id": "mdp.39015078560292"}
        producer = cast(Mock, service.tgt_queue_producer)  # also records ack and reject, in order
        with (
            patch.object(
                service,
                "generate_full_text_entry",
                return_value=GENERATED_DOCUMENT,
            ),
            patch.object(service, failing_method, side_effect=error)
            if failing_method
            else contextlib.nullcontext(),
            patch.object(service, "positive_acknowledge") as ack,
            patch.object(service, "reject_message") as reject,
        ):
            producer.attach_mock(ack, "positive_acknowledge")
            producer.attach_mock(reject, "reject_message")
            service.generate_document(message, delivery_tag=1)

        assert producer.mock_calls == expected_calls

    def test_publish_refused_requeues_without_ack_or_reject(self, sleeps: list[float]) -> None:
        publish_error = PublishRefusedError("nack")
        service, _ = self._make_service()
        with (
            patch.object(service, "generate_full_text_entry", return_value={"id": "mdp.1"}),
            patch.object(service, "publish_document", side_effect=publish_error),
            patch.object(service, "positive_acknowledge") as ack,
            patch.object(service, "reject_message") as reject,
            patch.object(service, "retry_message") as retry,
        ):
            service.generate_document({"ht_id": "mdp.1"}, delivery_tag=7)

        retry.assert_called_once_with(service.channel, 7)
        ack.assert_not_called()
        reject.assert_not_called()

    def test_a_nack_that_persists_waits_longer_each_time_up_to_the_cap(
        self, sleeps: list[float]
    ) -> None:
        """The message is only ever put back: never acked, never dead-lettered. Each wait ends
        before the message is put back, so no other replica can pick it up in the meantime."""
        service, _ = self._make_service()
        waits_seen_at_retry: list[int] = []
        with (
            patch.object(service, "generate_full_text_entry", return_value={"id": "mdp.1"}),
            patch.object(service, "publish_document", side_effect=PublishRefusedError("nack")),
            patch.object(service, "positive_acknowledge") as ack,
            patch.object(service, "reject_message") as reject,
            patch.object(
                service,
                "retry_message",
                side_effect=lambda channel, tag: waits_seen_at_retry.append(len(sleeps)),
            ) as retry,
            capture_logs() as entries,
        ):
            for delivery_tag in range(1, 9):
                service.generate_document({"ht_id": "mdp.1"}, delivery_tag=delivery_tag)

        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
        # The nth message is put back after the nth wait, never before it
        assert waits_seen_at_retry == [1, 2, 3, 4, 5, 6, 7, 8]
        failures = [e for e in entries if e["event"] == "Publish failed, source message not acked"]
        assert [e["consecutive_refusals"] for e in failures] == [1, 2, 3, 4, 5, 6, 7, 8]
        assert [e["wait_seconds"] for e in failures] == sleeps
        assert retry.call_count == 8
        ack.assert_not_called()
        reject.assert_not_called()

    def test_a_nack_that_clears_acks_the_message_and_resets_the_wait(
        self, sleeps: list[float]
    ) -> None:
        service, _ = self._make_service()
        refused = PublishRefusedError("nack")
        with (
            patch.object(service, "generate_full_text_entry", return_value={"id": "mdp.1"}),
            patch.object(
                service, "publish_document", side_effect=[refused, refused, None, refused]
            ),
            patch.object(service, "positive_acknowledge") as ack,
            patch.object(service, "retry_message") as retry,
        ):
            for delivery_tag in range(1, 5):
                service.generate_document({"ht_id": "mdp.1"}, delivery_tag=delivery_tag)

        ack.assert_called_once_with(service.channel, 3)
        assert retry.call_count == 3
        # The refusal after the success starts again from the shortest wait
        assert sleeps == [1.0, 2.0, 1.0]

    @pytest.mark.parametrize(
        "publish_error",
        [PublishConnectionError("lost"), PublishUnroutableError("returned")],
        ids=["connection-lost", "unroutable"],
    )
    def test_publish_that_cannot_succeed_raises_without_ack_reject_or_retry(
        self, publish_error: Exception
    ) -> None:
        """The error propagates out of generate_document so the consumer stops and main() exits 1."""
        service, _ = self._make_service()
        with (
            patch.object(service, "generate_full_text_entry", return_value={"id": "mdp.1"}),
            patch.object(service, "publish_document", side_effect=publish_error),
            patch.object(service, "positive_acknowledge") as ack,
            patch.object(service, "reject_message") as reject,
            patch.object(service, "retry_message") as retry,
            pytest.raises(type(publish_error)),
        ):
            service.generate_document({"ht_id": "mdp.1"}, delivery_tag=7)

        ack.assert_not_called()
        reject.assert_not_called()
        retry.assert_not_called()

    def test_generate_document_failure_logs_error_with_ht_id(self) -> None:
        service, _ = self._make_service()
        with (
            patch.object(
                service,
                "generate_full_text_entry",
                side_effect=FileNotFoundError("zip not found"),
            ),
            capture_logs() as entries,
        ):
            service.generate_document({"ht_id": "mdp.1"}, delivery_tag=1)

        entry = find_log_entry(entries, event="document failed", ht_id="mdp.1")
        assert "zip not found" in str(entry["error"])

    def test_mysql_error_rejects_the_message_and_logs_the_ht_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End to end through the real FullTextDocumentGenerator and MysqlMetadataExtractor: a
        MySQL error must not produce a document with missing data. The message is rejected (not
        acked, not published) and the error is logged with the ht_id. Only the file-dependent
        steps (zip check, OCR text, full record) are stubbed."""
        db_conn = Mock()
        db_conn.query_mysql.side_effect = sqlalchemy.exc.SQLAlchemyError("mysql down")
        service = _make_service_with_mocks(db_conn)
        service.document_generator = FullTextDocumentGenerator(db_conn)
        message = {"ht_id": "mdp.39015078560292", "fullrecord": "<record/>"}

        with (
            patch("document_generator.document_generator_service.Path.is_file", return_value=True),
            patch.object(FullTextDocumentGenerator, "create_ocr_field", return_value={}),
            patch.object(FullTextDocumentGenerator, "create_allfields_field", return_value={}),
            patch.object(service, "publish_document") as publish,
            patch.object(service, "positive_acknowledge") as ack,
            patch.object(service, "reject_message") as reject,
            capture_logs() as entries,
        ):
            service.generate_document(message, delivery_tag=1)

        reject.assert_called_once()
        ack.assert_not_called()
        publish.assert_not_called()
        entry = find_log_entry(entries, event="document failed", ht_id="mdp.39015078560292")
        assert "mysql down" in str(entry["error"])
