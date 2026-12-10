import json
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from conftest import QueueTestSettings, close_channel_and_connection, purge_queue
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_multiple_consumer import QueueMultipleConsumer
from ht_queue_service.queue_producer import QueueProducer
from ht_queue_service.queue_settings import DEFAULT_MAX_MESSAGE_SIZE_BYTES, QueueSettings
from ht_utils.ht_logger import get_ht_logger
from ht_utils.testing import capture_logs

logger = get_ht_logger(name=__name__)

SEVENTY_MIB = 70 * 1024 * 1024

# TODO refactor repetitive setup here into a fixture?


class HTMultipleConsumerServiceConcrete(QueueMultipleConsumer):
    def __init__(
        self,
        queue_settings: QueueSettings,
        queue_connection: QueueConnection,
        max_redelivery: int = 3,
    ):
        super().__init__(queue_settings, queue_connection)

        self.consume_one_message: list[dict[str, Any]] = []
        # These two variables are used to track the redelivery count and seen messages
        self.redelivery_count = 0  # Count how many times the message with ht_id=5 was redelivered
        self.seen_messages: defaultdict[str, int] = defaultdict(
            int
        )  # Dictionary to track how many times each message_id has been seen
        self.max_redelivery = max_redelivery  # maximum allowed redeliveries

    def process_batch(self, batch: list[dict[str, Any]], delivery_tags: list[int]) -> bool:
        if self.channel is None:
            raise RuntimeError("Unable to establish a RabbitMQ channel")

        list_id = [str(doc.get("ht_id")) for doc in batch]

        # Increment count for each message_id
        for message_id in list_id:
            self.seen_messages[message_id] += 1

        # consume_batch no longer stops the loop when process_batch returns False
        # (ETT-1769) -- with requeue_message=True, message ht_id=5 would otherwise be
        # rejected-and-requeued forever. Once it's been retried max_redelivery times,
        # let it through instead of failing it again, so the queue can drain to empty
        # and the consumer stops via the normal shutdown_on_empty_queue path.
        poison_message_exhausted = self.seen_messages.get("5", 0) > self.max_redelivery

        try:
            received_messages = batch.copy()
            if "5" in list_id and not poison_message_exhausted:
                try:
                    print(1 / 0)
                except Exception as e:
                    logger.error(f"Error in indexing document: {e}")
                    raise e

            # Acknowledge the message if the message is processed successfully
            for tag in delivery_tags:
                self.positive_acknowledge(self.channel, tag)
            self.consume_one_message = received_messages

            batch.clear()
            delivery_tags.clear()
        except Exception as e:
            logger.info(f"Message failed with error: {e}")
            failed_messages_tags = delivery_tags.copy()

            # Reject the message
            for delivery_tag in failed_messages_tags:
                self.reject_message(self.channel, delivery_tag)
            # If requeue_message is True, the message will be requeued to the main queue
            self.redelivery_count += 1

        return True


class TestStartConsumingFail(QueueMultipleConsumer):
    """Test class that raises on `consume_batch`"""

    # pytest should ignore this class
    __test__ = False

    def consume_batch(self) -> None:
        print(1 / 0)

    def process_batch(self, batch: list[Any], delivery_tag: list[int]) -> None | Any:
        """Required of concrete subclasses, should not be called"""
        raise NotImplementedError()


@pytest.fixture
def one_message() -> dict[str, Any]:
    """
    This function is used to create a message
    """
    message = {"ht_id": "1234", "ht_title": "Hello World", "ht_author": "John Doe"}
    return message


@pytest.fixture
def list_messages() -> list[dict[str, Any]]:
    """
    This function is used to create a list of messages
    """

    messages: list[dict[str, Any]] = []
    for i in range(10):
        messages.append(
            {"ht_id": f"{i}", "ht_title": f"Hello World {i}", "ht_author": f"John Doe {i}"}
        )
    return messages


