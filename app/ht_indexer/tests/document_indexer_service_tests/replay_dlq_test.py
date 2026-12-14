import contextlib
import sys
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from document_indexer_service import replay_dlq
from ht_queue_service.dead_letter_replay import ReplaySummary
from ht_queue_service.queue_producer import PublishConnectionError, QueueProducer
from pika.exceptions import ChannelClosedByBroker


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    *argv: str,
    replay: MagicMock,
    close: MagicMock | None = None,
    producer_class: MagicMock | None = None,
    declare_error: Exception | None = None,
) -> None:
    """Run replay_dlq.main() with the broker and the replay function replaced.

    The queue classes are patched with autospec, so the test fails if main() calls them with
    arguments their real constructors do not accept.

    :param producer_class: Stands in for QueueProducer, to check whether main() built one
    :param declare_error: Raised when main() declares a queue on its channel
    """
    monkeypatch.setattr(sys, "argv", ["replay_dlq", *argv])
    producer_class = producer_class or create_autospec(QueueProducer)
    with (
        patch.object(replay_dlq, "QueueConnection", autospec=True) as queue_connection_class,
        patch.object(replay_dlq, "QueueProducer", producer_class),
        patch.object(replay_dlq, "replay_dead_letter_messages", replay),
    ):
        queue_connection = queue_connection_class.return_value
        queue_connection.close = close or MagicMock()
        queue_connection.channel.return_value.queue_declare.side_effect = declare_error
        replay_dlq.main()


def test_main_passes_the_arguments_through_and_builds_the_channel_from_the_queue_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replay = MagicMock(return_value=ReplaySummary(3, 2, 2))

    _run_main(monkeypatch, "--max", "2", "--dry-run", replay=replay)

    assert replay.call_args.kwargs == {"max_messages": 2, "dry_run": True}


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            ChannelClosedByBroker(404, "NOT_FOUND - no queue"), id="dead-letter-queue-missing"
        ),
        pytest.param(PublishConnectionError("gone"), id="publish-error"),
    ],
)
def test_main_exits_with_an_error_when_the_replay_fails(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    close = MagicMock()

    with pytest.raises(SystemExit) as exit_info:
        _run_main(monkeypatch, replay=MagicMock(side_effect=error), close=close)

    close.assert_called_once_with()
    assert exit_info.value.code == 1


@pytest.mark.parametrize(
    "argv, declare_error",
    [
        pytest.param(["--dry-run"], None, id="dry-run"),
        pytest.param(
            [], ChannelClosedByBroker(404, "NOT_FOUND - no queue"), id="dead-letter-queue-missing"
        ),
    ],
)
def test_main_does_not_set_up_a_producer(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], declare_error: Exception | None
) -> None:
    """Building a QueueProducer declares missing queues, the dead-letter queue included."""
    producer_class = create_autospec(QueueProducer)

    with contextlib.suppress(SystemExit):
        _run_main(
            monkeypatch,
            *argv,
            replay=MagicMock(),
            producer_class=producer_class,
            declare_error=declare_error,
        )

    producer_class.assert_not_called()
