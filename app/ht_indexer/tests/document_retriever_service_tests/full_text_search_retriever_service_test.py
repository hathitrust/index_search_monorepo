import argparse
import contextlib
import json
import sys
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import pika.exceptions
import pytest
import requests
from catalog_metadata.catalog_metadata import CatalogItemMetadata, CatalogRecordMetadata
from conftest import (
    ConcreteQueueConsumer,
    QueueTestSettings,
    close_channel_and_connection,
    drain_ht_ids,
    purge_queue,
)
from document_retriever_service import (
    full_text_search_retriever_service as retriever_service_module,
)
from document_retriever_service.full_text_search_retriever_service import (
    UNPUBLISHED_EVENT,
    ChunkMetadata,
    FullTextSearchRetrieverQueueService,
    PublishCounts,
)
from document_retriever_service.retriever_arguments import RetrieverServiceArguments
from document_retriever_service.retriever_services_utils import RetrieverServicesUtils
from ht_indexer_api.ht_indexer_api import DEFAULT_READ_TIMEOUT_SECONDS, HTSolrAPI
from ht_queue_service.queue_connection import QueueConnection
from ht_queue_service.queue_producer import PublishConnectionError, QueueProducer
from ht_queue_service.queue_settings import QueueSettings
from ht_utils.ht_env_config import SolrConnectionParameters, ht_env_config
from ht_utils.ht_logger import get_ht_logger
from ht_utils.query_maker import make_solr_term_query
from ht_utils.testing import assert_log_entry, capture_logs
from pydantic import SecretStr

logger = get_ht_logger(name=__name__)

RECORD_ID = "008394936"
RECORD_HT_IDS = [
    "nyp.33433082002258",
    "nyp.33433082046495",
    "nyp.33433082046503",
    "nyp.33433082046529",
    "nyp.33433082046537",
]
FAKE_CATALOG_URL = "http://solr-sdr-catalog:9033/solr/catalogFake"


def _solr_output_one_record_five_items() -> dict[str, Any]:
    """Solr response with one record holding more items than any test requests."""
    return {
        "response": {
            "docs": [
                {
                    "id": RECORD_ID,
                    "ht_id": list(RECORD_HT_IDS),
                    "htsource": ["New York Public Library"] * len(RECORD_HT_IDS),
                }
            ]
        }
    }


def _empty_solr_response() -> MagicMock:
    response = MagicMock()
    response.content = json.dumps({"response": {"docs": []}}).encode("utf-8")
    return response


def _items_for(
    service: FullTextSearchRetrieverQueueService, ids: list[str], by_field: str, sorl: HTSolrAPI
) -> list[CatalogItemMetadata]:

    # Build the query to retrieve the total of documents to process
    query = make_solr_term_query(ids, by_field)

    # Retrieve the documents from Solr
    output = json.loads(service.retrieve_documents_from_solr(query, sorl).content.decode("utf-8"))

    # Generate the metadata for the documents
    return FullTextSearchRetrieverQueueService.generate_chunk_metadata(ids, output, by_field).items


def _fail_metadata_of(fail_on: str) -> contextlib.AbstractContextManager[Any]:
    """Force a metadata error: for the whole record, or for RECORD_HT_IDS[1] only."""
    if fail_on == "record":
        return patch.object(
            retriever_service_module,
            "CatalogRecordMetadata",
            side_effect=ValueError("bad record"),
        )
    real_get_catalog_object = RetrieverServicesUtils.get_catalog_object

    def _get_catalog_object(
        item_id: str, record_metadata: CatalogRecordMetadata
    ) -> CatalogItemMetadata:
        if item_id == RECORD_HT_IDS[1]:
            raise ValueError("bad item")
        return real_get_catalog_object(item_id, record_metadata)

    return patch.object(
        RetrieverServicesUtils, "get_catalog_object", side_effect=_get_catalog_object
    )


@pytest.fixture
def queue_settings() -> QueueSettings:

    return QueueTestSettings(
        queue_name="test_full_text_search_retriever_service", batch_size=1, requeue_message=False
    )


def solr_conn_params() -> SolrConnectionParameters:
    """Mock solr connection parameters when we just need a value, but aren't going to connect"""
    return SolrConnectionParameters(
        url="http://solr", username="solr_user", password="solr_password"
    )


@pytest.fixture
def get_catalog_retriever_service_solr_fake_solr_url() -> HTSolrAPI:
    return HTSolrAPI(
        SolrConnectionParameters(
            url=FAKE_CATALOG_URL, username="solr_user", password="solr_password"
        )
    )


@pytest.fixture
def solr_client() -> HTSolrAPI:
    return HTSolrAPI(solr_conn_params())


