import json
import os
import uuid
from collections.abc import Callable, Generator
from typing import Any, Protocol
from unittest.mock import MagicMock, patch

import pytest
import requests
from catalog_metadata.catalog_metadata import CatalogItemMetadata, CatalogRecordMetadata
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_manager import QueueManager
from ht_queue_service.queue_multiple_consumer import QueueMultipleConsumer
from ht_queue_service.queue_producer import QueueProducer
from ht_queue_service.queue_settings import QueueSettings
from pika.adapters.thread_safe_connection import Channel
from pydantic_settings import SettingsConfigDict

current = os.path.dirname(__file__)

SOLR_CATALOG_CREDENTIAL_VARS = (
    "SOLR_CATALOG_RO_USERNAME",
    "SOLR_CATALOG_RO_PASSWORD",
)


class ConcreteQueueConsumer(QueueMultipleConsumer):
    """Minimal concrete QueueMultipleConsumer for tests that only need to purge,
    reconnect, or drain a single message via consume_dead_letter_messages() --
    not batch processing. process_batch is never invoked by those call paths;
    it exists only to satisfy QueueMultipleConsumer's ABC contract.
    """

    def process_batch(self, batch: list[Any], delivery_tag: list[int]) -> bool:
        return True


class QueueTestSettings(QueueSettings):
    queue_name: str = "default_test_queue"
    batch_size: int = 1
    requeue_message: bool = False
    exchange_type: str = "direct"
    durable: bool = True
    auto_delete: bool = False
    exclusive: bool = False
    heartbeat: int = 60
    connection_timeout: int = 10
    retry_interval: int = 5
    shutdown_on_empty_queue: bool = False

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="RABBITMQ_TEST_")


@pytest.fixture
def queue_settings() -> QueueTestSettings:
    return QueueTestSettings(
        rabbitmq_ht_indexer_host="rabbitmq.test",
        rabbitmq_ht_indexer_username="test",
        rabbitmq_ht_indexer_password="test",
    )


@pytest.fixture
def make_queue_connection() -> Generator[Callable[[QueueTestSettings], QueueConnection]]:
    connections: list[QueueConnection] = []

    def make(settings: QueueTestSettings) -> QueueConnection:
        connection = QueueConnection(settings)
        connections.append(connection)
        return connection

    yield make

    for connection in connections:
        connection.close()


@pytest.fixture
def fake_pika_connection() -> Generator[MagicMock]:
    """Fake the connection boundary: QueueConnection and QueueProducer run for real."""
    with patch("ht_queue_service.queue_connection.Connection") as pika_connection:
        pika_connection.return_value.is_closed = False
        yield pika_connection


@pytest.fixture
def make_producer(
    make_queue_connection: Callable[[QueueTestSettings], QueueConnection],
) -> Callable[..., QueueProducer]:
    def make(**overrides: Any) -> QueueProducer:  # Any: forwards arbitrary QueueParams overrides
        settings = QueueTestSettings(**overrides)
        connection = make_queue_connection(settings)
        producer = QueueProducer(settings, queue_connection=connection)
        producer.channel.pika_channel.queue_purge(producer.queue_manager.queue_name)
        return producer

    return make


@pytest.fixture
def get_retriever_service_solr_query_parameters() -> dict[str, Any]:
    return {"q": "*:*", "rows": 10, "wt": "json"}


# Fixtures to retrieve the catalog record
# Retrieve JSON file to create a dictionary with a catalog record
@pytest.fixture()
def get_record_data() -> dict[str, Any]:
    """JSON file containing the catalog record"""
    with open(
        os.path.join(current, "catalog_metadata_tests/data/catalog.json"),
    ) as file:
        data: dict[str, Any] = json.load(file)
    return data


# Use the catalog record to create a CatalogRecordMetadata object
@pytest.fixture()
def get_catalog_record_metadata(get_record_data: dict[str, Any]) -> CatalogRecordMetadata:
    return CatalogRecordMetadata(get_record_data)


