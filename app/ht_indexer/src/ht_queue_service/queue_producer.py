import json
import threading
import time
from concurrent.futures import Future
from typing import Any, Literal

import pika.exceptions
from ht_utils.ht_errors import HTError
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_utils import get_queue_message_id
from pika.adapters.thread_safe_connection import Channel

from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_manager import QueueManager
from ht_queue_service.queue_settings import QueueSettings

logger = get_ht_logger(name=__name__)

DELIVERY_MODE_PERSISTENT = 2  # Make message persistent
PUBLISH_CONFIRM_TIMEOUT = 30.0  # seconds; no confirm in this time means the outcome is unknown
CHANNEL_CLOSE_TIMEOUT = 5.0  # seconds to wait when closing a retired channel
CLOSED_POLL_INTERVAL = 0.5  # seconds; detects a closed channel within 1 s.

PublishOutcome = Literal["ack", "nack", "returned"]


class MessageSerializationError(HTError):
    """The message cannot be serialized to JSON; it is not published. The original error is the cause."""


class MessageTooLargeError(HTError):
    """The serialized message is larger than QueueSettings.max_message_size; it is not published."""


class PublishError(HTError):
    """Base class for publish failures. Callers catch our types, never pika's."""


class PublishRefusedError(PublishError):
    """The broker nacked the message (for example, a disk alarm or an internal error)."""


class PublishUnroutableError(PublishError):
    """The broker returned the message because no queue is bound to receive it."""


class PublishConnectionError(PublishError):
    """The connection or channel was lost while publishing. The producer does not reconnect:
    the caller should count the item as failed and exit so the orchestrator restarts the process."""


class _UnknownOutcomeError(PublishConnectionError):
    """No confirm arrived for a published message: the broker may or may not have it."""


class _PublishChannel:
    """A channel plus its publisher-confirm state.

    pika calls on_return and on_confirm on the channel's worker thread; publish_messages waits on a
    Future in the caller's thread, so the state is guarded by a lock. begin() allows one publish in
    flight per channel, so no delivery tags are needed. Both callbacks share the worker thread, so
    on_return runs before the on_confirm of the same message.
    """

    def __init__(self, channel: Channel) -> None:
        self.pika_channel = channel  # the pika channel; QueueManager and the tests use it directly
        self._lock = threading.Lock()  # callbacks and the caller touch the state below
        self._pending: Future[PublishOutcome] | None = None
        self._returned = False
        self._retired = False

    def enable_confirms(self) -> None:
        # add_on_return_callback only schedules the registration on the IOLoop and logs a failure there.
        # The blocking confirm_delivery() runs on that IOLoop after it, so a dead channel makes it raise.
        self.pika_channel.add_on_return_callback(self._on_return)
        self.pika_channel.confirm_delivery(self._on_confirm)

    def begin(self) -> Future[PublishOutcome]:
        """Call before basic_publish: a new Future per publish, so an old outcome can never be reused."""
        with self._lock:
            if self._retired:
                raise PublishConnectionError("Channel retired after an unknown publish outcome")
            if self._pending is not None and not self._pending.done():
                # Without delivery tags, a second publish could take the first one's confirm
                raise PublishConnectionError("Another publish is in flight on this channel")
            self._returned = False
            self._pending = Future()
            return self._pending

    def _on_return(
        self, channel: Any, method: Any, properties: Any, body: bytes
    ) -> None:  # Any: untyped pika
        # The Basic.Ack that follows an unroutable publish is not proof the message reached a queue
        with self._lock:
            self._returned = True

    def _on_confirm(self, method_frame: Any) -> None:  # Any: pika frame type is untyped
        with self._lock:
            pending = self._pending
            if self._retired or pending is None or pending.done():
                return  # a confirmation nobody is waiting for
            # The Basic.Ack or Basic.Nack that follows a publish is proof the message reached the broker.
            if isinstance(method_frame.method, pika.spec.Basic.Nack):
                pending.set_result("nack")
            elif self._returned:
                pending.set_result("returned")
            else:
                pending.set_result("ack")

    def await_outcome(self, future: Future[PublishOutcome]) -> PublishOutcome:
        deadline = time.monotonic() + PUBLISH_CONFIRM_TIMEOUT
        while True:
            try:
                return future.result(timeout=CLOSED_POLL_INTERVAL)
            except TimeoutError:
                # A dead connection fires no callback, so poll the channel instead of waiting out the timeout
                if self.pika_channel.is_closed or time.monotonic() > deadline:
                    with self._lock:
                        # A confirm that won the race is the outcome; otherwise none is accepted after this
                        if future.done():
                            return future.result()
                        self._retired = True
                    self._close()
                    raise _UnknownOutcomeError(
                        "No broker confirm: channel closed or timed out"
                    ) from None

    def retire(self) -> None:
        """Never use this channel again: a late confirm must not answer another publish."""
        with self._lock:
            self._retired = True
        self._close()

    def _close(self) -> None:
        try:
            # Outside the lock: close() runs queued callbacks, and they take the lock
            self.pika_channel.close(timeout=CHANNEL_CLOSE_TIMEOUT)
        except Exception as err:  # the connection may be gone; the channel is abandoned either way
            logger.warning("Error closing a retired channel", error=str(err))


