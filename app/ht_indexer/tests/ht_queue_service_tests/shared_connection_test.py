import json
import time
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from conftest import ConcreteQueueConsumer, QueueTestSettings
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_producer import QueueProducer

HEARTBEAT_SECONDS = 2
# RabbitMQ closes a connection after two missed heartbeats (about 4 s here)
IDLE_SECONDS = 15


class TestSharedConnection:
    """A consumer and a producer built on one QueueConnection"""

    def test_consumer_and_producer_open_two_channels_on_one_connection(
        self, fake_queue_connection: MagicMock
    ) -> None:
        consumer = ConcreteQueueConsumer(QueueTestSettings(), fake_queue_connection)
        producer = QueueProducer(QueueTestSettings(), fake_queue_connection)

        consumer_channel, producer_channel = fake_queue_connection.channels
        assert [consumer.channel, producer.channel.pika_channel] == [
            consumer_channel,
            producer_channel,
        ]
        assert consumer_channel is not producer_channel


@pytest.mark.integration
class TestSharedConnectionIdle:
    """The generator's case: the producer is idle for longer than the heartbeat timeout.

    The connection's own I/O thread answers heartbeats, so the broker keeps it open
    without the caller doing any I/O.
    With one connection per class the producer's connection did none and the broker closed it. Now the connection's
    own thread answers the heartbeats, so a consumer or a producer can stay idle for longer than the heartbeat.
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

    def test_consumer_reads_after_idle_longer_than_the_heartbeat(
        self, shared: tuple[QueueConnection, ConcreteQueueConsumer, QueueProducer]
    ) -> None:
        _, consumer, producer = shared
        assert consumer.channel is not None
        message = {"ht_id": "test.idle", "content": "after idle"}

        time.sleep(IDLE_SECONDS)
        producer.publish_messages(message)
        _, _, body = consumer.channel.basic_get(consumer.queue_manager.queue_name, auto_ack=True)

        assert body is not None and json.loads(body) == message