class TestHTMultipleQueueConsumer:
    def test_start_consuming_false_on_failure(
        self,
        one_message: dict[str, Any],
        make_producer: Callable[..., QueueProducer],
        make_queue_connection: Callable[..., QueueConnection],
    ) -> None:
        """Verify that `start_consuming` returns False on error"""
        queue_settings = QueueTestSettings(shutdown_on_empty_queue=True)

        # Boilerplate setup: create producer and publish one message
        producer_instance = make_producer(queue_name=queue_settings.queue_name)

        producer_instance.publish_messages(one_message)

        # Create our failing consumer instance
        multiple_consumer_instance = TestStartConsumingFail(
            queue_settings, make_queue_connection(queue_settings)
        )

        # This subclass deliberately raises in `consume_batch` and we expect
        # the exception to be caught, "something went wrong" log message and `False` return
        assert not multiple_consumer_instance.start_consuming()

        # Boilerplate teardown
        if multiple_consumer_instance.channel is not None:
            multiple_consumer_instance.channel.queue_purge(
                multiple_consumer_instance.queue_manager.queue_name
            )
        close_channel_and_connection(multiple_consumer_instance)

    @pytest.mark.parametrize(
        "max_message_size, padding",
        [
            pytest.param(DEFAULT_MAX_MESSAGE_SIZE_BYTES, 0, id="small-message"),
            # Above pika's 64 MiB inbound default: only works if the connection takes its limit
            # from max_message_size. Marked integration because it moves 70 MiB through the broker.
            pytest.param(
                SEVENTY_MIB, SEVENTY_MIB - 1024, id="70-mib-message", marks=pytest.mark.integration
            ),
        ],
    )
    def test_queue_consume_message(
        self,
        one_message: dict[str, Any],
        make_producer: Callable[..., QueueProducer],
        make_queue_connection: Callable[..., QueueConnection],
        max_message_size: int,
        padding: int,
    ) -> None:
        """Test for consuming a message from the queue
        One message is published and consumed, then at the end of the test the queue is empty
        """

        queue_settings = QueueTestSettings(
            shutdown_on_empty_queue=True, max_message_size=max_message_size
        )
        one_message = {**one_message, "ht_title": "x" * padding}

        # Create a producer instance to publish the message
        producer_instance = make_producer(
            queue_name=queue_settings.queue_name, max_message_size=max_message_size
        )

        # Publish the message to the queue
        producer_instance.publish_messages(one_message)

        # Create a consumer instance to consume the message
        multiple_consumer_instance = HTMultipleConsumerServiceConcrete(
            queue_settings, make_queue_connection(queue_settings), max_redelivery=1
        )

        logger.info(
            f"Starting to consume messages from the queue: "
            f"{multiple_consumer_instance.queue_manager.queue_name}"
        )
        assert multiple_consumer_instance.start_consuming()

        output_message = multiple_consumer_instance.consume_one_message
        assert output_message[0] == one_message
        assert 1 == len(output_message)

        assert multiple_consumer_instance.channel is not None
        multiple_consumer_instance.channel.queue_purge(
            multiple_consumer_instance.queue_manager.queue_name
        )
        logger.info("Closing the channel and connection for the consumer instance")
        close_channel_and_connection(multiple_consumer_instance)

    def test_queue_consume_message_empty(
        self, make_queue_connection: Callable[..., QueueConnection]
    ) -> None:
        """Test for consuming a message from an empty queue"""
        queue_settings = QueueTestSettings(shutdown_on_empty_queue=True)

        # Create a consumer instance to consume the message
        multiple_consumer_instance = HTMultipleConsumerServiceConcrete(
            queue_settings, make_queue_connection(queue_settings), max_redelivery=1
        )

        assert multiple_consumer_instance.start_consuming()

        # The queue is empty, so consume 0 messages
        count_messages = 0
        for message in multiple_consumer_instance.consume_one_message:
            count_messages += 1
            logger.info(f"Consumed message: {message}")
        assert 0 == count_messages

        logger.info("Closing the channel and connection for the consumer instance")
        close_channel_and_connection(multiple_consumer_instance)

    @pytest.mark.parametrize(
        "channel_outcome",
        [
            pytest.param(None, id="connection-closed"),
            pytest.param(RuntimeError("Failed to create channel"), id="channel-creation-fails"),
        ],
    )
    def test_start_consuming_false_when_no_channel_can_be_opened(
        self, fake_queue_connection: MagicMock, channel_outcome: RuntimeError | None
    ) -> None:
        consumer = HTMultipleConsumerServiceConcrete(QueueTestSettings(), fake_queue_connection)
        # The broker closes the channel; QueueConnection.channel() then returns None (closed
        # connection) or raises RuntimeError, and the consumer must not open its own connection
        fake_queue_connection.channels[0].is_closed = True
        fake_queue_connection.channel.side_effect = channel_outcome
        fake_queue_connection.channel.return_value = None

        consumed = consumer.start_consuming()

        assert not consumed

    def test_consume_dead_letter_messages_empty_queue_yields_none_after_timeout(
        self, make_queue_connection: Callable[..., QueueConnection]
    ) -> None:
        queue_settings = QueueTestSettings(shutdown_on_empty_queue=True)
        consumer = HTMultipleConsumerServiceConcrete(
            queue_settings, make_queue_connection(queue_settings)
        )
        purge_queue(consumer)
        assert consumer.channel is not None

        started = time.monotonic()
        results = list(
            consumer.consume_dead_letter_messages(
                consumer.channel,
                inactivity_timeout=1,
                queue_name=consumer.queue_manager.queue_name,
            )
        )
        elapsed = time.monotonic() - started

        assert (results, elapsed >= 1) == ([(None, None, None)], True)

    def test_consume_dead_letter_messages_deadline_passing_before_sleep_yields_none(
        self, fake_queue_connection: MagicMock
    ) -> None:
        """The thread can be preempted between the deadline check and the sleep."""
        consumer = HTMultipleConsumerServiceConcrete(QueueTestSettings(), fake_queue_connection)
        channel = MagicMock()
        channel.basic_get.return_value = (None, None, None)
        # Readings: set the deadline (1.0), check it, compute the sleep (too late), check again
        clock = MagicMock(sleep=time.sleep)
        clock.monotonic.side_effect = [0.0, 0.9, 1.1, 1.2]

        with patch("ht_queue_service.queue_multiple_consumer.time", clock):
            results = list(consumer.consume_dead_letter_messages(channel, inactivity_timeout=1))

        assert results == [(None, None, None)]

    def test_queue_requeue_message_requeue_false(
        self,
        list_messages: list[dict[str, Any]],
        make_producer: Callable[..., QueueProducer],
        make_queue_connection: Callable[..., QueueConnection],
    ) -> None:
        """Test for re-queueing a message from the queue, an error is raised, and all the 10 messages is routed
        to the dead letter queue and discarded from the main queue
        """
        queue_settings = QueueTestSettings(
            batch_size=10, requeue_message=False, shutdown_on_empty_queue=True
        )

        # Create a producer instance to publish the message
        producer_instance = make_producer(queue_name=queue_settings.queue_name)

        # Create a consumer instance to consume the message
        multiple_consumer_instance = HTMultipleConsumerServiceConcrete(
            queue_settings, make_queue_connection(queue_settings), max_redelivery=1
        )
        purge_queue(multiple_consumer_instance)
        assert multiple_consumer_instance.channel is not None

        # Create a new channel for the dead letter queue
        dlx_channel = multiple_consumer_instance.queue_connection.channel()
        assert dlx_channel is not None
        # Clean up the dead letter queue
        dlx_channel.queue_purge(f"{multiple_consumer_instance.queue_manager.queue_name}_dlq")

        # Publish the message to the queue
        for message in list_messages:
            # Publish the message
            producer_instance.publish_messages(message)

        # Start consuming messages from the main queue
        logger.info(
            f"Starting to consume messages from the queue: "
            f"{multiple_consumer_instance.queue_manager.queue_name}"
        )
        assert multiple_consumer_instance.start_consuming()

        logger.info(f"DLQ NAME: {multiple_consumer_instance.queue_manager.queue_name}_dlq")

        # Running the test to consume messages from the dead letter queue
        list_ids: list[Any] = []
        # Consume messages from the dead letter queue
        for method_frame, _, body in multiple_consumer_instance.consume_dead_letter_messages(
            dlx_channel,
            inactivity_timeout=5,
            queue_name=f"{multiple_consumer_instance.queue_manager.queue_name}_dlq",
        ):
            if method_frame:
                output_message = json.loads(body.decode("utf-8"))
                logger.info(f"Message in dead letter queue: {output_message}")
                multiple_consumer_instance.positive_acknowledge(
                    dlx_channel, method_frame.delivery_tag
                )
                list_ids.append(output_message.get("ht_id"))
            else:
                logger.info("The dead letter queue is empty: Test ended")
                break

        logger.info(f"List of IDs consumed: {list_ids}")
        assert len(list_ids) == 10
        assert list_ids == ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"], (
            "The messages in the dead letter queue do not match the expected IDs"
        )

        logger.info(
            f"Deleting all messages in the dead letter queue:"
            f" {multiple_consumer_instance.queue_manager.queue_name}_dlq"
        )
        multiple_consumer_instance.channel.queue_purge(
            f"{multiple_consumer_instance.queue_manager.queue_name}_dlq"
        )
        # Close the channel
        logger.info(
            f"Closing the channel for the dead letter queue: "
            f"{multiple_consumer_instance.queue_manager.queue_name}_dlq"
        )
        dlx_channel.close()

        # Close the consumer channel
        multiple_consumer_instance.channel.queue_purge(
            multiple_consumer_instance.queue_manager.queue_name
        )
        logger.info("Closing the channel and connection for the main queue")
        close_channel_and_connection(multiple_consumer_instance)

    def test_queue_requeue_message_requeue_true(
        self,
        list_messages: list[dict[str, Any]],
        make_producer: Callable[..., QueueProducer],
        make_queue_connection: Callable[..., QueueConnection],
    ) -> None:
        """Test for re-queueing a message from the queue, an error is raised, and instead of routing the message
        to the dead letter queue, it is requeue to the main queue
        """
        queue_settings = QueueTestSettings(
            batch_size=10, requeue_message=True, shutdown_on_empty_queue=True
        )

        # Create a producer instance to publish the message
        producer_instance = make_producer(queue_name=queue_settings.queue_name)

        # Create a consumer instance to consume the message
        max_redelivery = 3
        multiple_consumer_instance = HTMultipleConsumerServiceConcrete(
            queue_settings, make_queue_connection(queue_settings), max_redelivery=max_redelivery
        )
        assert multiple_consumer_instance.channel is not None

        multiple_consumer_instance.channel.queue_purge(
            multiple_consumer_instance.queue_manager.queue_name
        )

        # Publish the message to the queue
        for message in list_messages:
            # Publish the message
            producer_instance.publish_messages(message)

        logger.info(
            f"Starting to consume messages from the queue: {multiple_consumer_instance.queue_manager.queue_name}"
        )
        assert multiple_consumer_instance.start_consuming()

        assert (
            multiple_consumer_instance.redelivery_count >= multiple_consumer_instance.max_redelivery
        )  # Since we have 10 messages and the error occurs on the 5th message, it should be redelivered 3 times

        logger.info(
            f"Queue cleanup: Deleting all messages in the queue: {multiple_consumer_instance.queue_manager.queue_name}"
        )
        multiple_consumer_instance.channel.queue_purge(
            multiple_consumer_instance.queue_manager.queue_name
        )
        logger.info("Closing the channel and connection for the main queue")
        close_channel_and_connection(multiple_consumer_instance)

    def test_batch_sleep_calls_logger_once(
        self, make_queue_connection: Callable[..., QueueConnection]
    ) -> None:
        queue_settings = QueueTestSettings(shutdown_on_empty_queue=True)

        # Create a consumer instance to consume the message
        multiple_consumer_instance = HTMultipleConsumerServiceConcrete(
            queue_settings, make_queue_connection(queue_settings), max_redelivery=1
        )

        with capture_logs() as entries:
            multiple_consumer_instance.batch_sleep()
            multiple_consumer_instance.batch_sleep()

            waiting_logs = [
                e
                for e in entries
                if e["logger"] == "ht_queue_service.queue_multiple_consumer"
                and e["event"] == HTMultipleConsumerServiceConcrete.BATCH_SLEEP_LOG_MESSAGE
            ]
            assert len(waiting_logs) == 1
