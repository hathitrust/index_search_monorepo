import json
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pika
import pytest
from conftest import ConcreteQueueConsumer, QueueTestSettings, close_channel_and_connection
from ht_queue_service.dead_letter_replay import ReplaySummary, replay_dead_letter_messages
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_producer import (
    MessageSerializationError,
    MessageTooLargeError,
    PublishConnectionError,
    PublishRefusedError,
    PublishUnroutableError,
    QueueProducer,
)
from ht_utils.testing import assert_log_entry, capture_logs
from pika.adapters.thread_safe_connection import Channel


def _body(ht_id: str) -> bytes:
    return json.dumps({"id": ht_id}).encode()


class FakeChannel:
    """A RabbitMQ channel whose dead-letter queue is a list, for the replay tests.

    `dead_letters` are the bodies waiting in the dead-letter queue. A message that was read with
    basic_get stays "unacked" until it is acked, or nacked with requeue (then it goes back to the
    front of `dead_letters`). Delivery tags are 1, 2, 3... for every message read.

    :param nack_error: Error raised by basic_nack, like a channel that has closed
    """

    def __init__(self, dead_letters: list[bytes], nack_error: Exception | None = None) -> None:
        self.dead_letters = list(dead_letters)
        self.nack_error = nack_error
        self.acked: list[int] = []
        self.get_count = 0
        self.unacked: dict[int, bytes] = {}
        self._next_tag = 1

    def queue_declare(self, queue: str, passive: bool = False) -> SimpleNamespace:
        return SimpleNamespace(method=SimpleNamespace(message_count=len(self.dead_letters)))

    def basic_get(
        self, queue: str, auto_ack: bool = False
    ) -> tuple[SimpleNamespace | None, None, bytes | None]:
        self.get_count += 1
        if not self.dead_letters:
            return None, None, None
        delivery_tag = self._next_tag
        self._next_tag += 1
        body = self.dead_letters.pop(0)
        self.unacked[delivery_tag] = body
        return SimpleNamespace(delivery_tag=delivery_tag), None, body

    def basic_ack(self, delivery_tag: int) -> None:
        del self.unacked[delivery_tag]
        self.acked.append(delivery_tag)

    def basic_nack(self, delivery_tag: int, multiple: bool = False, requeue: bool = True) -> None:
        if self.nack_error is not None:
            raise self.nack_error
        tags = sorted(
            t for t in self.unacked if (t <= delivery_tag if multiple else t == delivery_tag)
        )
        returned = [self.unacked.pop(tag) for tag in tags]
        if requeue:
            self.dead_letters[0:0] = returned


class FakeProducer:
    """The replay's view of QueueProducer: it records each message, or raises our publish error.

    :param publish_errors: Maps the number of a publish_messages call (1 is the first) to its error
    :param dead_letter_again: Every published message fails again and returns to this dead-letter queue
    """

    def __init__(
        self,
        publish_errors: dict[int, Exception] | None = None,
        dead_letter_again: FakeChannel | None = None,
    ) -> None:
        self.publish_errors = publish_errors or {}
        self.dead_letter_again = dead_letter_again
        self.published: list[dict[str, Any]] = []
        self._publish_count = 0

    def publish_messages(self, queue_message: dict[str, Any]) -> None:
        self._publish_count += 1
        if error := self.publish_errors.get(self._publish_count):
            raise error
        self.published.append(queue_message)
        if self.dead_letter_again is not None:
            self.dead_letter_again.dead_letters.append(json.dumps(queue_message).encode())


def _queue_manager() -> MagicMock:
    return MagicMock(dead_letter_queue_name="indexer_queue_dlq")


def _replay(
    channel: FakeChannel, producer: FakeProducer | None = None, **options: Any
) -> ReplaySummary:
    return replay_dead_letter_messages(
        cast(Channel, channel),
        _queue_manager(),
        cast(QueueProducer, producer or FakeProducer()),
        **options,
    )


def test_replay_publishes_to_the_main_queue_then_acknowledges_the_dead_letter() -> None:
    channel = FakeChannel([_body("a"), _body("b")])
    producer = FakeProducer()

    summary = _replay(channel, producer)

    assert summary.replayed == 2
    assert producer.published == [{"id": "a"}, {"id": "b"}]
    assert channel.acked == [1, 2]
    assert channel.dead_letters == []
    assert channel.unacked == {}


def test_replay_logs_structured_events_with_the_ht_id_as_a_field() -> None:
    channel = FakeChannel([_body("mdp.1")])

    with capture_logs() as entries:
        _replay(channel)

    assert_log_entry(
        entries, event="dlq_replay_started", queue="indexer_queue_dlq", in_dead_letter_queue=1
    )
    assert_log_entry(entries, event="dlq_replay_message", ht_id="mdp.1")
    assert_log_entry(entries, event="dlq_replay_finished", replayed=1, inspected=1, dry_run=False)


def test_a_failed_replay_logs_the_ht_id_and_the_error_as_fields() -> None:
    channel = FakeChannel([_body("mdp.1")])
    producer = FakeProducer(publish_errors={1: PublishConnectionError("gone")})

    with capture_logs() as entries, pytest.raises(PublishConnectionError):
        _replay(channel, producer)

    assert_log_entry(entries, event="dlq_replay_failed", ht_id="mdp.1", replayed=0)


def test_replay_respects_max() -> None:
    channel = FakeChannel([_body("a"), _body("b"), _body("c")])

    producer = FakeProducer()

    summary = _replay(channel, producer, max_messages=2)

    assert summary.replayed == 2
    assert len(producer.published) == 2
    assert channel.dead_letters == [_body("c")]