@pytest.fixture
def get_document_retriever_service(
    solr_catalog_url: str,
    get_retriever_service_solr_parameters: dict[str, Any],
    queue_settings: QueueSettings,
) -> FullTextSearchRetrieverQueueService:
    """Fixture to create the document retriever service object
    :param solr_catalog_url: fixture to get the Solr URL
    :param get_retriever_service_solr_parameters: fixture to get the Solr parameters
    :param queue_settings: fixture to get the queue configuration
    : return: FullTextSearchRetrieverQueueService object
    """
    return FullTextSearchRetrieverQueueService(
        queue_settings,
        SolrConnectionParameters(
            url=solr_catalog_url, username="solr_user", password="solr_password"
        ),
        get_retriever_service_solr_parameters,
    )


class TestFullTextRetrieverService:
    def test_full_text_retriever_service_query(self) -> None:
        """Use case: Check if the Solr query is created correctly"""
        list_documents = ["nyp.33433082002258", "not_exist_document"]
        query = make_solr_term_query(list_documents, by_field="item")
        assert query == """{!terms f=ht_id separator=\" \"}nyp.33433082002258 not_exist_document"""

    @pytest.mark.integration
    def test_full_text_service_retrieve_documents_from_solr(
        self,
        get_document_retriever_service: FullTextSearchRetrieverQueueService,
        solr_client: HTSolrAPI,
    ) -> None:
        """Use case: Check if the documents are retrieved from Solr"""
        list_documents = ["nyp.33433082002258", "not_exist_document"]

        query = make_solr_term_query(list_documents, by_field="item")

        response = get_document_retriever_service.retrieve_documents_from_solr(query, solr_client)

        output = json.loads(response.content.decode("utf-8"))
        assert output.get("response").get("numFound") == 1

    def test_generate_metadata(self, get_item_metadata: CatalogItemMetadata) -> None:
        """Use case: Generate the metadata of the item to be indexed"""
        list_documents = ["mdp.39015078560292"]

        metadata, item_id = FullTextSearchRetrieverQueueService.generate_metadata(get_item_metadata)

        assert metadata.get("ht_id") == list_documents[0]
        assert metadata.get("countryOfPubStr") == ["India"]
        assert item_id == list_documents[0]

    @pytest.mark.parametrize("by_field", ["item", "ht_id"])
    def test_generate_chunk_metadata_non_record_field_returns_only_requested_items(
        self, by_field: str
    ) -> None:
        """Use case: the query was by ht_id, so only the requested items of the record are returned.

        "ht_id" covers the regression where any by_field other than "item" fell into the record
        branch and published every item of the record (1000 requested -> ~17000 published).
        """
        requested_documents = ["nyp.33433082002258", "nyp.33433082046495"]

        chunk_metadata = FullTextSearchRetrieverQueueService.generate_chunk_metadata(
            requested_documents, _solr_output_one_record_five_items(), by_field
        )

        assert sorted(item.ht_id for item in chunk_metadata.items) == sorted(requested_documents)

    def test_generate_chunk_metadata_catalog_record_builds_requested_item_metadata(
        self, get_record_data: dict[str, Any]
    ) -> None:
        """Use case: a real Catalog record builds the metadata of the requested item only."""
        chunk_metadata = FullTextSearchRetrieverQueueService.generate_chunk_metadata(
            ["mdp.39015078560292"], {"response": {"docs": [get_record_data]}}, "item"
        )

        assert [item.metadata.get("vol_id") for item in chunk_metadata.items] == [
            "mdp.39015078560292"
        ]

    def test_generate_chunk_metadata_by_record_returns_all_items(self) -> None:
        """Use case: the query was by record id, so every item of the record is returned."""
        requested_documents = [RECORD_ID]

        chunk_metadata = FullTextSearchRetrieverQueueService.generate_chunk_metadata(
            requested_documents, _solr_output_one_record_five_items(), "record"
        )

        assert sorted(item.ht_id for item in chunk_metadata.items) == sorted(RECORD_HT_IDS)

    @pytest.mark.parametrize(
        ("by_field", "requested", "fail_on", "expected"),
        [
            pytest.param(
                "item",
                RECORD_HT_IDS[:2],
                "item",
                ([RECORD_HT_IDS[0]], [RECORD_HT_IDS[1]]),
                id="bad-item-fails-only-itself",
            ),
            pytest.param(
                "item",
                RECORD_HT_IDS[:2],
                "record",
                ([], RECORD_HT_IDS[:2]),
                id="bad-record-fails-its-requested-ht-ids",
            ),
            pytest.param(
                "record",
                [RECORD_ID],
                "record",
                ([], RECORD_HT_IDS),
                id="bad-record-in-record-mode-fails-all-its-items",
            ),
        ],
    )
    def test_generate_chunk_metadata_metadata_error_reports_failed_ht_ids(
        self,
        by_field: str,
        requested: list[str],
        fail_on: str,
        expected: tuple[list[str], list[str]],
    ) -> None:
        """Use case: a metadata error drops only the affected ht_ids, and reports them as failed."""
        with _fail_metadata_of(fail_on):
            chunk_metadata = FullTextSearchRetrieverQueueService.generate_chunk_metadata(
                requested, _solr_output_one_record_five_items(), by_field
            )

        assert (
            sorted(item.ht_id for item in chunk_metadata.items),
            sorted(chunk_metadata.failed),
        ) == expected

    def test_retriever_arguments_catalog_credentials_set_used_for_solr(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Arrange
        monkeypatch.setattr(ht_env_config.solr_catalog_ro, "username", "catalog-user")
        monkeypatch.setattr(ht_env_config.solr_catalog_ro, "password", SecretStr("catalog-pass"))

        # Act
        args = RetrieverServiceArguments(argparse.ArgumentParser(), argv=[])

        # Assert
        assert args.solr_catalog_conn_params.password is not None
        assert (
            args.solr_catalog_conn_params.username,
            args.solr_catalog_conn_params.password.get_secret_value(),
        ) == ("catalog-user", "catalog-pass")

    def test_retriever_arguments_solr_timeout_defaults_to_the_htsolrapi_default(self) -> None:
        args = RetrieverServiceArguments(argparse.ArgumentParser(), argv=[])

        assert args.solr_timeout == DEFAULT_READ_TIMEOUT_SECONDS

    def test_retriever_arguments_solr_timeout_on_the_command_line(self) -> None:
        args = RetrieverServiceArguments(
            argparse.ArgumentParser(), argv=["--solr_timeout", "300.5"]
        )

        assert args.solr_timeout == 300.5

    def test_service_gives_the_solr_timeout_to_the_catalog_client(self) -> None:
        solr_params = solr_conn_params()
        service = FullTextSearchRetrieverQueueService(
            MagicMock(), solr_params, {}, solr_timeout=300
        )
        with (
            patch.object(FullTextSearchRetrieverQueueService, "get_queue_producer"),
            patch.object(retriever_service_module, "HTSolrAPI") as mock_solr_api,
        ):
            service.full_text_search_retriever_service([], "item")

        mock_solr_api.assert_called_once_with(solr_params, read_timeout=300)

    @pytest.mark.integration
    def test_full_text_search_retriever_service(
        self,
        get_retriever_service_solr_parameters: dict[str, Any],
        solr_catalog_url: str,
        queue_settings: QueueSettings,
        make_queue_connection: Callable[..., QueueConnection],
    ) -> None:
        """Use case: Check if the message is sent to the queue"""

        # Define the consumer instance
        consumer_instance = ConcreteQueueConsumer(
            queue_settings, make_queue_connection(queue_settings)
        )

        purge_queue(consumer_instance)

        assert consumer_instance.channel is not None
        logger.info(f"Purging the queue {queue_settings.queue_name} before the test")

        list_documents = ["nyp.33433082002258", "not_exist_document"]

        document_retriever_service_obj = FullTextSearchRetrieverQueueService(
            queue_settings,
            SolrConnectionParameters(
                url=solr_catalog_url, username="solr_user", password="solr_password"
            ),
            get_retriever_service_solr_parameters,
        )

        # Service to push a message
        document_retriever_service_obj.full_text_search_retriever_service(list_documents, "item")

        # Service to consume the message
        ht_ids = drain_ht_ids(consumer_instance)
        assert ht_ids[0] == list_documents[0]

        # Clean up the queue, if the queue is already set up
        close_channel_and_connection(consumer_instance)

    @pytest.mark.integration
    @pytest.mark.parametrize(
        ("ids", "by_field", "expected"),
        [
            # """Use case: Receive a list of items (ht_id) to index and retrieve the metadata from Catalog
            # We want to index only the item that appear in the list and not all the items of each record.
            # """
            pytest.param(["nyp.33433082002258"], "item", 1, id="one-item"),
            pytest.param(RECORD_HT_IDS, "item", 5, id="five-items"),
            # """Use case: Receive a list of record ids to index and retrieve the metadata from Catalog
            # We want to index all the items of each record.
            # """
            pytest.param(["008394936"], "record", 4, id="one-record"),
            pytest.param(["008394936", "100393743"], "record", 5, id="two-records"),
        ],
    )
    def test_retrieve_documents_returns_expected_item_count(
        self,
        get_document_retriever_service: FullTextSearchRetrieverQueueService,
        solr_client: HTSolrAPI,
        ids: list[str],
        by_field: str,
        expected: int,
    ) -> None:
        """Use case: Check if the number of items retrieved from Solr is as expected"""
        assert (
            len(_items_for(get_document_retriever_service, ids, by_field, solr_client)) == expected
        )

    @pytest.mark.integration
    def test_retrieve_documents_empty_result(
        self,
        get_document_retriever_service: FullTextSearchRetrieverQueueService,
        solr_client: HTSolrAPI,
    ) -> None:
        """Use case: Check of the results list is empty because the input item is not in Solr"""
        list_documents = ["this_id_does_not_exist_in_solr"]

        query = make_solr_term_query(list_documents, by_field="item")

        response = get_document_retriever_service.retrieve_documents_from_solr(query, solr_client)

        output = json.loads(response.content.decode("utf-8"))

        assert output.get("response").get("numFound") == 0

    @pytest.mark.integration
    def test_solr_is_not_working(
        self,
        get_retriever_service_solr_parameters: dict[str, Any],
        get_catalog_retriever_service_solr_fake_solr_url: HTSolrAPI,
    ) -> None:
        """Use case: retrieve_documents_from_solr raises when Solr is unreachable

        retrieve_documents_from_solr builds its request URL from self.solr_host, not from
        the solr_retriever argument's own URL (that's only used for its .send_solr_request()
        method and .auth), so the service under test needs to be the one pointed at the fake
        core, not just the HTSolrAPI client passed to it.
        """

        list_documents = ["nyp.33433082002258"]

        query = make_solr_term_query(list_documents, by_field="item")

        broken_solr_service = FullTextSearchRetrieverQueueService(
            queue_settings=MagicMock(),
            solr_conn_params=SolrConnectionParameters(url=FAKE_CATALOG_URL),
            solr_retriever_query_params=get_retriever_service_solr_parameters,
        )

        with pytest.raises(requests.exceptions.RequestException):
            broken_solr_service.retrieve_documents_from_solr(
                query, get_catalog_retriever_service_solr_fake_solr_url
            )

    @pytest.mark.parametrize(
        "solr_host",
        [
            pytest.param(FAKE_CATALOG_URL, id="without-trailing-slash"),
            pytest.param(f"{FAKE_CATALOG_URL}/", id="with-trailing-slash"),
        ],
    )
    def test_retrieve_documents_from_solr_request_url_has_single_slash_before_query(
        self, solr_host: str
    ) -> None:
        """Use case: solr_host with trailing and without slash is handled correctly"""
        service = FullTextSearchRetrieverQueueService(
            queue_settings=MagicMock(),
            solr_conn_params=SolrConnectionParameters(url=solr_host),
            solr_retriever_query_params={},
        )
        solr_retriever = MagicMock()
        solr_retriever.send_solr_request.return_value.status_code = 200

        service.retrieve_documents_from_solr("id:1", solr_retriever)

        assert (
            solr_retriever.send_solr_request.call_args.kwargs["solr_host"]
            == f"{FAKE_CATALOG_URL}/query"
        )


class TestQueueProducerConnection:
    @pytest.mark.parametrize(
        ("connect_error", "channel_error", "expected"),
        [
            pytest.param(None, None, (True, 0), id="producer-built"),
            pytest.param(
                None,
                pika.exceptions.ChannelClosed(406, "channel refused"),
                (False, 1),
                id="setup-fails-closes-connection",
            ),
            pytest.param(
                pika.exceptions.AMQPConnectionError("broker unreachable"),
                None,
                (False, 0),
                id="connect-fails-nothing-to-close",
            ),
        ],
    )
    def test_get_queue_producer_connection_outcome(
        self,
        fake_pika_connection: MagicMock,
        queue_settings: QueueSettings,
        connect_error: Exception | None,
        channel_error: Exception | None,
        expected: tuple[bool, int],
    ) -> None:
        fake_pika_connection.side_effect = connect_error
        fake_pika_connection.return_value.channel.side_effect = channel_error

        producer = FullTextSearchRetrieverQueueService.get_queue_producer(queue_settings)

        assert (
            isinstance(producer, QueueProducer),
            fake_pika_connection.return_value.close.call_count,
        ) == expected

    def test_get_queue_producer_setup_fails_logs_producer_not_created(
        self, fake_pika_connection: MagicMock, queue_settings: QueueSettings
    ) -> None:
        fake_pika_connection.side_effect = pika.exceptions.AMQPConnectionError("unreachable")

        with capture_logs() as entries:
            FullTextSearchRetrieverQueueService.get_queue_producer(queue_settings)

        assert [e["event"] for e in entries if e["log_level"] == "error"][-1].startswith(
            "Queue producer could not be created: "
        )

    @pytest.mark.parametrize(
        ("solr_outcome", "publish_outcome", "raises"),
        [
            pytest.param(
                _empty_solr_response(),
                PublishCounts(),
                contextlib.nullcontext(),
                id="success",
            ),
            pytest.param(
                requests.exceptions.ReadTimeout("slow"),
                PublishCounts(),
                pytest.raises(retriever_service_module.SolrRetrievalError),
                id="solr-error",
            ),
            pytest.param(
                _empty_solr_response(),
                retriever_service_module.QueueConnectionLostError("lost", PublishCounts(), 1),
                pytest.raises(retriever_service_module.QueueConnectionLostError),
                id="queue-connection-lost",
            ),
        ],
    )
    def test_retriever_service_run_closes_queue_connection(
        self,
        fake_pika_connection: MagicMock,
        queue_settings: QueueSettings,
        solr_outcome: MagicMock | Exception,
        publish_outcome: PublishCounts | Exception,
        raises: contextlib.AbstractContextManager[Any],
    ) -> None:
        service = FullTextSearchRetrieverQueueService(queue_settings, solr_conn_params(), {})

        with (
            patch.object(retriever_service_module, "HTSolrAPI"),
            patch.object(service, "retrieve_documents_from_solr", side_effect=[solr_outcome]),
            patch.object(
                FullTextSearchRetrieverQueueService,
                "publishing_documents",
                side_effect=[publish_outcome],
            ),
            raises,
        ):
            service.full_text_search_retriever_service(["mdp.1"], "item")

        assert fake_pika_connection.return_value.close.call_count == 1


MAIN_HT_ID = "mdp.39015078560292"


class TestMain:
    """main() exits 1 with `--list_documents is required` when the list is missing or empty,
    before constructing FullTextSearchRetrieverQueueService (no Solr or queue connection is
    opened). With a list, it logs a summary of the run and exits 1 if any item failed, so the
    script can tell the run went wrong."""

    @pytest.fixture
    def run_main(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> Callable[..., tuple[int | str | None, list[Any], MagicMock]]:
        def _run(
            argv: list[str], counts: PublishCounts | None = None, error: Exception | None = None
        ) -> tuple[int | str | None, list[Any], MagicMock]:
            monkeypatch.setattr(sys, "argv", ["retriever", "--query_field", "item", *argv])
            exit_code: int | str | None = 0
            with (
                patch.object(
                    retriever_service_module, "FullTextSearchRetrieverQueueService"
                ) as service_cls,
                capture_logs() as entries,
            ):
                service = service_cls.return_value.full_text_search_retriever_service
                service.return_value = counts or PublishCounts()
                service.side_effect = error
                try:
                    retriever_service_module.main()
                except SystemExit as exc:
                    exit_code = exc.code
            return exit_code, entries, service_cls

        return _run

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param([], id="list-documents-omitted"),
            pytest.param(["--list_documents", ""], id="list-documents-empty"),
        ],
    )
    def test_main_without_list_documents_exits_1(
        self,
        run_main: Callable[..., tuple[int | str | None, list[Any], MagicMock]],
        argv: list[str],
    ) -> None:
        exit_code, entries, service_cls = run_main(argv)

        assert exit_code == 1
        assert_log_entry(entries, event="--list_documents is required", log_level="error")
        service_cls.assert_not_called()

    @pytest.mark.parametrize(
        ("mode_argv", "counts", "expected_exit_code"),
        [
            pytest.param([], PublishCounts(published=1), 0, id="single-thread-all-published"),
            pytest.param([], PublishCounts(failed=1), 1, id="single-thread-some-failed"),
            pytest.param(
                ["--parallelize"], PublishCounts(published=1), 0, id="parallel-all-published"
            ),
            pytest.param(["--parallelize"], PublishCounts(failed=1), 1, id="parallel-some-failed"),
        ],
    )
    def test_main_with_list_documents_exits_by_failed_count(
        self,
        run_main: Callable[..., tuple[int | str | None, list[Any], MagicMock]],
        mode_argv: list[str],
        counts: PublishCounts,
        expected_exit_code: int,
    ) -> None:
        exit_code, _, _ = run_main(["--list_documents", MAIN_HT_ID, *mode_argv], counts)

        assert exit_code == expected_exit_code

    def test_main_with_list_documents_logs_run_summary(
        self, run_main: Callable[..., tuple[int | str | None, list[Any], MagicMock]]
    ) -> None:
        counts = PublishCounts(published=2, failed=1, not_found=3)

        _, entries, _ = run_main(["--list_documents", MAIN_HT_ID], counts)

        assert_log_entry(
            entries,
            event="Process=retrieving: run summary",
            published=2,
            failed=1,
            not_found=3,
        )

    def test_main_sequential_solr_error_logs_summary_with_counts_so_far_and_exits_1(
        self, run_main: Callable[..., tuple[int | str | None, list[Any], MagicMock]]
    ) -> None:
        # 1 id published, then Solr timed out with 2 ids left unprocessed
        error = retriever_service_module.SolrRetrievalError("slow", PublishCounts(published=1), 2)

        exit_code, entries, _ = run_main(["--list_documents", MAIN_HT_ID], error=error)

        assert exit_code == 1
        assert_log_entry(
            entries, event="Process=retrieving: run summary", published=1, failed=2, not_found=0
        )


