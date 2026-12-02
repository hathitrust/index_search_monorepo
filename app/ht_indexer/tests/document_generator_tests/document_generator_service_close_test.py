import signal
from unittest.mock import MagicMock, patch

import pytest
from conftest import QueueTestSettings
from document_generator import document_generator_service as module
from document_generator.document_generator_service import DocumentGeneratorService
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_producer import QueueProducer
from pika.exceptions import StreamLostError


def _service() -> tuple[DocumentGeneratorService, MagicMock, MagicMock, MagicMock, list[str]]:
    """A generator on one fake connection that hands out a consumer and a producer channel"""
    closed: list[str] = []
    consumer_channel, producer_channel = MagicMock(), MagicMock()
    consumer_channel.close.side_effect = lambda: closed.append("consumer channel")
    producer_channel.close.side_effect = lambda: closed.append("producer channel")

    queue_connection = MagicMock(spec=QueueConnection)
    queue_connection.queue_connection = MagicMock(is_closed=False)
    queue_connection.queue_connection.channel.side_effect = [
        producer_channel,
        consumer_channel,
    ]  # the producer is built first
    queue_connection.close.side_effect = lambda: closed.append("connection")

    settings = QueueTestSettings()
    producer = QueueProducer(settings, queue_connection)
    service = DocumentGeneratorService(
        MagicMock(), settings, producer, queue_connection=queue_connection
    )
    return service, consumer_channel, producer_channel, queue_connection, closed


class TestClose:
    def test_closes_both_channels_and_then_the_connection(self) -> None:
        service, _, _, queue_connection, closed = _service()

        service.close()

        assert closed == ["consumer channel", "producer channel", "connection"]
        queue_connection.close.assert_called_once()

    def test_still_closes_the_connection_when_a_channel_cannot_close(self) -> None:
        service, consumer_channel, producer_channel, queue_connection, closed = _service()
        consumer_channel.close.side_effect = RuntimeError("not a pika error")
        producer_channel.close.side_effect = StreamLostError("lost")

        service.close()

        assert closed == ["connection"]


class TestSigterm:
    def test_sigterm_becomes_a_normal_exit(self) -> None:
        with pytest.raises(SystemExit) as error:
            module.exit_on_sigterm(signal.SIGTERM, None)

        assert error.value.code == 0

    def test_main_closes_everything_when_stopped_by_sigterm(self) -> None:
        service = MagicMock()
        service.start_consuming.side_effect = lambda: module.exit_on_sigterm(signal.SIGTERM, None)

        with (
            patch.object(module, "GeneratorServiceArguments"),
            patch.object(module, "DocumentGeneratorService", return_value=service),
            patch("signal.signal") as register,
            pytest.raises(SystemExit) as error,
        ):
            module.main()

        register.assert_called_once_with(signal.SIGTERM, module.exit_on_sigterm)
        service.close.assert_called_once()
        assert error.value.code == 0
