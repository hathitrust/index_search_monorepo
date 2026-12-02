from collections.abc import Callable
from unittest.mock import MagicMock

import pytest
from conftest import QueueTestSettings
from ht_queue_service.queue_connection import QueueConnection
from ht_utils.ht_errors import HTError
from ht_utils.testing import assert_log_entry, capture_logs
from pika.exceptions import AMQPConnectionError, ProbableAuthenticationError


class TestQueueConnection:
    """Test QueueConnection class"""

    def test_connect_stores_connection(
        self, queue_settings: QueueTestSettings, fake_pika_connection: MagicMock
    ) -> None:
        """A successful connect stores the established connection."""
        queue_connection = QueueConnection(queue_settings)

        assert queue_connection.queue_connection is fake_pika_connection.return_value

    @pytest.mark.parametrize(
        ("error", "message"),
        [
            pytest.param(
                AMQPConnectionError("connection failed"),
                "Could not connect to RabbitMQ at {host}. Please check your connection settings.",
                id="amqp-connection-error",
            ),
            pytest.param(
                ProbableAuthenticationError("authentication failed"),
                "Could not connect to RabbitMQ at {host}. Please check your connection settings.",
                id="authentication-error",
            ),
            pytest.param(
                RuntimeError("unexpected failure"),
                "Could not connect to RabbitMQ at {host}.",
                id="unexpected-error",
            ),
        ],
    )
    def test_connect_error_raises_ht_error(
        self,
        error: Exception,
        message: str,
        queue_settings: QueueTestSettings,
        fake_pika_connection: MagicMock,
    ) -> None:
        fake_pika_connection.side_effect = error

        with pytest.raises(HTError) as exc_info:
            QueueConnection(queue_settings)

        assert str(exc_info.value) == message.format(host=queue_settings.host)
        assert exc_info.value.__cause__ is error

    @pytest.mark.integration
    def test_channel_create_and_close_uses_connection(
        self,
        queue_settings: QueueTestSettings,
        make_queue_connection: Callable[[QueueTestSettings], QueueConnection],
    ) -> None:
        """A live connection can create and close a channel, then close cleanly."""
        queue_connection = make_queue_connection(queue_settings)
        channel = queue_connection.channel()

        assert channel is not None
        assert channel.is_open

        channel.close()
        assert channel.is_closed
        queue_connection.close()
        assert queue_connection.queue_connection is None

    def test_channel_closed_connection_returns_none(
        self, queue_settings: QueueTestSettings, fake_pika_connection: MagicMock
    ) -> None:
        fake_pika_connection.return_value.is_closed = True
        connection = QueueConnection(queue_settings)

        with capture_logs() as logs:
            channel = connection.channel()

        assert channel is None
        fake_pika_connection.return_value.channel.assert_not_called()
        assert_log_entry(
            logs,
            event="RabbitMQ connection is not established or is closed.",
            level="error",
        )

    def test_channel_error_raises_runtime_error(
        self, queue_settings: QueueTestSettings, fake_pika_connection: MagicMock
    ) -> None:
        error = AMQPConnectionError("channel failed")
        fake_pika_connection.return_value.channel.side_effect = error
        connection = QueueConnection(queue_settings)

        with pytest.raises(RuntimeError) as exc_info:
            connection.channel()

        assert str(exc_info.value) == "Failed to create channel: channel failed"
        assert exc_info.value.__cause__ is error

    @pytest.mark.parametrize(
        ("case", "close_calls", "success_logs"),
        [
            pytest.param("close-twice", 1, 1, id="close-twice"),
            pytest.param("already-closed", 0, 0, id="connection-already-closed"),
            pytest.param("close-raises", 1, 0, id="close-raises"),
        ],
    )
    def test_close_is_safe_when_already_closed_or_failing_connection(
        self,
        queue_settings: QueueTestSettings,
        case: str,
        close_calls: int,
        success_logs: int,
        fake_pika_connection: MagicMock,
    ) -> None:
        pika_connection = fake_pika_connection.return_value
        pika_connection.is_closed = case == "already-closed"
        if case == "close-raises":
            pika_connection.close.side_effect = RuntimeError("close failed")

        connection = QueueConnection(queue_settings)

        with capture_logs() as logs:
            connection.close()
            connection.close()

        assert connection.queue_connection is None
        assert pika_connection.close.call_count == close_calls
        assert (
            sum(entry["event"] == "RabbitMQ connection closed." for entry in logs) == success_logs
        )
        if case == "close-raises":
            assert_log_entry(
                logs, event="Error closing RabbitMQ connection: close failed", level="warning"
            )

    def test_connect_heartbeat_enabled_passes_nonzero_heartbeat(
        self,
        fake_pika_connection: MagicMock,
        heartbeat: int,
    ) -> None:
        """Checks that ConnectionParameters gets heartbeat > 0."""
        heartbeat = 123
        # This is expected to fail, we are mocking a critical component
        try:
            QueueConnection(QueueTestSettings(heartbeat=heartbeat))
        except Exception:
            pass
        args, kwargs = fake_pika_connection.call_args
        assert kwargs.get("heartbeat") == heartbeat