class TestLogHtIdsNotInCatalog:
    @staticmethod
    def _items(*ht_ids: str) -> list[CatalogItemMetadata]:
        items: list[CatalogItemMetadata] = []
        for ht_id in ht_ids:
            item = MagicMock()
            item.ht_id = ht_id
            items.append(item)
        return items

    def test_logs_error_for_each_ht_id_missing_from_catalog(self) -> None:
        with capture_logs() as entries:
            missing = FullTextSearchRetrieverQueueService.log_ht_ids_not_in_catalog(
                ["mdp.1", "mdp.2", "mdp.3"], self._items("mdp.1")
            )

        assert missing == {"mdp.2", "mdp.3"}
        errors = [e for e in entries if e["log_level"] == "error"]
        assert [e["ht_id"] for e in errors] == ["mdp.2", "mdp.3"]
        assert all("not found in Catalog" in e["error"] for e in errors)

    def test_does_not_log_when_all_ht_ids_are_returned(self) -> None:
        with patch.object(retriever_service_module, "logger") as mock_logger:
            missing = FullTextSearchRetrieverQueueService.log_ht_ids_not_in_catalog(
                ["mdp.1", "mdp.2"], self._items("mdp.1", "mdp.2")
            )

        assert missing == set()
        mock_logger.error.assert_not_called()

    def test_ht_id_with_metadata_error_is_not_reported_missing(self) -> None:
        missing = FullTextSearchRetrieverQueueService.log_ht_ids_not_in_catalog(
            ["mdp.1", "mdp.2"], self._items("mdp.1"), {"mdp.2"}
        )

        assert missing == set()


