from collections.abc import Callable

import pytest
from conftest import QueueTestSettings
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_manager import QueueManager


class TestQueueManager:
    """Test the QueueManager class"""

    @pytest.mark.integration
    def test_is_ready_missing_queue_returns_false(
        self, make_queue_connection: Callable[[QueueTestSettings], QueueConnection]
    ) -> None:
        settings = QueueTestSettings(queue_name="test_queue_does_not_exist")
        channel = make_queue_connection(settings).channel()
        assert channel is not None

        result = QueueManager(settings).is_ready(channel)

        assert result is False
        assert channel.is_closed  # the broker closes the channel after a failed passive declare
