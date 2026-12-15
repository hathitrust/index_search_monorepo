import signal
from typing import NamedTuple
from unittest.mock import MagicMock, patch

import pytest
from conftest import QueueTestSettings
from document_generator import document_generator_service as module
from document_generator.document_generator_service import DocumentGeneratorService
from ht_queue_service.queue_producer import QueueProducer
from pika.exceptions import StreamLostError


class GeneratorOnFakeConnection(NamedTuple):
    service: DocumentGeneratorService
    consumer_channel: MagicMock
    producer_channel: MagicMock
    closed: list[str]  # what was closed, in order


@pytest.fixture
def generator(fake_queue_connection: MagicMock) -> GeneratorOnFakeConnection:
    """A generator on one fake connection that records the order things are closed in"""
    closed: list[str] = []
    fake_queue_connection.close.side_effect = lambda: closed.append("connection")

    settings = QueueTestSettings()
    producer = QueueProducer(settings, fake_queue_connection)
    service = DocumentGeneratorService(
        MagicMock(), settings, producer, queue_connection=fake_queue_connection
    )
    producer_channel, consumer_channel = (
        fake_queue_connection.channels
    )  # the producer is built first
    consumer_channel.close.side_effect = lambda: closed.append("consumer channel")
    producer_channel.close.side_effect = lambda **_: closed.append("producer channel")
    return GeneratorOnFakeConnection(service, consumer_channel, producer_channel, closed)


class TestClose:
    def test_closes_both_channels_and_then_the_connection(
        self, generator: GeneratorOnFakeConnection
    ) -> None:
        generator.service.close()

        assert generator.closed == ["consumer channel", "producer channel", "connection"]

    def test_still_closes_the_connection_when_a_channel_cannot_close(
        self, generator: GeneratorOnFakeConnection
    ) -> None:
        generator.consumer_channel.close.side_effect = RuntimeError("not a pika error")
        generator.producer_channel.close.side_effect = StreamLostError("lost")

        generator.service.close()

        assert generator.closed == ["connection"]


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