class TestRetrieverLoopMissingHtIdsCheck:
    # Infrastructure-free: Solr, the queue and the publishing step are mocked, so the test only
    # checks when the loop runs the "not found in Catalog" check.
    @staticmethod
    def _run_loop(by_field: str) -> MagicMock:
        service = FullTextSearchRetrieverQueueService(MagicMock(), solr_conn_params(), {})
        response = _empty_solr_response()
        with (
            patch.object(FullTextSearchRetrieverQueueService, "get_queue_producer"),
            patch.object(retriever_service_module, "HTSolrAPI"),
            patch.object(service, "retrieve_documents_from_solr", return_value=response),
            patch.object(
                FullTextSearchRetrieverQueueService,
                "generate_chunk_metadata",
                return_value=ChunkMetadata(),
            ),
            patch.object(FullTextSearchRetrieverQueueService, "publishing_documents"),
            patch.object(
                FullTextSearchRetrieverQueueService, "log_ht_ids_not_in_catalog"
            ) as mock_check,
        ):
            service.full_text_search_retriever_service(["mdp.1", "mdp.2"], by_field)
        return mock_check

    def test_item_mode_checks_for_ht_ids_not_in_catalog(self) -> None:
        mock_check = self._run_loop("item")

        mock_check.assert_called_once_with(["mdp.1", "mdp.2"], [], {})

    def test_ht_id_query_field_checks_for_ht_ids_not_in_catalog(self) -> None:
        # --query_field defaults to "ht_id" (see retriever_arguments.py), so the check must run for it
        mock_check = self._run_loop("ht_id")

        mock_check.assert_called_once_with(["mdp.1", "mdp.2"], [], {})

    def test_record_mode_skips_the_check_because_chunk_holds_record_ids(self) -> None:
        mock_check = self._run_loop("record")

        mock_check.assert_not_called()


