import argparse
import sys
from unittest.mock import patch

import pytest
from document_generator.generator_arguments import GeneratorServiceArguments

SOLR_URL = "http://solr-lss-dev:8983/solr/core-x/"


def _arguments(monkeypatch: pytest.MonkeyPatch, *extra: str) -> GeneratorServiceArguments:
    """Parse a command line the way the generator does, with the real generator_config.yml."""
    monkeypatch.setattr(sys, "argv", ["generator", *extra])
    return GeneratorServiceArguments(argparse.ArgumentParser())


def test_accepts_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arguments = _arguments(
        monkeypatch,
        "--document_repository",
        "pairtree",
        "--document_local_path",
        "/path/to/documents",
        "--tgt_local",
    )

    assert arguments.document_repository == "pairtree"
    assert arguments.document_local_path == "/path/to/documents"
    assert arguments.tgt_local


def test_default_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arguments = _arguments(monkeypatch)

    assert arguments.document_repository == "local"
    assert arguments.document_local_path is None
    assert not arguments.tgt_local


def test_producer_uses_the_shared_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    module = "document_generator.generator_arguments"
    with (
        patch(f"{module}.get_mysql_conn"),
        patch(f"{module}.QueueConnection") as queue_connection,
        patch(f"{module}.QueueProducer") as queue_producer,
    ):
        arguments = _arguments(monkeypatch)

    queue_connection.assert_called_once_with(arguments.src_queue_settings)
    assert arguments.queue_connection is queue_connection.return_value
    queue_producer.assert_called_once_with(
        arguments.tgt_queue_settings, queue_connection.return_value
    )


def test_exits_when_the_queues_cannot_share_a_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RABBITMQ_GENERATOR_TGT_HEARTBEAT", "30")
    module = "document_generator.generator_arguments"
    with (
        patch(f"{module}.get_mysql_conn"),
        patch(f"{module}.QueueConnection") as queue_connection,
        pytest.raises(SystemExit) as error,
    ):
        _arguments(monkeypatch)

    assert error.value.code == 1
    queue_connection.assert_not_called()
