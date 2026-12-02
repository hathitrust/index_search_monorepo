import time
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from conftest import ConcreteQueueConsumer, QueueTestSettings
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_producer import PublishConnectionError, QueueProducer

HEARTBEAT_SECONDS = 2
# RabbitMQ closes a connection after two missed heartbeats (about 4 s here)
IDLE_SECONDS = 8


class TestSharedConnection:
    """A consumer and a producer built on one QueueConnection"""

    def test_consumer_and_producer_open_two_channels_on_one_connection(self) -> None:
        consumer_channel, producer_channel = MagicMock(), MagicMock()
        queue_connection = MagicMock(spec=QueueConnection)
        queue_connection.queue_connection = MagicMock(is_closed=False)
        queue_connection.queue_connection.channel.side_effect = [consumer_channel, producer_channel]

        with patch("ht_queue_service.channel_creator.QueueConnection") as new_connection:
            consumer = ConcreteQueueConsumer(QueueTestSettings(), queue_connection)
            producer = QueueProducer(QueueTestSettings(), queue_connection)

        new_connection.assert_not_called()
        assert consumer.channel is consumer_channel
        assert producer.channel is producer_channel


@pytest.mark.integration
class TestSharedConnectionIdle:
    """The generator's case: the producer is idle while the consumer waits for messages.

    pika answers heartbeats only while the connection does I/O. With one connection per
    class the producer's connection did none and the broker closed it; on a shared one
    the consumer's polling serves both channels.
    """

    @pytest.fixture
    def shared(
        self, random_queue_name: str
    ) -> Iterator[tuple[QueueConnection, ConcreteQueueConsumer, QueueProducer]]:
        """A consumer and a producer on one connection; the queues are deleted afterwards."""
        settings = QueueTestSettings(queue_name=random_queue_name, heartbeat=HEARTBEAT_SECONDS)
        queue_connection = QueueConnection(settings)
        consumer = ConcreteQueueConsumer(settings, queue_connection)
        producer = QueueProducer(settings, queue_connection)
        try:
            yield queue_connection, consumer, producer
        finally:
            queue_connection.close()
            # The connection under test may be dead: clean up through a new one
            cleanup = QueueConnection(QueueTestSettings(queue_name=random_queue_name))
            try:
                assert cleanup.queue_connection is not None
                channel = cleanup.queue_connection.channel()
                manager = consumer.queue_manager
                channel.queue_delete(manager.queue_name)
                channel.queue_delete(manager.dead_letter_queue_name)
                channel.exchange_delete(manager.main_exchange_name)
                channel.exchange_delete(manager.dlx_exchange)
            finally:
                cleanup.close()

    def test_publishes_after_idle_while_the_consumer_polls(
        self, shared: tuple[QueueConnection, ConcreteQueueConsumer, QueueProducer]
    ) -> None:
        queue_connection, consumer, producer = shared
        assert consumer.channel is not None

        deadline = time.monotonic() + IDLE_SECONDS
        while time.monotonic() < deadline:
            consumer.channel.basic_get(queue=consumer.queue_manager.queue_name, auto_ack=False)
            time.sleep(0.5)

        producer.publish_messages({"ht_id": "test.idle", "content": "after idle"})

        assert queue_connection.queue_connection is not None
        assert queue_connection.queue_connection.is_open

    def test_control_the_broker_closes_an_idle_connection_nobody_polls(
        self, shared: tuple[QueueConnection, ConcreteQueueConsumer, QueueProducer]
    ) -> None:
        """Without polling the same wait kills the connection: the test above proves something."""
        _, _, producer = shared

        time.sleep(IDLE_SECONDS)

        with pytest.raises(PublishConnectionError):
            producer.publish_messages({"ht_id": "test.idle", "content": "after idle"})