class TestPublishingDocuments:
    # Ids whose catalog metadata failed are never published, but they still get a failed status
    # and are counted, so the run summary accounts for them. Publish failures are logged at
    # ERROR with the ht_id (the only per-item failure record after MySQL tracking is removed).
    @staticmethod
    def _publish_one_metadata_failure() -> PublishCounts:
        return FullTextSearchRetrieverQueueService.publishing_documents(
            MagicMock(), [], {"mdp.bad": "bad item"}
        )

    @staticmethod
    def _publish_one_failed_and_one_succeeded() -> PublishCounts:
        records: list[CatalogItemMetadata] = [MagicMock(), MagicMock()]
        with (
            patch.object(
                FullTextSearchRetrieverQueueService,
                "generate_metadata",
                side_effect=[({"ht_id": "mdp.fail"}, "mdp.fail"), ({"ht_id": "mdp.ok"}, "mdp.ok")],
            ),
            patch.object(
                RetrieverServicesUtils,
                "publish_document",
                side_effect=[RuntimeError("queue down"), None],
            ),
        ):
            return FullTextSearchRetrieverQueueService.publishing_documents(MagicMock(), records)

    def test_publishing_documents_metadata_failure_counted_as_failed(self) -> None:
        counts = TestPublishingDocuments._publish_one_metadata_failure()

        assert counts == PublishCounts(failed=1)

    def test_publishing_documents_publish_failure_logs_error_with_ht_id(self) -> None:
        with capture_logs() as entries:
            TestPublishingDocuments._publish_one_failed_and_one_succeeded()

        assert_log_entry(
            entries, event="Error in publishing document", log_level="error", ht_id="mdp.fail"
        )

    def test_publishing_documents_publish_failure_returns_counts(self) -> None:
        counts = TestPublishingDocuments._publish_one_failed_and_one_succeeded()

        assert counts == PublishCounts(published=1, failed=1)

    def test_publishing_documents_connection_lost_raises_with_counts_so_far(self) -> None:
        """No reconnect: after a PublishConnectionError the remaining items would fail the same
        way, so the run stops. The error carries what was done and how many ids are left."""
        records: list[CatalogItemMetadata] = [MagicMock(ht_id=f"mdp.{i}") for i in range(3)]
        with (
            patch.object(
                FullTextSearchRetrieverQueueService,
                "generate_metadata",
                side_effect=[({"ht_id": f"mdp.{i}"}, f"mdp.{i}") for i in range(3)],
            ),
            patch.object(
                RetrieverServicesUtils,
                "publish_document",
                side_effect=[None, PublishConnectionError("lost"), None],
            ) as publish,
            capture_logs() as entries,
            pytest.raises(retriever_service_module.QueueConnectionLostError) as error,
        ):
            FullTextSearchRetrieverQueueService.publishing_documents(
                MagicMock(), records, {"mdp.bad": "bad item"}
            )

        assert error.value.counts == PublishCounts(published=1, failed=1)  # the metadata failure
        assert error.value.unprocessed == 2  # the failing item and the one after it
        assert publish.call_count == 2  # the third item was never attempted
        assert_log_entry(
            entries, event="Connection lost, stopping the run", log_level="error", ht_id="mdp.1"
        )
        # The item after the failing one is logged by id; the published one is not
        assert_log_entry(
            entries, event="Not published: queue connection lost", log_level="error", ht_id="mdp.2"
        )
        assert [e["ht_id"] for e in entries if e["event"] == UNPUBLISHED_EVENT] == ["mdp.2"]

    def test_log_unpublished_ids_uses_record_id_in_record_mode(self) -> None:
        with capture_logs() as entries:
            retriever_service_module.log_unpublished_ids(["008394936", "008394937"], "record")

        assert [e["record_id"] for e in entries] == ["008394936", "008394937"]
        assert all("ht_id" not in e for e in entries)


