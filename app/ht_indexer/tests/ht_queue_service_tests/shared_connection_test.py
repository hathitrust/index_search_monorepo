import time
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

    @staticmethod
    def _build(queue_name: str) -> tuple[QueueConnection, ConcreteQueueConsumer, QueueProducer]:
        settings = QueueTestSettings(queue_name=queue_name, heartbeat=HEARTBEAT_SECONDS)
        queue_connection = QueueConnection(settings)
        consumer = ConcreteQueueConsumer(settings, queue_connection)
        producer = QueueProducer(settings, queue_connection)
        return queue_connection, consumer, producer

    def test_publishes_after_idle_while_the_consumer_polls(self, random_queue_name: str) -> None:
        queue_connection, consumer, producer = self._build(random_queue_name)
        assert consumer.channel is not None

        deadline = time.monotonic() + IDLE_SECONDS
        while time.monotonic() < deadline:
            consumer.channel.basic_get(queue=consumer.queue_manager.queue_name, auto_ack=False)
            time.sleep(0.5)

        producer.publish_messages({"ht_id": "test.idle", "content": "after idle"})

        assert queue_connection.queue_connection is not None
        assert queue_connection.queue_connection.is_open
        consumer.channel.queue_purge(consumer.queue_manager.queue_name)
        producer.close()
        consumer.channel.close()
        queue_connection.close()

    def test_control_the_broker_closes_an_idle_connection_nobody_polls(
        self, random_queue_name: str
    ) -> None:
        """Without polling the same wait kills the connection: the test above proves something."""
        queue_connection, _, producer = self._build(random_queue_name)

        time.sleep(IDLE_SECONDS)

        with pytest.raises(PublishConnectionError):
            producer.publish_messages({"ht_id": "test.idle", "content": "after idle"})
        queue_connection.close()
