import contextlib
import json
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, cast
from unittest.mock import create_autospec, patch

import pika.exceptions
import pytest
from conftest import QueueTestSettings
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_manager import QueueManager
from ht_queue_service.queue_producer import (
    MessageTooLargeError,
    PublishConnectionError,
    PublishError,
    PublishRefusedError,
    PublishUnroutableError,
    QueueProducer,
    _PublishChannel,
)
from ht_utils.ht_logger import get_ht_logger
from ht_utils.testing import assert_log_entry, capture_logs
from pika.adapters.thread_safe_connection import Channel

logger = get_ht_logger(name=__name__)

message = {"ht_id": "12345678", "ht_title": "Hello World", "ht_author": "John Doe"}
# Compute the message size as QueueProducer.publish_messages
MESSAGE_SIZE = len(json.dumps(message).encode("utf-8"))


class TestQueueProducer:
    """Test the QueueProducer class"""

    def test_producer_uses_given_queue_connection(self, queue_settings: QueueTestSettings) -> None:

        # Use create_autospec to create a realistic mock of QueueConnection that will raise an error if any unexpected methods are called
        # For this test, it ensures that connection.channel is available only after QueueConnection.channel() exists
        connection = create_autospec(QueueConnection, instance=True)
        channel = connection.channel.return_value

        with patch("ht_queue_service.queue_producer.QueueManager.is_ready", return_value=True):
            producer = QueueProducer(queue_settings, queue_connection=connection)

        connection.channel.assert_called_once_with()
        assert producer.channel.pika_channel is channel

    @pytest.mark.integration
    def test_queue_produce_one_message(self, make_producer: Callable[..., QueueProducer]) -> None:
        """Test publishing a single message to the queue and consuming it to verify."""

        producer_instance = make_producer()

        producer_instance.publish_messages(message)
        assert producer_instance.channel is not None
        method, _, body = producer_instance.channel.pika_channel.basic_get(
            queue=producer_instance.queue_manager.queue_name, auto_ack=False
        )

        assert method is not None
        assert body is not None
        assert json.loads(body) == message
        producer_instance.channel.pika_channel.basic_ack(delivery_tag=method.delivery_tag)

    @pytest.mark.integration
    def test_publish_invalid_message_raises_type_error(
        self, make_producer: Callable[..., QueueProducer]
    ) -> None:
        """Test non-serializable data - Invalid message format"""
        producer_instance = make_producer()

        class NonSerializable:
            pass

        with pytest.raises(TypeError):
            producer_instance.publish_messages({"ht_id": "123", "payload": NonSerializable()})


@pytest.mark.integration
@pytest.mark.parametrize(
    ("limit", "expectation", "published"),
    [
        pytest.param(
            MESSAGE_SIZE - 1,
            pytest.raises(MessageTooLargeError, match="exceeds max_message_size"),
            0,
            id="over-limit-not-published",
        ),
        pytest.param(MESSAGE_SIZE, contextlib.nullcontext(), 1, id="at-limit-published"),
    ],
)
def test_publish_messages_max_message_size_limits_what_is_published(
    make_producer: Callable[..., QueueProducer],
    limit: int,
    expectation: contextlib.AbstractContextManager[Any],
    published: int,
) -> None:
    """Check if the producer publishes a message only if its serialized size is less than or equal to max_message_size"""

    print(f"Making producer with max message size {limit}")
    producer = make_producer(max_message_size=limit)

    with expectation:
        producer.publish_messages(message)
    #           Case           │             limit             │           expectation           │        published
    # over-limit-not-published │ 1 byte below the message size │ must raise MessageTooLargeError │ 0 messages in the queue
    # at-limit-published       │ exactly the message size      │ must not raise                  │ 1 message in the queue

    for _ in range(20):
        total = producer.queue_manager.get_total_messages(producer.channel.pika_channel)
        if total == published:
            break
        time.sleep(0.1)
    assert total == published


@pytest.mark.integration
def test_publish_messages_published_logs_message_size(
    make_producer: Callable[..., QueueProducer],
) -> None:
    producer = make_producer()

    with capture_logs() as entries:
        producer.publish_messages(message)

        assert_log_entry(entries, size=MESSAGE_SIZE)


