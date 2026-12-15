import threading

import pika
from ht_utils.ht_errors import HTError
from ht_utils.ht_logger import get_ht_logger
from pika.adapters.thread_safe_connection import Channel, Connection
from pika.exceptions import AMQPConnectionError, ProbableAuthenticationError

from ht_queue_service.queue_settings import QueueSettings

logger = get_ht_logger(name=__name__)

# Calculate the maximum number of messages in the queue

# The average size of a document_generator message is 1.8 MB
# The average size of a document_retriever message is 0.16 MB

# The total disk space of the RabbitMQ server is 50 GB.
# 1 GB = 1024 MB, so 50 GB = 50 * 1024 MB = 51,200 MB.

# Let's calculate using 90% of the total disk space 51,200 MB * 0.90 = 46,080 MB
# The maximum number of document_generator messages in the queue is 46,080 MB / 1.8 MB = 25,600 messages
# The maximum number of document_retriever messages in the queue is 46,080 MB / 0.16 MB = 288,000 messages

# To set the maximum number of messages in the retriever queue, I'll set it to 200000 messages
MAX_DOCUMENT_IN_QUEUE = 200000  # 200000 is the maximum number of messages in the retriever queue


class QueueConnection:
    def __init__(self, queue_settings: QueueSettings):
        # Define credentials (user/password) as environment variables
        # Declaring the credentials needed for connection, such as host, port, username, password, and exchange.

        self.credentials = pika.PlainCredentials(
            username=queue_settings.username, password=queue_settings.password.get_secret_value()
        )
        self.host = queue_settings.host
        self.heartbeat = queue_settings.heartbeat
        self.max_message_size = queue_settings.max_message_size
        self.queue_connection: Connection | None = self._connect()

        # Thread-safe channel creation for multi-threaded environments
        self._channel_lock = threading.Lock()

    def _connect(self) -> Connection:
        """Establish a connection to the RabbitMQ server"""
        try:
            return Connection(
                pika.ConnectionParameters(
                    host=self.host,
                    credentials=self.credentials,
                    heartbeat=self.heartbeat,
                    # pika drops a connection on a message above 64 MiB unless told otherwise
                    max_inbound_message_body_size=self.max_message_size,
                    # pika-stubs 0.1.3 types this as numbers.Real, which mypy never matches to int/float;
                    # pika accepts a number of seconds
                    blocked_connection_timeout=300,  # type: ignore[arg-type]
                )
            )
        # pika.exceptions.AMQPConnectionError - Catch all the issue related to the AMQP
        # protocol (Advanced Message Queuing Protocol)
        # Something went wrong at the protocol level
        # pika.exceptions.ProbableAuthenticationError - Raised when the authentication fails
        except (ProbableAuthenticationError, AMQPConnectionError) as e:
            raise HTError(
                f"Could not connect to RabbitMQ at {self.host}. Please check your connection settings."
            ) from e
        except Exception as e:
            logger.error(f"Unexpected error while connecting to RabbitMQ: {e}")
            raise HTError(f"Could not connect to RabbitMQ at {self.host}.") from e

    def channel(self) -> Channel | None:
        """Create a thread-safe channel to RabbitMQ.
        Returns None if the connection is closed, and raises RuntimeError if channel creation fails.
        """
        with self._channel_lock:
            connection = self.queue_connection
            if connection is None or connection.is_closed:
                logger.error("RabbitMQ connection is not established or is closed.")
                return None

            try:
                channel = connection.channel()
            except Exception as error:
                logger.error(f"Failed to create channel: {error}", exc_info=True)
                raise RuntimeError(f"Failed to create channel: {error}") from error

            logger.info("Channel created successfully.")
            return channel

    def close(self) -> None:
        """Close the connection to the RabbitMQ server"""
        try:
            if self.queue_connection and not self.queue_connection.is_closed:
                self.queue_connection.close()
                logger.info("RabbitMQ connection closed.")
        except Exception as e:
            logger.warning(f"Error closing RabbitMQ connection: {e}")
        finally:
            # Set the connection to None to avoid using it after closing
            self.queue_connection = None
