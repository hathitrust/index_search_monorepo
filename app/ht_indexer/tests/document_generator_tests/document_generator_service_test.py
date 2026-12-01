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
    return service


VALID_MESSAGE: dict[str, Any] = {"ht_id": "mdp.39015078560292"}
GENERATED_DOCUMENT: dict[str, Any] = {"id": "mdp.39015078560292"}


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

    def test_publish_refused_requeues_without_ack_or_reject(self) -> None:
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