@pytest.mark.integration
@pytest.mark.parametrize(
    "queue_message",
    [
        pytest.param({"ht_id": "12345678"}, id="retriever-message-ht-id-key"),
        pytest.param({"id": "12345678"}, id="generator-solr-document-id-key"),
    ],
)
def test_publish_messages_published_logs_ht_id(
    make_producer: Callable[..., QueueProducer],
    queue_message: dict[str, str],
) -> None:
    producer = make_producer()

    with capture_logs() as entries:
        producer.publish_messages(queue_message)

    assert_log_entry(entries, ht_id="12345678")


@pytest.mark.integration
def test_publish_messages_serialization_failure_logs_ht_id_as_a_field(
    make_producer: Callable[..., QueueProducer],
) -> None:
    producer = make_producer()

    with capture_logs() as entries, pytest.raises(TypeError):
        producer.publish_messages({"id": "mdp.1", "not_json": object()})

    assert_log_entry(entries, event="Failed to serialize message", log_level="error", ht_id="mdp.1")


@pytest.mark.integration
def test_publish_messages_too_large_logs_ht_id_as_a_field(
    make_producer: Callable[..., QueueProducer],
) -> None:
    producer = make_producer(max_message_size=MESSAGE_SIZE - 1)

    with capture_logs() as entries, pytest.raises(MessageTooLargeError):
        producer.publish_messages({"id": "mdp.1", "text": "x" * MESSAGE_SIZE})

    assert_log_entry(
        entries,
        event="Message too large, not published",
        log_level="error",
        ht_id="mdp.1",
        limit=MESSAGE_SIZE - 1,
    )


class FakeChannel:
    """Stands in for a pika channel with publisher confirms: no broker needed.

    Synchronous mode: the broker reply is replayed inside basic_publish, through the callbacks
    the producer registered. `outcome` picks the reply:
      "ack"    Basic.Ack
      "nack"   Basic.Nack
      "return" Basic.Return, then Basic.Ack (what RabbitMQ sends for a mandatory unroutable publish)
      "none"   no reply (a lost confirm; the producer must time out)
    """

    is_closed = False  # a class default, so a subclass can turn it into a property

    def __init__(
        self,
        publish_error: Exception | None = None,
        confirm_error: Exception | None = None,
        outcome: str = "ack",
        return_callback_error: Exception | None = None,
    ) -> None:
        self.close_error: Exception | None = None
        self.close_calls: list[float | None] = []
        self.published = threading.Event()
        self.publish_error = publish_error
        self.confirm_error = confirm_error
        self.return_callback_error = return_callback_error
        self.outcome = outcome
        # True once confirm_delivery ran after add_on_return_callback, the order AC1 requires
        self.confirms_enabled_after_return_callback = False
        # It is a list that FakeChannel fills with the keyword arguments of every basic_publish call.
        # It lets a test check what the producer sent, since there is no broker to look at.
        self.publish_calls: list[dict[str, Any]] = []
        self._on_confirm: Callable[[Any], None] | None = None
        self._on_return: Callable[..., None] | None = None

    def confirm_delivery(
        self, ack_nack_callback: Callable[[Any], None], timeout: float = 10.0
    ) -> None:
        if self.confirm_error is not None:
            raise self.confirm_error
        self._on_confirm = ack_nack_callback
        self.confirms_enabled_after_return_callback = self._on_return is not None

    def basic_publish(self, **kwargs: Any) -> None:
        # Each entry is a dict such as {"exchange": ..., "routing_key": ..., "body": ...}
        self.publish_calls.append(kwargs)
        if self.publish_error is not None:
            raise self.publish_error
        self.published.set()
        self._replay_broker_reply()

    def add_on_return_callback(self, callback: Callable[..., None]) -> None:
        if self.return_callback_error is not None:
            raise self.return_callback_error
        self._on_return = callback

    def send_return(self) -> None:
        """Fire Basic.Return for the last publish, as pika's worker thread would."""
        assert self._on_return is not None
        published = self.publish_calls[-1]
        returned = pika.spec.Basic.Return(
            312, "NO_ROUTE", published["exchange"], published["routing_key"]
        )
        self._on_return(self, returned, published.get("properties"), published["body"])

    def send_ack(self) -> None:
        assert self._on_confirm is not None
        tag = len(self.publish_calls)
        self._on_confirm(pika.frame.Method(1, pika.spec.Basic.Ack(delivery_tag=tag)))

    def send_nack(self) -> None:
        assert self._on_confirm is not None
        tag = len(self.publish_calls)
        self._on_confirm(pika.frame.Method(1, pika.spec.Basic.Nack(delivery_tag=tag)))

    def _replay_broker_reply(self) -> None:
        """Replay the broker reply to the producer's callbacks, as if the broker had sent it."""
        if self.outcome == "return":
            self.send_return()
        if self.outcome in ("ack", "return"):
            self.send_ack()
        elif self.outcome == "nack":
            self.send_nack()

    def close(self, timeout: float | None = None) -> None:
        self.close_calls.append(timeout)
        if self.close_error is not None:
            raise self.close_error
        self.is_closed = True


