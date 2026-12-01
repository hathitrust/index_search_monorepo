from unittest.mock import MagicMock, patch

from conftest import ConcreteQueueConsumer, QueueTestSettings
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_producer import QueueProducer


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
