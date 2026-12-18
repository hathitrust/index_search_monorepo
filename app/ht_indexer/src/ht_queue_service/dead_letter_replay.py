import dataclasses
import json
from typing import Any

from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_utils import get_queue_message_id
from pika.adapters.thread_safe_connection import Channel
from pika.exceptions import AMQPError

from ht_queue_service.queue_manager import QueueManager
from ht_queue_service.queue_producer import (
    MessageSerializationError,
    MessageTooLargeError,
    PublishError,
    QueueProducer,
)

logger = get_ht_logger(name=__name__)


@dataclasses.dataclass(frozen=True)
class ReplaySummary:
    in_dead_letter_queue: int  # Messages in the dead-letter queue when the replay started
    replayed: int  # Messages moved back to the main queue (always 0 for a dry run)
    inspected: int  # Messages looked at (a dry run only looks)


def _parse(body: bytes) -> dict[str, Any] | None:  # Any: the document's fields vary
    """The message as a JSON object, or None when it is anything else."""
    try:
        message = json.loads(body)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def replay_dead_letter_messages(
    channel: Channel,
    queue_manager: QueueManager,
    producer: QueueProducer | None,
    max_messages: int | None = None,
    dry_run: bool = False,
) -> ReplaySummary:
    """Move messages from the dead-letter queue back to the main queue.

    Each message is published with the producer first, and acknowledged in the dead-letter queue
    only after publish_messages returns (RabbitMQ confirmed it). If anything fails in between, the
    message stays in the dead-letter queue. A message that is not a JSON object cannot be
    published: it is logged, left in the dead-letter queue, and the replay continues. A crash between the publish and the ack can leave a duplicate,
    which is harmless for indexing: Solr overwrites a document with the same id.

    Only as many messages as were in the dead-letter queue at the start are looked at, so a message
    that fails again and is dead-lettered again cannot keep the replay running forever.

    :param channel: An open RabbitMQ channel, used to read the dead-letter queue
    :param queue_manager: Gives the name of the dead-letter queue
    :param producer: Publishes to the main queue; may be None for a dry run
    :param max_messages: Replay at most this many messages (None means all of them)
    :param dry_run: Only report which messages would be replayed; leave the dead-letter queue as is
    :raises pika.exceptions.ChannelClosedByBroker: If the dead-letter queue does not exist
    :raises ValueError: If there is no producer and this is not a dry run
    :raises PublishError, MessageTooLargeError, MessageSerializationError: If publishing a message fails (it is left in place)
    """
    if producer is None and not dry_run:
        raise ValueError("A producer is required unless this is a dry run")
    dead_letter_queue = queue_manager.dead_letter_queue_name
    # passive=True: only look, never create the queue
    status = channel.queue_declare(queue=dead_letter_queue, passive=True)
    in_dead_letter_queue = status.method.message_count or 0
    limit = (
        in_dead_letter_queue if max_messages is None else min(in_dead_letter_queue, max_messages)
    )

    logger.info(
        "dlq_replay_started",
        queue=dead_letter_queue,
        in_dead_letter_queue=in_dead_letter_queue,
        limit=limit,
        dry_run=dry_run,
    )

    inspected = 0
    replayed = 0
    last_tag: int | None = None
    skipped_tags: list[int] = []
    for _ in range(limit):
        method_frame, _, body = channel.basic_get(queue=dead_letter_queue, auto_ack=False)
        # GetOk always carries a delivery_tag and body; pika-stubs types both Optional.
        if method_frame is None or method_frame.delivery_tag is None or body is None:
            break  # Someone else emptied the queue
        delivery_tag = method_frame.delivery_tag
        inspected += 1
        last_tag = delivery_tag
        # At runtime the body is bytes; pika-stubs types it as str.
        payload = body.encode() if isinstance(body, str) else body
        message = _parse(payload)
        # Messages are Solr documents, so the id for the logs is in `id`
        ht_id = "unknown_id" if message is None else get_queue_message_id(message)

        if dry_run:
            logger.info("dlq_replay_would_replay", ht_id=ht_id)
            continue

        if message is None:
            logger.error("dlq_replay_skipped_not_json", ht_id=ht_id)
            # Handed back messages that aren't JSON object after the loop: nacked now, basic_get would return it again
            skipped_tags.append(delivery_tag)
            continue

        assert producer is not None  # checked on entry; narrows the type for mypy
        try:
            producer.publish_messages(message)
        except (PublishError, MessageTooLargeError, MessageSerializationError, AMQPError) as error:
            # Leave this message in the dead-letter queue and stop. Log first, and do not let a
            # failing nack (e.g. the channel closed) hide the original error.
            logger.error("dlq_replay_failed", ht_id=ht_id, replayed=replayed, error=str(error))
            try:
                channel.basic_nack(delivery_tag=delivery_tag, requeue=True)
            except AMQPError as nack_error:
                # An unacknowledged message goes back to the queue when the channel closes anyway
                logger.warning("dlq_replay_nack_failed", error=str(nack_error))
            raise
        channel.basic_ack(delivery_tag=delivery_tag)
        replayed += 1
        logger.info("dlq_replay_message", ht_id=ht_id)

    if dry_run and last_tag is not None:
        # Hand every message we only looked at back to the dead-letter queue
        channel.basic_nack(delivery_tag=last_tag, multiple=True, requeue=True)

    for skipped_tag in skipped_tags:
        channel.basic_nack(delivery_tag=skipped_tag, requeue=True)

    logger.info(
        "dlq_replay_finished",
        in_dead_letter_queue=in_dead_letter_queue,
        inspected=inspected,
        replayed=replayed,
        dry_run=dry_run,
    )
    return ReplaySummary(
        in_dead_letter_queue=in_dead_letter_queue, replayed=replayed, inspected=inspected
    )