def close_channel(producer: QueueProducer) -> None:
    """The main channel was closed before the publish."""
    cast(FakeChannel, producer.channel.pika_channel).is_closed = True


def start_another_publish(producer: QueueProducer) -> None:
    """A publish is already waiting for its confirm on the main channel."""
    producer.channel.begin()


@pytest.fixture
def make_fake_producer(
    queue_settings: QueueTestSettings,
) -> Callable[..., tuple[QueueProducer, FakeChannel, Any]]:
    """Build a producer with a fake channel and a mocked QueueConnection."""

    def _make(
        publish_error: Exception | None = None, outcome: str = "ack"
    ) -> tuple[QueueProducer, FakeChannel, Any]:
        channel = FakeChannel(publish_error, outcome=outcome)
        connection = create_autospec(QueueConnection, instance=True)
        connection.channel.return_value = channel
        with patch.object(QueueManager, "is_ready", return_value=True):
            producer = QueueProducer(queue_settings, queue_connection=connection)
        return producer, channel, connection.channel

    return _make


@pytest.fixture
def publish_in_background(
    make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
) -> Generator[tuple[FakeChannel, Future[None]]]:
    """Publish from a second thread and hand over once the producer is waiting for the broker."""
    producer, channel, _ = make_fake_producer(outcome="none")
    with (
        # the set_up_queue is patched because a second thread opens its own channel and declares the queue.
        patch.object(QueueManager, "set_up_queue"),
        patch("ht_queue_service.queue_producer.PUBLISH_CONFIRM_TIMEOUT", 3),
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        publishing = executor.submit(producer.publish_messages, message)
        assert channel.published.wait(timeout=2)
        yield channel, publishing


class TestPublishWithFakeChannel:
    def test_confirmed_publish_returns_and_is_mandatory(
        self, make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]]
    ) -> None:
        """Broker ack: publish_messages returns normally, after confirms were turned on."""
        producer, channel, _ = make_fake_producer()

        producer.publish_messages(message)

        assert channel.confirms_enabled_after_return_callback
        assert len(channel.publish_calls) == 1
        assert channel.publish_calls[0]["mandatory"] is True
        assert channel.publish_calls[0]["routing_key"] == producer.queue_manager.queue_name

    @pytest.mark.parametrize(
        ("pika_error", "expected_error"),
        [
            pytest.param(
                pika.exceptions.ChannelClosed(406, "PRECONDITION_FAILED"),
                PublishConnectionError,
                id="channel-closed",
            ),
            pytest.param(
                pika.exceptions.ConnectionClosed(320, "CONNECTION_FORCED"),
                PublishConnectionError,
                id="connection-closed",
            ),
            pytest.param(
                pika.exceptions.StreamLostError("socket"), PublishConnectionError, id="stream-lost"
            ),
            pytest.param(
                pika.exceptions.ChannelWrongStateError("closing"),
                PublishConnectionError,
                id="channel-wrong-state",
            ),
        ],
    )
    def test_publish_failure_raises_our_error_without_retry_or_reconnect(
        self,
        make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
        pika_error: Exception,
        expected_error: type[PublishError],
    ) -> None:
        """Test to check the errors raise from basic_publish"""
        producer, channel, get_channel = make_fake_producer(pika_error)

        with pytest.raises(expected_error) as raised:
            producer.publish_messages(message)

        assert type(raised.value) is expected_error
        assert raised.value.__cause__ is pika_error  # the pika error is kept as the cause only
        assert len(channel.publish_calls) == 1  # no retry
        assert get_channel.call_count == 1  # no reconnect: the channel was opened once, in __init__
        assert channel.close_calls == [5]  # the channel is retired

    @pytest.mark.parametrize(
        ("make_unusable", "expected_message"),
        [
            pytest.param(
                close_channel, "Channel closed before publish", id="closed-before-publish"
            ),
            pytest.param(
                # One publish in flight per channel: a second one must not share its confirm state
                start_another_publish,
                "Another publish is in flight on this channel",
                id="another-publish-in-flight",
            ),
        ],
    )
    def test_publish_messages_unusable_channel_raises_connection_error_without_publishing(
        self,
        make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
        make_unusable: Callable[[QueueProducer], None],
        expected_message: str,
    ) -> None:
        """Nothing is sent, nothing reconnects, and the channel is not retired: a publish in flight keeps it."""
        producer, channel, get_channel = make_fake_producer()
        make_unusable(producer)

        with (
            capture_logs() as entries,
            pytest.raises(PublishConnectionError, match=expected_message),
        ):
            producer.publish_messages(message)

        assert_log_entry(
            entries,
            event="Connection lost, message not published",
            log_level="error",
            ht_id=message["ht_id"],
        )

        assert channel.publish_calls == []
        assert get_channel.call_count == 1
        assert channel.close_calls == []

    @pytest.mark.parametrize(
        ("outcome", "expected_error", "expected_message"),
        [
            pytest.param(
                "nack",
                PublishRefusedError,
                "Message ht_id=12345678 was nacked by the broker",
                id="nack-refused",
            ),
            pytest.param(
                "return",
                PublishUnroutableError,
                "Message ht_id=12345678 was returned: no queue bound",
                id="return-unroutable",
            ),
        ],
    )
    def test_publish_messages_broker_outcome_raises_our_error(
        self,
        make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
        outcome: str,
        expected_error: type[PublishError],
        expected_message: str,
    ) -> None:
        """Test to check the errors raise from broker confirms (nack/return)"""
        producer, channel, get_channel = make_fake_producer(outcome=outcome)

        with pytest.raises(expected_error, match=expected_message):
            producer.publish_messages(message)

        assert len(channel.publish_calls) == 1  # no retry
        assert get_channel.call_count == 1  # no reconnect

    def test_publish_messages_after_unroutable_succeeds(
        self, make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]]
    ) -> None:
        """Test to check that the return callback does not leak to the next publish: each publish gets a new Future."""
        producer, channel, _ = make_fake_producer(outcome="return")
        with pytest.raises(PublishUnroutableError):
            producer.publish_messages(message)

        channel.outcome = "ack"
        producer.publish_messages(message)  # the return flag of the first publish must not leak

        assert len(channel.publish_calls) == 2

    def test_publish_messages_confirm_timeout_raises_connection_error(
        self, make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]]
    ) -> None:
        producer, _, _ = make_fake_producer(outcome="none")

        with (
            patch("ht_queue_service.queue_producer.PUBLISH_CONFIRM_TIMEOUT", 0.2),
            capture_logs() as entries,
            pytest.raises(PublishConnectionError),
        ):
            producer.publish_messages(message)

        assert_log_entry(
            entries,
            event="Publish outcome unknown, not retried",
            log_level="error",
            ht_id=message["ht_id"],
        )