# Create a CatalogItemMetadata object with the catalog record and the ht_id of the item
@pytest.fixture()
def get_item_metadata(
    get_record_data: dict[str, Any], get_catalog_record_metadata: CatalogRecordMetadata
) -> CatalogItemMetadata:
    return CatalogItemMetadata("mdp.39015078560292", get_catalog_record_metadata)


@pytest.fixture
def fake_queue_connection() -> MagicMock:
    """A QueueConnection that hands out a new fake channel each time one is asked for.

    The channels are kept in `.channels`, in the order they were created.
    """
    queue_connection = MagicMock(spec=QueueConnection)
    queue_connection.channels = []

    def new_channel() -> MagicMock:
        channel = MagicMock()
        queue_connection.channels.append(channel)
        return channel

    queue_connection.queue_connection = MagicMock(is_closed=False)
    queue_connection.queue_connection.channel.side_effect = new_channel
    queue_connection.channel.side_effect = new_channel

    return queue_connection


@pytest.fixture
def random_queue_name() -> str:
    return f"test_queue_{uuid.uuid4().hex[:8]}"


class QueueServiceLike(Protocol):
    """Structural type for QueueProducer/QueueMultipleConsumer -- they don't
    share a base class, but both expose this same shape."""

    channel: Channel | None
    queue_connection: QueueConnection
    queue_manager: QueueManager


def purge_queue(service: QueueServiceLike) -> None:
    """Start the test from an empty queue. The consumer's __init__ already set the queue up."""
    assert service.channel is not None
    service.channel.queue_purge(service.queue_manager.queue_name)


def close_channel_and_connection(service: QueueServiceLike) -> None:
    """Close the channel and its underlying connection -- the teardown half of
    the ritual, called at the end of (or partway through) a test.
    """
    assert service.channel is not None
    service.channel.close()
    service.queue_connection.close()


def drain_ht_ids(consumer: QueueMultipleConsumer, timeout: int = 5) -> list[str]:
    """Consume all messages from the queue and return their ht_ids."""
    channel = consumer.channel
    assert channel is not None
    ht_ids: list[str] = []
    for method_frame, _properties, body in consumer.consume_dead_letter_messages(
        channel,
        inactivity_timeout=timeout,
        queue_name=consumer.queue_manager.queue_name,
    ):
        if method_frame:
            ht_ids.append(json.loads(body.decode("utf-8"))["ht_id"])
            consumer.positive_acknowledge(channel, method_frame.delivery_tag)
        else:
            break
    return ht_ids


class FakeHTSolrConnection:
    """A Solr client that answers from a list instead of calling Solr.

    Each argument is one answer, used for one request in order: a status code (200 means Solr
    accepted the documents, 400 or more raises HTTPError, like the real index_documents) or an
    exception to raise (for example a ConnectionError). The last answer repeats for every later
    request. With no answers, Solr accepts everything.
    `bad_document` is a function that says which documents Solr rejects: a request that contains
    one of them fails with 400.
    """

    def __init__(
        self,
        *answers: int | Exception,
        bad_document: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self.answers: list[int | Exception] = list(answers) or [200]
        self.bad_document = bad_document
        self.requests: list[list[dict[str, Any]]] = []

    @property
    def call_count(self) -> int:
        return len(self.requests)

    def index_documents(
        self, list_documents: list[dict[str, Any]], solr_url_json: str = "/update/json/docs"
    ) -> requests.Response:
        # A copy: the service empties its batch list after it is done
        self.requests.append(list(list_documents))
        answer: int | Exception
        if self.bad_document and any(self.bad_document(doc) for doc in list_documents):
            answer = 400
        else:
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code = answer
        response.url = f"http://solr{solr_url_json}"
        response.raise_for_status()
        return response


def two_documents() -> list[dict[str, Any]]:
    """Two Solr documents, as the indexer reads them from the queue."""
    return [{"id": "test.item1"}, {"id": "test.item2"}]
