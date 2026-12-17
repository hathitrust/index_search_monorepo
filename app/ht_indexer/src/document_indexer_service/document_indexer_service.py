import argparse
import sys
import time
from typing import Any

from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_message import MessageResult, Outcome, QueueMessage
from ht_queue_service.queue_multiple_consumer import QueueMultipleConsumer
from ht_queue_service.queue_settings import QueueSettings
from ht_queue_service.retry_policy import RetryPolicy
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_solr import HTSolrConnection
from ht_utils.ht_utils import get_error_message_by_document, get_queue_message_id
from pika.adapters.thread_safe_connection import Channel

from .failure_classifier import classify_failure
from .indexer_arguments import IndexerServiceArguments
from .indexer_handler import IndexerHandler

logger = get_ht_logger(name=__name__)

# Fields whose value is free text. They are always quoted and, by convention, come last.
_FREE_TEXT_FIELDS = {"error", "error_detail"}


class DocumentIndexerQueueService(QueueMultipleConsumer):
    def __init__(
        self,
        solr_conn: HTSolrConnection,
        queue_settings: QueueSettings,
        queue_connection: QueueConnection,
    ):
        """Initialize the Document Indexer Queue Service.
        :param solr_conn: The Solr connection for full-text indexing
        :param queue_settings: The object with the queue parameters
        :param queue_connection: An open connection; the caller closes it
        """
        # Call the parent class constructor that initializes the connection to the queue
        super().__init__(queue_settings, queue_connection)

        # How many times a message may be put back after Solr answered its own request with a 5xx
        self.retry_policy = RetryPolicy(queue_settings.max_retries)
        # Messages put back during the current batch, and consecutive batches that put some back
        self.retried_in_batch = 0
        self.consecutive_retry_batches = 0
        self.logger = logger.bind()
        self.handler = IndexerHandler(solr_conn, self.logger)

    @staticmethod
    def _message_key(message: dict[str, Any]) -> str:
        """Identify a message across redeliveries. Messages are Solr documents, so the id is in
        `id` (get_queue_message_id also checks `ht_id`). A message without an id is never retried:
        Solr rejects it with a 400, so it goes straight to the dead-letter queue.
        """
        return get_queue_message_id(message)

    def _exceeded_max_retries(self, message: dict[str, Any]) -> bool:
        """Record one more failed attempt for the message; True once it has used up its retries."""
        return self.retry_policy.record_failure(self._message_key(message))

    def _ack(self, message: dict[str, Any], delivery_tag: int, channel: Channel) -> None:
        self.retry_policy.clear(self._message_key(message))
        self.positive_acknowledge(channel, delivery_tag)

    def _backoff(self) -> None:
        """Wait before reading the next batch if this one put messages back, so a down Solr (or a
        message that keeps failing) is not hit in a tight loop. A clean batch resets the wait.
        """
        if self.retried_in_batch == 0:
            self.consecutive_retry_batches = 0
            return
        self.consecutive_retry_batches += 1
        delay = self.retry_policy.backoff_delay(self.consecutive_retry_batches)
        self.logger.info(
            "indexing_backoff",
            messages_put_back=self.retried_in_batch,
            consecutive_batches=self.consecutive_retry_batches,
            wait_seconds=delay,
        )
        # ASSUMPTION: heartbeat is 0 for the indexer (heartbeat in indexer_config.yml), so this long
        # blocking sleep cannot make the broker drop the connection. pika only answers heartbeats
        # while it is doing I/O. If the heartbeat is ever enabled (> 0), revisit this: sleep in
        # shorter steps, or with the connection's own sleep() so heartbeats keep being processed.
        time.sleep(delay)

    def _attempt_label(self, message: dict[str, Any]) -> str:
        return self.retry_policy.attempt_label(self._message_key(message))

    def _retry(
        self,
        message: dict[str, Any],
        delivery_tag: int,
        error: Exception,
        channel: Channel,
        counted: bool = False,
    ) -> None:
        """Leave a message on the original queue to be tried again; the message is not at fault.
        :param counted: True if this attempt counts towards max_retries (see _exceeded_max_retries)
        """
        fields: dict[str, object] = {
            "ht_id": get_queue_message_id(message),
            "failure_kind": classify_failure(error).value,
        }
        if counted:
            fields["attempt"] = self._attempt_label(message)
        self.logger.warning("message_retried", **fields, error=str(error))
        self.retried_in_batch += 1
        self.retry_message(channel, delivery_tag)

    def _dead_letter(
        self,
        message: dict[str, Any],
        delivery_tag: int,
        error: Exception,
        channel: Channel,
        reason: str = "bad_document",
    ) -> None:
        """Send a message that can never be indexed to the Dead Letter Queue.
        :param reason: bad_document, or retries_exhausted if it kept failing with a 5xx
        """
        self.retry_policy.clear(self._message_key(message))
        error_info = get_error_message_by_document("DocumentIndexerService", error, message)
        self.logger.error(
            "message_dead_lettered",
            ht_id=get_queue_message_id(message),
            reason=reason,
            queue=self.queue_manager.dead_letter_queue_name,
            failure_kind=classify_failure(error).value,
            error_detail=error_info,
        )
        self.dead_letter_message(channel, delivery_tag)

    def process_batch(self, batch: list[dict[str, Any]], delivery_tags: list[int]) -> bool:
        """Process a batch of messages from the queue.

        IndexerHandler decides what should happen to each message; each decision is applied
        before the handler moves on to the next document.

        :param batch: List of messages to process
        :param delivery_tags: List of delivery tags to acknowledge
        :return: True if every message was acknowledged, False otherwise
        """
        if self.channel is None:
            raise RuntimeError("Unable to establish a RabbitMQ channel")
        channel = self.channel
        self.retried_in_batch = 0

        messages = [
            QueueMessage(body, delivery_tag)
            for body, delivery_tag in zip(batch, delivery_tags, strict=True)
        ]
        all_acked = True
        for result in self.handler.handle_batch(messages):
            self._settle(result, channel)
            all_acked = all_acked and result.outcome is Outcome.ACK

        batch.clear()
        delivery_tags.clear()
        self._backoff()
        return all_acked

    def _settle(self, result: MessageResult, channel: Channel) -> None:
        """Ack, requeue or dead-letter one message according to the handler's decision."""
        message, delivery_tag = result.message.body, result.message.delivery_tag
        if result.outcome is Outcome.ACK:
            self._ack(message, delivery_tag, channel)
            return
        error = result.error
        if error is None:
            raise ValueError(f"A {result.outcome.name} result needs the error that caused it")
        match result.outcome:
            case Outcome.BACKOFF:
                self._retry(message, delivery_tag, error, channel)
            case Outcome.DEAD_LETTER:
                self._dead_letter(message, delivery_tag, error, channel)
            case Outcome.RETRY if self._exceeded_max_retries(message):
                self._dead_letter(message, delivery_tag, error, channel, reason="retries_exhausted")
            case Outcome.RETRY:
                self._retry(message, delivery_tag, error, channel, counted=True)


def start_service(
    solr_conn: HTSolrConnection, queue_settings: QueueSettings, queue_connection: QueueConnection
) -> bool:
    document_indexer_queue_service = DocumentIndexerQueueService(
        solr_conn, queue_settings, queue_connection
    )

    logger.info(f"Starting Document Indexer Service with queue: {queue_settings.queue_name}")
    # Start consuming messages from the queue
    return document_indexer_queue_service.start_consuming()


def main() -> None:
    parser = argparse.ArgumentParser()

    init_args_obj = IndexerServiceArguments(parser)

    queue_connection = QueueConnection(init_args_obj.queue_settings)
    try:
        consumed = start_service(
            init_args_obj.solr_conn, init_args_obj.queue_settings, queue_connection
        )
    finally:
        queue_connection.close()
    if not consumed:
        # The error was already logged by start_consuming; exit non-zero so the orchestrator restarts us
        logger.error("[!] Consumer stopped because of an error. Exiting")
        sys.exit(1)


if __name__ == "__main__":
    main()