@pytest.mark.parametrize(
    ("publish_error", "broken_outcome", "set_up_results"),
    [
        pytest.param(
            pika.exceptions.ChannelClosed(406, "PRECONDITION_FAILED"),
            "ack",
            [None, None],
            id="publish-fails",
        ),
        pytest.param(None, "ack", [TimeoutError("timed out"), None], id="set-up-timeout"),
        pytest.param(None, "none", [None, None], id="outcome-unknown"),
    ],
)
def test_thread_channel_is_dropped_after_a_failure_and_opened_again_next_time(
    make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
    publish_error: Exception | None,
    broken_outcome: str,
    set_up_results: list[Exception | None],
) -> None:
    """A broken, half set up or retired thread channel must not be reused by that thread."""
    producer, _, get_channel = make_fake_producer()
    broken = FakeChannel(publish_error, outcome=broken_outcome)
    healthy = FakeChannel()
    get_channel.side_effect = [broken, healthy]
    results: list[str] = []

    def publish_twice() -> None:
        for _ in range(2):
            try:
                producer.publish_messages(message)
                results.append("published")
            except PublishConnectionError:
                results.append("connection-error")

    with (
        patch.object(QueueManager, "set_up_queue", side_effect=set_up_results),
        patch("ht_queue_service.queue_producer.PUBLISH_CONFIRM_TIMEOUT", 0.2),
    ):
        worker = threading.Thread(target=publish_twice)
        worker.start()
        worker.join()

    assert results == ["connection-error", "published"]
    assert len(healthy.publish_calls) == 1


