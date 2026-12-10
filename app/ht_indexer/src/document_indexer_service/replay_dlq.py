"""Move messages from the indexer's dead-letter queue back to the indexer queue.

Run it by hand once the cause of the failures is fixed (Solr back, document corrected):

    python -m document_indexer_service.replay_dlq --dry-run     # look first
    python -m document_indexer_service.replay_dlq --max 100     # replay up to 100 messages
    python -m document_indexer_service.replay_dlq               # replay everything

The queue name comes from indexer_config.yml. The RabbitMQ host, port, username and password come
from the RABBITMQ_HT_INDEXER_* environment variables.
"""

import argparse
import sys

from ht_queue_service.dead_letter_replay import replay_dead_letter_messages
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_manager import QueueManager
from ht_queue_service.queue_producer import QueueProducer
from ht_utils.ht_errors import HTError
from ht_utils.ht_logger import get_ht_logger
from pika.exceptions import AMQPError

from document_indexer_service.indexer_arguments import IndexerQueueSettings

logger = get_ht_logger(name=__name__)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Move messages from the indexer's dead-letter queue back to the indexer queue."
    )
    parser.add_argument(
        "--max", type=_positive_int, default=None, help="Replay at most this many messages."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show which messages would be replayed, without moving anything.",
    )
    args = parser.parse_args()

    # importlib.resources.files() is typed as Traversable, which typeshed doesn't declare as
    # PathLike -- but for these packages (regular installed directories, not zips) they are.
    queue_settings = IndexerQueueSettings()

    queue_connection: QueueConnection | None = None
    try:
        queue_connection = QueueConnection(queue_settings)
        channel = queue_connection.channel()
        if channel is None:
            logger.error("Unable to establish a RabbitMQ channel")
            sys.exit(1)
        queue_manager = QueueManager(queue_settings)
        # QueueProducer declares missing queues, so a missing dead-letter queue must fail first;
        # otherwise it is created and reported as empty. A dry run must not declare anything.
        channel.queue_declare(queue=queue_manager.dead_letter_queue_name, passive=True)
        producer = None if args.dry_run else QueueProducer(queue_settings, queue_connection)
        replay_dead_letter_messages(
            channel,
            queue_manager,
            producer,
            max_messages=args.max,
            dry_run=args.dry_run,
        )
    except (HTError, AMQPError) as error:
        # Details were logged where it failed; the message that failed is still in the DLQ
        logger.error(f"Replay stopped: {error}")
        sys.exit(1)
    finally:
        # Closing the connection closes its channels, so unacked messages return to their queue
        if queue_connection is not None:
            queue_connection.close()


if __name__ == "__main__":
    main()
