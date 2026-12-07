import sys
from unittest.mock import MagicMock, patch

import pytest
from document_indexer_service import replay_dlq
from ht_queue_service.dead_letter_replay import ReplaySummary
from ht_queue_service.queue_producer import PublishConnectionError
from pika.exceptions import ChannelClosedByBroker


def _run_main(
    monkeypatch: pytest.MonkeyPatch, *argv: str, replay: MagicMock, close: MagicMock | None = None
) -> None:
    """Run replay_dlq.main() with the broker and the replay function replaced.

    The queue classes are patched with autospec, so the test fails if main() calls them with
    arguments their real constructors do not accept.
    """
    monkeypatch.setattr(sys, "argv", ["replay_dlq", *argv])
    with (
        patch.object(replay_dlq, "QueueConnection", autospec=True) as queue_connection_class,
        patch.object(replay_dlq, "QueueProducer", autospec=True),
        patch.object(replay_dlq, "replay_dead_letter_messages", replay),
    ):
        queue_connection_class.return_value.close = close or MagicMock()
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