def test_replay_stops_at_the_starting_count_even_if_messages_keep_arriving() -> None:
    """A replayed message that fails again is dead-lettered again; that must not extend the run."""
    channel = FakeChannel([_body("a")])

    summary = _replay(channel, FakeProducer(dead_letter_again=channel))

    assert summary.replayed == 1
    assert channel.get_count == 1
    assert channel.dead_letters == [_body("a")]


def test_replay_of_an_empty_dead_letter_queue_does_nothing() -> None:
    channel = FakeChannel([])
    producer = FakeProducer()

    summary = _replay(channel, producer)

    assert summary.replayed == 0
    assert producer.published == []


def test_dry_run_publishes_nothing_and_hands_every_message_back() -> None:
    channel = FakeChannel([_body("a"), _body("b")])

    producer = FakeProducer()

    summary = _replay(channel, producer, dry_run=True)

    assert summary.replayed == 0
    assert summary.inspected == 2
    assert producer.published == []
    assert channel.acked == []
    # Both messages are back in the dead-letter queue, in the same order
    assert channel.dead_letters == [_body("a"), _body("b")]
    assert channel.unacked == {}


def test_replay_without_a_producer_is_refused_before_reading_any_message() -> None:
    channel = FakeChannel([_body("a")])

    with pytest.raises(ValueError, match="producer"):
        replay_dead_letter_messages(cast(Channel, channel), _queue_manager(), None)

    assert channel.get_count == 0


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(PublishRefusedError("nacked"), id="refused"),
        pytest.param(PublishUnroutableError("returned"), id="unroutable"),
        pytest.param(PublishConnectionError("gone"), id="connection-lost"),
        pytest.param(MessageTooLargeError("too big"), id="too-large"),
        pytest.param(MessageSerializationError("bad json"), id="serialization"),
    ],
)
def test_failed_publish_leaves_the_message_in_the_dead_letter_queue_and_stops(
    error: Exception,
) -> None:
    channel = FakeChannel([_body("a"), _body("b"), _body("c")])

    with pytest.raises(type(error)):
        _replay(channel, FakeProducer(publish_errors={2: error}))

    assert channel.acked == [1]
    # The failed message is back at the front; the third message was never touched
    assert channel.dead_letters == [_body("b"), _body("c")]
    assert channel.unacked == {}
    assert channel.get_count == 2


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"not json", id="invalid-json"),
        pytest.param(b'["a"]', id="json-list"),
    ],
)
def test_replay_message_that_is_not_json_stays_in_the_dead_letter_queue(body: bytes) -> None:
    """QueueProducer sends JSON objects only: skip anything else instead of blocking the queue."""
    channel = FakeChannel([body, _body("b")])
    producer = FakeProducer()

    with capture_logs() as entries:
        _replay(channel, producer)

    assert_log_entry(entries, event="dlq_replay_skipped_not_json", ht_id="unknown_id")
    assert (producer.published, channel.dead_letters, channel.unacked) == (
        [{"id": "b"}],
        [body],
        {},
    )


@pytest.mark.integration
def test_replay_moves_a_dead_lettered_message_back_to_the_main_queue(
    make_producer: Callable[..., QueueProducer],
    make_queue_connection: Callable[..., QueueConnection],
) -> None:
    """With a real RabbitMQ: reject messages so the broker dead-letters them, then replay them."""
    producer = make_producer()
    consumer = ConcreteQueueConsumer(
        QueueTestSettings(), make_queue_connection(QueueTestSettings())
    )
    assert consumer.channel is not None
    channel = consumer.channel
    queue_manager = consumer.queue_manager
    messages: list[dict[str, Any]] = [{"id": "mdp.123"}, {"id": "mdp.456"}]

    try:
        channel.queue_purge(queue_manager.dead_letter_queue_name)
        for message in messages:
            producer.publish_messages(message)
        for _ in messages:
            method_frame, _, _ = channel.basic_get(queue_manager.queue_name, auto_ack=False)
            assert method_frame is not None
            assert method_frame.delivery_tag is not None
            consumer.dead_letter_message(channel, method_frame.delivery_tag)

        # The broker moves them to the dead-letter queue right away; wait briefly to be sure
        for _ in range(20):
            count = channel.queue_declare(queue_manager.dead_letter_queue_name, passive=True)
            if count.method.message_count == len(messages):
                break
            time.sleep(0.1)
        assert count.method.message_count == len(messages)

        summary = replay_dead_letter_messages(channel, queue_manager, producer)

        assert summary.replayed == len(messages)
        assert (
            channel.queue_declare(
                queue_manager.dead_letter_queue_name, passive=True
            ).method.message_count
            == 0
        )
        replayed: list[Any] = []
        for _ in messages:
            _, _, body = channel.basic_get(queue_manager.queue_name, auto_ack=True)
            assert body is not None
            replayed.append(json.loads(body))
        assert replayed == messages
    finally:
        channel.queue_purge(queue_manager.queue_name)
        channel.queue_purge(queue_manager.dead_letter_queue_name)
        close_channel_and_connection(consumer)


def test_a_failing_nack_does_not_hide_the_original_publish_error() -> None:
    channel = FakeChannel([_body("a")], nack_error=pika.exceptions.ChannelWrongStateError("closed"))
    producer = FakeProducer(publish_errors={1: PublishConnectionError("gone")})

    with pytest.raises(PublishConnectionError):
        _replay(channel, producer)