class TestRetrieverPublishCounts:
    # Infrastructure-free: the counts feed the run_retriever_service_by_file summary
    # (seeded = published to the queue, errors = publish failures).

    def test_full_text_search_retriever_service_two_chunks_returns_summed_counts(self) -> None:
        service = FullTextSearchRetrieverQueueService(
            MagicMock(),
            solr_conn_params(),
            {},
        )
        # Patch the retrieve_documents_from_solr method to return a mock response with no documents
        response = _empty_solr_response()
        with (
            patch.object(retriever_service_module, "SOLR_BATCH_SIZE", 1),
            patch.object(FullTextSearchRetrieverQueueService, "get_queue_producer"),
            patch.object(retriever_service_module, "HTSolrAPI"),
            patch.object(service, "retrieve_documents_from_solr", return_value=response),
            patch.object(
                FullTextSearchRetrieverQueueService,
                "generate_chunk_metadata",
                return_value=ChunkMetadata(),
            ),
            patch.object(
                FullTextSearchRetrieverQueueService, "log_ht_ids_not_in_catalog", return_value=set()
            ),
            patch.object(
                FullTextSearchRetrieverQueueService,
                "publishing_documents",
                side_effect=[
                    retriever_service_module.PublishCounts(published=1, failed=0),
                    retriever_service_module.PublishCounts(published=0, failed=1),
                ],
            ),
        ):
            counts = service.full_text_search_retriever_service(["mdp.1", "mdp.2"], "item")

        assert counts == retriever_service_module.PublishCounts(published=1, failed=1)

    def test_full_text_search_retriever_service_connection_lost_stops_before_the_next_chunk(
        self,
    ) -> None:
        """Chunk 1 is published, chunk 2 loses the connection: chunk 3 must not query Solr, and
        its ids are counted as unprocessed along with the rest of chunk 2."""
        service = FullTextSearchRetrieverQueueService(MagicMock(), solr_conn_params(), {})
        response = _empty_solr_response()
        with (
            patch.object(retriever_service_module, "SOLR_BATCH_SIZE", 2),
            patch.object(FullTextSearchRetrieverQueueService, "get_queue_producer"),
            patch.object(retriever_service_module, "HTSolrAPI"),
            patch.object(service, "retrieve_documents_from_solr", return_value=response) as solr,
            patch.object(
                FullTextSearchRetrieverQueueService,
                "generate_chunk_metadata",
                return_value=ChunkMetadata(),
            ),
            patch.object(
                FullTextSearchRetrieverQueueService, "log_ht_ids_not_in_catalog", return_value=set()
            ),
            patch.object(
                FullTextSearchRetrieverQueueService,
                "publishing_documents",
                side_effect=[
                    PublishCounts(published=2),
                    retriever_service_module.QueueConnectionLostError(
                        "lost", PublishCounts(published=0, failed=0), 2
                    ),
                ],
            ),
            capture_logs() as entries,
            pytest.raises(retriever_service_module.QueueConnectionLostError) as error,
        ):
            service.full_text_search_retriever_service([f"mdp.{i}" for i in range(6)], "item")

        assert solr.call_count == 2  # the third chunk was never requested
        assert error.value.counts == PublishCounts(published=2)
        assert error.value.unprocessed == 4  # 2 left in chunk 2 + chunk 3 (2 ids)
        # The ids of the chunk never started are logged one by one
        assert [e["ht_id"] for e in entries if e["event"] == UNPUBLISHED_EVENT] == [
            "mdp.4",
            "mdp.5",
        ]

    def test_full_text_search_retriever_service_item_mode_counts_failed_and_not_found(
        self,
    ) -> None:
        # mdp.2's metadata failed and mdp.3 is not in Catalog: neither is published, both counted.
        service = FullTextSearchRetrieverQueueService(MagicMock(), solr_conn_params(), {})
        response = _empty_solr_response()
        with (
            patch.object(FullTextSearchRetrieverQueueService, "get_queue_producer"),
            patch.object(retriever_service_module, "HTSolrAPI"),
            patch.object(service, "retrieve_documents_from_solr", return_value=response),
            patch.object(
                FullTextSearchRetrieverQueueService,
                "generate_chunk_metadata",
                return_value=ChunkMetadata(failed={"mdp.2": "bad item"}),
            ),
        ):
            counts = service.full_text_search_retriever_service(["mdp.2", "mdp.3"], "item")

        assert counts == PublishCounts(failed=1, not_found=1)

    def test_run_retriever_service_threads_failed_batch_counts_its_ids_as_failed(self) -> None:
        service = MagicMock()
        service.full_text_search_retriever_service.side_effect = [
            retriever_service_module.PublishCounts(published=2, failed=0),
            RuntimeError("Solr down"),
        ]

        # max_workers=2 splits the 4 ids into two batches of 2. Whichever batch gets the error,
        # the totals are the same.
        counts = retriever_service_module.run_retriever_service_threads(
            ["mdp.1", "mdp.2", "mdp.3", "mdp.4"], "item", service, 2
        )

        assert counts == retriever_service_module.PublishCounts(published=2, failed=2)