class QueueProducer:
    """
    This producer:
    - Opens its channels on the given `QueueConnection` and ensures the target queue/exchange
      are declared and ready via `QueueManager`.
    - Owns one channel per thread: the main thread uses `self.channel`, every other thread
      opens its own on first publish. A channel has one publish in flight at a time.
    - Makes published messages persistent (delivery mode = 2) and JSON-encodes payloads.
    - Turns on publisher confirms and publishes with `mandatory=True`, so a nacked or
      unroutable message raises instead of being lost silently.
    - Never reconnects: a lost connection raises `PublishConnectionError`.

    Attributes:
        queue_connection: The connection the producer's channels are opened on.
        channel: The main thread's channel. After an unknown publish outcome it stays retired.
        _thread_local: Thread-local storage where per-thread channels are cached.
        queue_manager: Manages queue/exchange declaration and readiness checks.

    Notes:
        - Publishing is not retried. It raises `PublishRefusedError` (nack),
          `PublishUnroutableError` (returned) or `PublishConnectionError` (connection lost
          or outcome unknown). Messages that cannot be serialized raise
          `MessageSerializationError` and oversized messages raise `MessageTooLargeError`,
          both before any publish attempt.
    """

    def __init__(self, queue_settings: QueueSettings, queue_connection: QueueConnection) -> None:
        """
        Initialize the producer and ensure the queue infrastructure is ready.

        :param queue_settings: queue configuration object containing queue_name, main_exchange_name,
        exchange_type, durable, and arguments.
        :param queue_connection: An open QueueConnection; the producer does not close it.
        :raises PublishConnectionError: when the channel, publisher confirms or the queue
            cannot be set up.
        """
        self.queue_connection = queue_connection

        try:
            self.channel = self._open_channel()
            self._thread_local = threading.local()
            self.queue_manager = QueueManager(queue_settings)

            if not self.queue_manager.is_ready(self.channel.pika_channel):
                logger.warning("Queue setup not ready. Initializing channel and setup.")
                # is_ready() leaves the channel closed when the queue is missing: open a new one
                self.channel = self._open_channel()
                self.queue_manager.set_up_queue(self.channel.pika_channel)
        except (pika.exceptions.AMQPError, TimeoutError) as err:
            raise PublishConnectionError(f"Unable to set up the queue: {err}") from err

    def _open_channel(self) -> _PublishChannel:
        """Open a channel with publisher confirms turned on.

        :raises PublishConnectionError: when the channel cannot be opened or confirms cannot be
            enabled. `QueueConnection` wraps pika errors in `RuntimeError`.
        """
        try:
            channel = self.queue_connection.channel()
        except RuntimeError as err:
            raise PublishConnectionError(f"Unable to establish a RabbitMQ channel: {err}") from err
        if channel is None:
            raise PublishConnectionError("Unable to establish a RabbitMQ channel")
        publish_channel = _PublishChannel(channel)
        try:
            publish_channel.enable_confirms()
        except (pika.exceptions.AMQPError, TimeoutError) as err:
            raise PublishConnectionError(f"Unable to enable publisher confirms: {err}") from err
        return publish_channel

    def _discard_thread_channel(self) -> None:
        """Forget this thread's channel after a failure, so the next publish opens a fresh one
        instead of failing forever on a closed channel. This is not a reconnect: if the
        connection is gone, opening the channel raises PublishConnectionError.
        This is applied to non-main threads only; the main thread's channel stays retired or closed.
        """
        if threading.current_thread() is not threading.main_thread():
            self._thread_local.channel = None

    def _get_thread_channel(self) -> _PublishChannel:
        """Return this thread's channel, opening and setting one up on a non-main thread's first use."""
        if threading.current_thread() is threading.main_thread():
            return self.channel

        channel: _PublishChannel | None = getattr(self._thread_local, "channel", None)
        if channel is None:
            channel = self._open_channel()
            try:
                self.queue_manager.set_up_queue(channel.pika_channel)
            except (pika.exceptions.AMQPError, TimeoutError) as err:
                raise PublishConnectionError(f"Unable to set up the queue: {err}") from err
            # Cached only once set up: after a failure the next publish starts with a new channel
            self._thread_local.channel = channel
        return channel

    def publish_messages(self, queue_message: dict[str, Any]) -> None:
        # TODO: Define a dataclass for the queue message to ensure type safety and validation

        """
        Serialize and publish the message using thread-safe channel management.

        Behaviour:
         - Serializes the message to JSON before any channel work. A serialization error is
           raised as `MessageSerializationError` without a retry.
         - If the serialized message is larger than `queue_manager.max_message_size`, raises
           `MessageTooLargeError` before contacting the broker.
         - Publishes with `mandatory=True` on a channel with publisher confirms, and returns
           only after the broker confirms. There is no retry and no reconnect.
        :param queue_message: The message to be published should be a dictionary.
        :return: None

        :raises MessageSerializationError: when the message cannot be serialized to JSON (the cause is the
            original TypeError or ValueError).
        :raises MessageTooLargeError: when the serialized body exceeds `max_message_size`.
        :raises PublishRefusedError: when the broker nacks the message.
        :raises PublishUnroutableError: when the broker returns the message (no binding).
        :raises PublishConnectionError: when unknown outcome (timeout), retired channel, another publish in flight,
            and failed channel or queue setup.
        :raises UnexpectedError: retire the channel and propagate unchanged.
        """

        ht_id = get_queue_message_id(queue_message)

        try:
            body = json.dumps(queue_message).encode("utf-8")
        except (TypeError, ValueError) as json_err:
            logger.error(
                "Failed to serialize message",
                ht_id=ht_id,
                error=str(json_err),
                exc_info=True,
            )
            raise MessageSerializationError(
                f"Message ht_id={ht_id} cannot be serialized to JSON: {json_err}"
            ) from json_err

        size = len(body)
        limit = self.queue_manager.max_message_size
        if size > limit:
            # Logged as fields so a search on ht_id finds this failure too (ETT-2018)
            logger.error(
                "Message too large, not published",
                ht_id=ht_id,
                size=size,
                limit=limit,
            )
            raise MessageTooLargeError(
                f"Message ht_id={ht_id} size {size} bytes exceeds max_message_size {limit} bytes; not published"
            )
        publish_channel: _PublishChannel | None = None
        try:
            publish_channel = self._get_thread_channel()
            if publish_channel.pika_channel.is_closed:
                raise PublishConnectionError(
                    f"Channel closed before publish (queue: {self.queue_manager.queue_name}), ht_id={ht_id}"
                )

            outcome_future = publish_channel.begin()

            # Only schedules the write on pika's IOLoop thread: nothing is confirmed when it returns.
            # mandatory=True makes the broker return a message no queue is bound to receive.
            publish_channel.pika_channel.basic_publish(
                exchange=self.queue_manager.main_exchange_name,
                routing_key=self.queue_manager.queue_name,
                body=body,
                properties=pika.BasicProperties(
                    delivery_mode=DELIVERY_MODE_PERSISTENT, content_type="application/json"
                ),  # make a message persistent
                mandatory=True,
            )
            # Blocks until the broker confirms, the channel closes or PUBLISH_CONFIRM_TIMEOUT passes
            outcome = publish_channel.await_outcome(outcome_future)
        except _UnknownOutcomeError as err:
            self._discard_thread_channel()
            logger.error(
                "Publish outcome unknown, not retried",
                ht_id=ht_id,
                error=str(err),
            )
            raise
        except PublishConnectionError as err:
            self._discard_thread_channel()
            logger.error("Connection lost, message not published", ht_id=ht_id, error=str(err))
            raise
        except pika.exceptions.AMQPError as err:
            if publish_channel is not None:
                publish_channel.retire()
            self._discard_thread_channel()
            # ChannelClosed, ConnectionClosed, StreamLostError, ChannelWrongStateError, ...
            logger.error(
                "Connection lost, message not published",
                ht_id=ht_id,
                queue=self.queue_manager.queue_name,
                error=str(err),
            )
            raise PublishConnectionError(
                f"Connection lost publishing ht_id={ht_id}: {err}"
            ) from err
        except Exception:
            if publish_channel is not None:
                publish_channel.retire()
            self._discard_thread_channel()
            logger.error("Publish failed unexpectedly", ht_id=ht_id, exc_info=True)
            raise

        if outcome == "returned":
            logger.error(
                "Message returned by the broker, not published",
                ht_id=ht_id,
                queue=self.queue_manager.queue_name,
            )
            raise PublishUnroutableError(f"Message ht_id={ht_id} was returned: no queue bound")

        if outcome == "nack":
            logger.error(
                "Message nacked by the broker, not published",
                ht_id=ht_id,
                queue=self.queue_manager.queue_name,
            )
            raise PublishRefusedError(f"Message ht_id={ht_id} was nacked by the broker")

        logger.info(
            "published_message",
            ht_id=ht_id,
            queue=self.queue_manager.queue_name,
            size=size,
        )

    def close(self) -> None:
        """Close the producer's channel. The connection is left open: it may be shared, so its
        owner closes it. Channels opened by other threads go down with the connection."""
        if self.channel.pika_channel.is_open:
            self.channel.retire()  # retire() closes the channel with a timeout, ignores errors, so no try needed
