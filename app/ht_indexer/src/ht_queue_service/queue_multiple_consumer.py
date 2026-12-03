# consumer
import time
from abc import ABC, abstractmethod
from collections.abc import Generator
from typing import Any

import orjson
import pika
from ht_utils.ht_logger import get_ht_logger

from ht_queue_service.channel_creator import ChannelCreator
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_manager import QueueManager
from ht_queue_service.queue_settings import QueueSettings

logger = get_ht_logger(name=__name__)


class QueueMultipleConsumer(ABC):
    # This is used in at least one test. If it changes, let it change in one place.
    BATCH_SLEEP_LOG_MESSAGE = "No messages in the queue. Waiting for more messages..."
    # Wait after consecutive failures that put messages back: 1s, 2s, 4s... up to the cap.
    BACKOFF_BASE_SECONDS = 1.0
    BACKOFF_MAX_SECONDS = 60.0

    def __init__(
        self, queue_settings: QueueSettings, queue_connection: QueueConnection | None = None
    ) -> None:
        """
        This class is used to consume a batch of messages from the queue
        :param queue_settings: queue configuration object containing queue_name, exchange_name,
        :param queue_connection: an open connection to share. A new one is opened if not given.

        Consumer class handles additional attributes like:
        - requeue_message: If True, messages will be requeued to the queue if processing fails, otherwise they
        will be sent to the Dead Letter Queue.
        - shutdown_on_empty_queue: If True, the consumer will stop consuming messages when the queue is empty
        """

        self.channel_creator = ChannelCreator(queue_settings, queue_connection)
        self.channel = self.channel_creator.get_channel()

        self.queue_manager = QueueManager(queue_settings)

        # Requeue_message is a boolean to requeue the message to the queue.
        # If it is False, the message will be rejected, and it will be sent to the Dead Letter Queue.
        self.requeue_message = queue_settings.requeue_message
        # shutdown_on_empty_queue is a boolean to stop consuming messages when the queue is empty.
        # It is used for testing purposes.
        self.shutdown_on_empty_queue = queue_settings.shutdown_on_empty_queue

        # Ensure the queue is ready when the consumer is initialized
        if not self.queue_manager.is_ready(self.channel):
            logger.warning("Queue setup not ready. Initializing channel and setup.")
            # The channel will be closed if the queue doesn't exist or is declared with different options.
            # We need to set up the queue again.
            self.queue_reconnect()

        # Suppresses repeated "waiting..." log messages each time `time.sleep()` is called
        # inside `consume_batch`.
        self.batch_sleep_flag = False

    @abstractmethod
    def process_batch(self, batch: list[Any], delivery_tags: list[int]) -> None | Any:
        """Abstract method for processing a batch of messages. Must be implemented by subclasses.

        Steps to implement on the subclass:
        Method to process the batch of messages.
        If the processing is successful, acknowledge all the messages in the batch.
        If the processing fails, handle each failed message: put it back on the queue
        (retry_message), send it to the Dead Letter Queue (dead_letter_message), or let
        requeue_message decide (reject_message).
        Clear the batch and the delivery tags lists.
        Return True if every message was acknowledged, False otherwise.
        consume_batch logs this but does not stop on False -- it moves on to the next batch.
        :param batch: List of messages to process.
        :param delivery_tags: List of delivery tags for acknowledging messages.
        :return: True if every message was acknowledged, False otherwise.
        """
        pass

    def queue_reconnect(self) -> None:
        """
        Re-establish the RabbitMQ connection and channel, and set up the queue infrastructure again.
        This should be called when the connection or channel is closed unexpectedly.

        :return: None
        """
        logger.info("Reconnecting to RabbitMQ...")

        # Create a new channel
        new_channel = self.channel_creator.get_channel()

        # Replace the old channel with the new one
        self.channel = new_channel
        try:
            # Set up the queue again if needed
            self.queue_manager.set_up_queue(self.channel)
        except Exception as err:
            logger.error(f"Failed to reinitialize to queue set up: {err}.", exc_info=True)
            raise

    def consume_batch(self) -> None:
        """Consume a batch of messages from the queue and process them."""

        if not self.channel or self.channel.is_closed:
            logger.warning("Queue setup not ready. Reinitializing channel and setup.")
            self.channel = self.channel_creator.get_channel()
            self.queue_reconnect()
        if self.channel is None:
            raise RuntimeError("Unable to establish a RabbitMQ channel")

        """ Retrieves a full batch of messages before processing """
        while True:
            batch: list[Any] = []  # It stores messages for batch processing
            delivery_tag: list[int] = []  # It stores delivery tags for acknowledging messages
            # TODO in ETT-1996 basic_get ignores prefetch (basic_qos); this loop is what limits in-flight messages to batch_size.
            # If this moves to basic_consume, apply basic_qos(prefetch_count=batch_size) on every channel the
            # consumer opens.
            for _ in range(self.queue_manager.batch_size):
                # Use basic_get to retrieve a batch of messages and auto_ack=False to tell RabbitMQ to not wait for
                # an acknowledgment of the message. We will manually acknowledge them
                method_frame, properties, body = self.channel.basic_get(
                    queue=self.queue_manager.queue_name, auto_ack=False
                )
                # GetOk always carries a delivery_tag and body; pika-stubs types both Optional.
                if method_frame and method_frame.delivery_tag is not None and body is not None:
                    batch.append(body)
                    delivery_tag.append(method_frame.delivery_tag)
                else:
                    break  # Stop if no more messages in the queue

            if not batch:
                if self.shutdown_on_empty_queue:
                    logger.info("Queue is empty. Stopping consumer...")
                    return
                else:
                    self.batch_sleep()
                    continue
            # Something has been retrieved from the queue, so go back to allowing
            # log messages when about to sleep again.
            self.batch_sleep_flag = False
            try:
                batch_data = [orjson.loads(body) for body in batch]
                # Process batch of messages and acknowledge them if successful. process_batch
                # returns False when some message was not acknowledged (put back on the queue
                # or dead-lettered); that's logged here for visibility, but the consumer keeps
                # running and moves on to the next batch rather than stopping the service
                # (ETT-1769). Subclasses are responsible for bounding their own retries.
                if not self.process_batch(batch_data, delivery_tag):
                    logger.info("Batch processing failed; continuing to the next batch.")

            except Exception as e:
                logger.error(f"[!] Error processing batch: {e}")
                raise e

    def backoff_delay(self, consecutive_failures: int) -> float:
        """Seconds to wait after this many failures in a row (1 or more).

        :param consecutive_failures: How many times in a row messages were put back
        :return: The delay, doubling from BACKOFF_BASE_SECONDS up to BACKOFF_MAX_SECONDS
        """
        # The exponent is capped so a very long outage cannot overflow the float
        return min(
            self.BACKOFF_BASE_SECONDS * 2.0 ** min(consecutive_failures - 1, 16),
            self.BACKOFF_MAX_SECONDS,
        )

    def batch_sleep(self) -> None:
        """
        Logs a "waiting..." line (unless it would be a repeat)
        and sleeps when there is nothing in the queue.
        """
        if not self.batch_sleep_flag:
            logger.info(QueueMultipleConsumer.BATCH_SLEEP_LOG_MESSAGE)
            self.batch_sleep_flag = True
        time.sleep(0.5)  # Wait before checking for more messages

    def consume_dead_letter_messages(
        self,
        channel: pika.adapters.blocking_connection.BlockingChannel,
        inactivity_timeout: int = 3,
        queue_name: str = "",
    ) -> Generator[tuple[Any, Any, Any]]:
        """
         This method consumes messages from the queue.
        :param channel: The RabbitMQ channel to consume messages from.
        :param inactivity_timeout: time in seconds to wait for a message before returning None
        :param queue_name: The name of the queue to consume messages from. If None, it will use the queue name from the configuration.
        :raises Exception: If there is an error while consuming messages.
        :return: a generator that yields a dictionary with the method_frame, properties, and body of the message.
        Always ask if method_frame is None when you use this function
        We use channel.consume() to consume messages from the queue.
        RabbitMQ registers the process, creating a consumer tag as an identifier for the consumer.
        This register is active until you cancel the consumer or close the channel/connection.
        Inactivity timeout is the time in seconds to wait for a message before returning None, the consumer will
        """
        try:
            if not self.channel or self.channel.is_closed:
                logger.warning("Queue setup not ready. Reinitializing channel and setup.")
                self.channel = self.channel_creator.get_channel()
                self.queue_reconnect()

            # pika-stubs 0.1.3 types consume() as -> None; pika 1.3.2 actually yields (method, properties, body)
            for method_frame, properties, body in channel.consume(  # type: ignore[func-returns-value, attr-defined]
                queue_name, auto_ack=False, inactivity_timeout=inactivity_timeout
            ):
                if method_frame:
                    yield method_frame, properties, body
                else:
                    yield None, None, None

        except Exception as e:
            logger.error(f"Connection Interrupted: {e}")
            raise e

    def start_consuming(self) -> bool:
        """
        Starts consuming messages from the queue.

        :return: True if consumption stopped cleanly (empty queue with shutdown_on_empty_queue),
                False if it stopped because of an error (already logged).
        """
        try:
            self.consume_batch()
            return True
        except Exception as e:
            logger.error(f"Something went wrong while consuming messages. {e}")
            return False

    def reject_message(
        self, used_channel: pika.adapters.blocking_connection.BlockingChannel, basic_deliver: int
    ) -> None:
        """Rejects a message and either requeues it or sends it to the Dead Letter Queue based on requeue_message flag.

        :param used_channel: The RabbitMQ channel to reject the message from
        :param basic_deliver: The delivery tag of the message to reject
        :return: None
        """
        used_channel.basic_reject(delivery_tag=basic_deliver, requeue=self.requeue_message)

    def retry_message(
        self, used_channel: pika.adapters.blocking_connection.BlockingChannel, delivery_tag: int
    ) -> None:
        """Put a message back on its queue to be tried again, regardless of requeue_message.

        Use it when the failure is not the message's fault (e.g. Solr or RabbitMQ is down).

        :param used_channel: The RabbitMQ channel to nack the message on
        :param delivery_tag: The delivery tag of the message to retry
        :return: None
        """
        used_channel.basic_nack(delivery_tag=delivery_tag, requeue=True)

    def dead_letter_message(
        self, used_channel: pika.adapters.blocking_connection.BlockingChannel, delivery_tag: int
    ) -> None:
        """Send a message to the Dead Letter Queue, regardless of requeue_message.

        Use it when the message itself can never be processed (e.g. a bad document).

        :param used_channel: The RabbitMQ channel to reject the message on
        :param delivery_tag: The delivery tag of the message to dead-letter
        :return: None
        """
        used_channel.basic_reject(delivery_tag=delivery_tag, requeue=False)

    def positive_acknowledge(
        self, used_channel: pika.adapters.blocking_connection.BlockingChannel, delivery_tag: int
    ) -> None:
        """Acknowledges a message as successfully processed.

        :param used_channel: The RabbitMQ channel to acknowledge the message on
        :param delivery_tag: The delivery tag of the message to acknowledge
        :return: None
        """
        used_channel.basic_ack(delivery_tag=delivery_tag)

    def stop(self) -> None:
        """Stop consuming messages
        Use this function for testing purposes only.
        """
        logger.info("Time's up! Stopping consumer...")
        if self.channel is not None:
            self.channel.close()
        if self.channel_creator.connection.queue_connection is not None:
            self.channel_creator.connection.queue_connection.close()