class TestRetrieverSolrTimeout:
    # Infrastructure-free: HTSolrAPI now sends every Catalog request with a timeout, so a slow Solr
    # raises requests.exceptions.Timeout. These tests pin down what the retriever does with it.

    @staticmethod
    def _service() -> FullTextSearchRetrieverQueueService:
        return FullTextSearchRetrieverQueueService(MagicMock(), solr_conn_params(), {"q": "*:*"})

    def test_retrieve_documents_from_solr_timeout_is_not_swallowed(self) -> None:
        solr_retriever = MagicMock()
        solr_retriever.send_solr_request.side_effect = requests.exceptions.ReadTimeout("slow")

        with pytest.raises(requests.exceptions.Timeout):
            self._service().retrieve_documents_from_solr("ht_id:mdp.1", solr_retriever)

    def test_sequential_run_timeout_stops_the_run_after_publishing_earlier_chunks(self) -> None:
        # Chunk 1 is published, chunk 2 times out: the error escapes, so chunk 3 is never tried.
        # The error carries chunk 1's counts and the 2 ids (chunks 2 and 3) left unprocessed.
        service = self._service()
        response = _empty_solr_response()
        with (
            patch.object(retriever_service_module, "SOLR_BATCH_SIZE", 1),
            patch.object(FullTextSearchRetrieverQueueService, "get_queue_producer"),
            patch.object(retriever_service_module, "HTSolrAPI"),
            patch.object(
                service,
                "retrieve_documents_from_solr",
                side_effect=[response, requests.exceptions.ReadTimeout("slow"), response],
            ) as mock_retrieve,
            patch.object(
                FullTextSearchRetrieverQueueService,
                "generate_chunk_metadata",
                return_value=ChunkMetadata(),
            ),
            patch.object(
                FullTextSearchRetrieverQueueService, "log_ht_ids_not_in_catalog", return_value=set()
            ),
            patch.object(
                FullTextSearchRetrieverQueueService,
                "publishing_documents",
                return_value=retriever_service_module.PublishCounts(published=1),
            ) as mock_pub,
        ):
            with pytest.raises(retriever_service_module.SolrRetrievalError) as error:
                service.full_text_search_retriever_service(["mdp.1", "mdp.2", "mdp.3"], "item")

        assert isinstance(error.value.__cause__, requests.exceptions.Timeout)
        assert error.value.counts == retriever_service_module.PublishCounts(published=1)
        assert error.value.unprocessed == 2
        assert mock_retrieve.call_count == 2
        assert mock_pub.call_count == 1

    def test_run_retriever_service_threads_timeout_counts_only_unprocessed_ids_as_failed(
        self,
    ) -> None:
        # Each thread batch (2 ids) published 1 id before the timeout and left 1 unprocessed:
        # the published ids are not counted as failed.
        service = MagicMock()
        service.full_text_search_retriever_service.side_effect = (
            retriever_service_module.SolrRetrievalError(
                "slow", retriever_service_module.PublishCounts(published=1), 1
            )
        )

        counts = retriever_service_module.run_retriever_service_threads(
            ["mdp.1", "mdp.2", "mdp.3", "mdp.4"], "item", service, 2
        )

        assert counts == retriever_service_module.PublishCounts(published=2, failed=2)