def test_thread_channel_that_cannot_be_opened_raises_publish_connection_error(
    make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
) -> None:
    """QueueConnection.channel wraps pika errors in RuntimeError: callers still get our type."""
    producer, _, get_channel = make_fake_producer()
    get_channel.side_effect = RuntimeError("Failed to create channel: boom")
    errors: list[Exception] = []

    def publish() -> None:
        try:
            producer.publish_messages(message)
        except Exception as err:
            errors.append(err)

    worker = threading.Thread(target=publish)
    worker.start()
    worker.join()

    assert len(errors) == 1
    assert type(errors[0]) is PublishConnectionError
    assert isinstance(errors[0].__cause__, RuntimeError)


def test_publish_messages_two_threads_resolve_their_own_confirms(
    make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
) -> None:
    """Each thread waits on its own channel's confirm: a nack for one thread does not answer the other."""
    producer, _, get_channel = make_fake_producer()
    first, second = FakeChannel(outcome="none"), FakeChannel(outcome="none")
    get_channel.side_effect = [first, second]

    with (
        patch.object(QueueManager, "set_up_queue"),
        patch(
            "ht_queue_service.queue_producer.PUBLISH_CONFIRM_TIMEOUT", 3
        ),  # a regression fails, not hangs
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        first_publish = executor.submit(producer.publish_messages, message)
        assert first.published.wait(timeout=2)
        second_publish = executor.submit(producer.publish_messages, message)
        assert second.published.wait(timeout=2)  # both publishes are now waiting

        second.send_nack()
        first.send_ack()

        assert first_publish.result(timeout=2) is None
        assert isinstance(second_publish.exception(timeout=2), PublishRefusedError)


def test_publish_messages_blocks_until_ack(
    publish_in_background: tuple[FakeChannel, Future[None]],
) -> None:
    channel, publishing = publish_in_background
    with pytest.raises(TimeoutError):
        publishing.result(timeout=0.2)  # no reply yet: publish_messages must still be waiting

    channel.send_ack()

    assert publishing.result(timeout=2) is None


def test_publish_messages_return_before_ack_raises_unroutable(
    publish_in_background: tuple[FakeChannel, Future[None]],
) -> None:
    channel, publishing = publish_in_background

    channel.send_return()
    channel.send_ack()

    with pytest.raises(PublishUnroutableError):
        publishing.result(
            timeout=2
        )  # The short timeout stops a failing test from hanging for 30 s.


def test_publish_messages_channel_closes_while_waiting_raises_connection_error(
    publish_in_background: tuple[FakeChannel, Future[None]],
) -> None:
    channel, publishing = publish_in_background

    with capture_logs() as entries:
        channel.is_closed = True  # closed after basic_publish, and no reply will come
        with pytest.raises(PublishConnectionError):
            # timeout=1 enforces the 1-second requirement.
            # If the producer waited for the full confirm timeout, result would raise TimeoutError and the test would fail.
            publishing.result(timeout=1)

    assert_log_entry(
        entries,
        event="Publish outcome unknown, not retried",
        log_level="error",
        ht_id=message["ht_id"],
    )


class TestProducerStartup:
    """Errors while the producer is built must also be our own type, never pika's or RuntimeError."""

    @pytest.mark.parametrize(
        (
            "channel_error",
            "confirm_error",
            "return_callback_error",
            "set_up_error",
            "expected_message",
        ),
        [
            pytest.param(
                RuntimeError("Failed to create channel"),
                None,
                None,
                None,
                "Unable to establish a RabbitMQ channel",
                id="channel-runtime-error",
            ),
            pytest.param(
                None,
                pika.exceptions.ChannelWrongStateError("closing"),
                None,
                None,
                "Unable to enable publisher confirms: closing",
                id="confirm-fails",
            ),
            pytest.param(
                None,
                TimeoutError("confirm_delivery timed out"),
                None,
                None,
                "Unable to enable publisher confirms: confirm_delivery timed out",
                id="confirm-timeout",
            ),
            pytest.param(
                None,
                None,
                pika.exceptions.ChannelWrongStateError("closing"),
                None,
                "Unable to enable publisher confirms: closing",
                id="return-callback-raises",
            ),
            pytest.param(
                None,
                None,
                None,
                pika.exceptions.ChannelClosedByBroker(406, "PRECONDITION_FAILED"),
                "Unable to set up the queue",
                id="set-up-fails",
            ),
            pytest.param(
                pika.exceptions.AMQPConnectionError("refused"),
                None,
                None,
                None,
                "Unable to set up the queue",
                id="connection-refused",
            ),
        ],
    )
    def test_startup_failure_raises_publish_connection_error(
        self,
        queue_settings: QueueTestSettings,
        channel_error: Exception | None,
        confirm_error: Exception | None,
        return_callback_error: Exception | None,
        set_up_error: Exception | None,
        expected_message: str,
    ) -> None:
        channel = FakeChannel(
            confirm_error=confirm_error, return_callback_error=return_callback_error
        )
        connection = create_autospec(QueueConnection, instance=True)
        connection.channel.return_value = channel
        connection.channel.side_effect = channel_error  # None keeps return_value

        with (
            patch.object(QueueManager, "is_ready", return_value=set_up_error is None),
            patch.object(QueueManager, "set_up_queue", side_effect=set_up_error),
            pytest.raises(PublishConnectionError, match=expected_message) as raised,
        ):
            QueueProducer(queue_settings, queue_connection=connection)

        assert raised.value.__cause__ is not None

    @pytest.mark.parametrize(
        "failing_method",
        [
            pytest.param("is_ready", id="is-ready-timeout"),
            pytest.param("set_up_queue", id="set-up-timeout"),
        ],
    )
    def test_startup_setup_timeout_raises_publish_connection_error(
        self, queue_settings: QueueTestSettings, failing_method: str
    ) -> None:
        connection = create_autospec(QueueConnection, instance=True)
        connection.channel.return_value = FakeChannel()

        with (
            patch.object(QueueManager, "is_ready", return_value=False),
            patch.object(QueueManager, "set_up_queue"),
            patch.object(QueueManager, failing_method, side_effect=TimeoutError("timed out")),
            pytest.raises(PublishConnectionError, match="Unable to set up the queue") as raised,
        ):
            QueueProducer(queue_settings, queue_connection=connection)

        assert isinstance(raised.value.__cause__, TimeoutError)


@pytest.mark.parametrize(
    "send_late_confirm",
    [
        pytest.param(FakeChannel.send_ack, id="late-ack"),
        pytest.param(FakeChannel.send_nack, id="late-nack"),
    ],
)
def test_retired_channel_late_confirm_is_ignored(
    send_late_confirm: Callable[[FakeChannel], None],
) -> None:
    """A confirm after retirement answers nobody: the caller already got PublishConnectionError."""
    channel = FakeChannel(outcome="none")
    publish_channel = _PublishChannel(cast(Channel, channel))
    publish_channel.enable_confirms()
    abandoned = publish_channel.begin()
    publish_channel.retire()

    send_late_confirm(channel)

    assert not abandoned.done()


class AckWhileGivingUpChannel(FakeChannel):
    """The broker's ack lands just as the producer checks is_closed to decide to give up."""

    @property
    def is_closed(self) -> bool:  # type: ignore[override]  # a read-only stand-in for the attribute

        self.send_ack()
        return False


def test_await_outcome_confirm_racing_timeout_resolves_once() -> None:
    """An ack that lands as the wait gives up is the outcome, and the channel is not retired."""
    channel = AckWhileGivingUpChannel(outcome="none")
    publish_channel = _PublishChannel(cast(Channel, channel))
    publish_channel.enable_confirms()
    pending = publish_channel.begin()

    with patch("ht_queue_service.queue_producer.PUBLISH_CONFIRM_TIMEOUT", 0):
        outcome = publish_channel.await_outcome(pending)

    assert (outcome, channel.close_calls) == ("ack", [])


@pytest.mark.parametrize(
    ("close_error", "expected_warnings"),
    [
        pytest.param(None, [], id="close-succeeds"),
        pytest.param(
            RuntimeError("connection closed"), ["Error closing a retired channel"], id="close-fails"
        ),
    ],
)
def test_retire_closes_channel_with_bounded_timeout(
    close_error: Exception | None, expected_warnings: list[str]
) -> None:
    """Test if a close channel is retired. The close is bounded to 5 s, and its errors are logged and swallowed."""
    channel = FakeChannel()
    channel.close_error = close_error

    with capture_logs() as entries:
        _PublishChannel(cast(Channel, channel)).retire()  # must not raise, even if close() does

    assert channel.close_calls == [5]
    assert [e["event"] for e in entries if e["log_level"] == "warning"] == expected_warnings


def test_publish_messages_main_thread_after_unknown_outcome_raises_connection_error(
    make_fake_producer: Callable[..., tuple[QueueProducer, FakeChannel, Any]],
) -> None:
    """Test the main thread after an unknown outcome. The next publish fails and sends nothing, even if the close failed"""

    producer, channel, _ = make_fake_producer(outcome="none")
    channel.close_error = RuntimeError("close failed")  # stays open: only retirement can stop it
    with (
        patch("ht_queue_service.queue_producer.PUBLISH_CONFIRM_TIMEOUT", 0.2),
        pytest.raises(PublishConnectionError),
    ):
        producer.publish_messages(message)
    channel.outcome = "ack"  # stands for the late ack of the first publish

    with pytest.raises(PublishConnectionError):
        producer.publish_messages(message)

    assert len(channel.publish_calls) == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    ("closed_before_publish", "expected_log"),
    [
        pytest.param(True, "Connection lost, message not published", id="closed-before-publish"),
        pytest.param(False, "Publish outcome unknown, not retried", id="closed-while-waiting"),
    ],
)
def test_publish_messages_lost_connection_raises_and_does_not_reconnect(
    make_producer: Callable[..., QueueProducer],
    closed_before_publish: bool,
    expected_log: str,
) -> None:
    """Against RabbitMQ: a really closed connection is detected, logged by when it closed, and never reopened."""
    producer = make_producer()
    if closed_before_publish:
        producer.queue_connection.close()
        lose_connection: contextlib.AbstractContextManager[Any] = contextlib.nullcontext()
    else:
        # basic_publish sends nothing and drops the connection, so no confirm can beat the closure
        lose_connection = patch.object(
            Channel, "basic_publish", side_effect=lambda **_: producer.queue_connection.close()
        )
    started = time.monotonic()

    with (
        lose_connection,
        patch.object(QueueConnection, "channel") as open_channel,
        capture_logs() as entries,
        pytest.raises(PublishConnectionError),
    ):
        producer.publish_messages(message)

    assert time.monotonic() - started < 1  # seen through is_closed, not PUBLISH_CONFIRM_TIMEOUT
    assert_log_entry(entries, event=expected_log, log_level="error", ht_id=message["ht_id"])
    open_channel.assert_not_called()  # no reconnect


@pytest.mark.integration
def test_publish_messages_unroutable_raises_instead_of_losing_the_message(
    make_producer: Callable[..., QueueProducer],
) -> None:
    """Against RabbitMQ: with the binding removed, mandatory=True makes the broker return the message."""
    producer = make_producer()
    manager = producer.queue_manager
    assert producer.channel is not None
    producer.channel.pika_channel.queue_unbind(
        queue=manager.queue_name,
        exchange=manager.main_exchange_name,
        routing_key=manager.queue_name,
    )

    try:
        with pytest.raises(PublishUnroutableError):
            producer.publish_messages(message)
    finally:
        producer.channel.pika_channel.queue_bind(
            queue=manager.queue_name,
            exchange=manager.main_exchange_name,
            routing_key=manager.queue_name,
        )
