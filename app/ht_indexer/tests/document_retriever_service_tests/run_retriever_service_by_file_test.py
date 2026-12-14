import argparse
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from conftest import (
    ConcreteQueueConsumer,
    QueueTestSettings,
    close_channel_and_connection,
    drain_ht_ids,
)
from document_retriever_service import run_retriever_service_by_file as by_file_module
from document_retriever_service.full_text_search_retriever_service import (
    UNPUBLISHED_EVENT,
    PublishCounts,
    QueueConnectionLostError,
)
from document_retriever_service.ht_status_retriever_service import get_non_processed_ids
from document_retriever_service.retriever_arguments import RetrieverServiceByFileArguments
from document_retriever_service.run_retriever_service_by_file import retrieve_documents_by_file
from ht_queue_service.queue_connection import QueueConnection
from ht_utils.ht_env_config import SolrConnectionParameters
from ht_utils.ht_logger import get_ht_logger
from ht_utils.testing import assert_log_entry, capture_logs

logger = get_ht_logger(name=__name__)

current_dir = Path(__file__).parent


@pytest.fixture()
def run(tmp_path: Path) -> SimpleNamespace:
    """Run retrieve_documents_by_file on a messy file with the retriever service mocked.

    The file has 5 non-blank lines: 1 duplicate (mdp.1), 1 invalid ("bad id") and
    3 valid unique ids. The mocked service reports 1 published, 1 failed and 1 not in Catalog.

    :param tmp_path: pytest fixture for a temporary directory

    :return: SimpleNamespace with attributes:
        summary: ByFileSummary returned by retrieve_documents_by_file
        service: the mocked FullTextSearchRetrieverQueueService instance
    """

    input_file = tmp_path / "ids.txt"
    input_file.write_text(" mdp.1 \n\nmdp.2\nmdp.1\nbad id\nmdp.3\n")

    with patch.object(by_file_module, "FullTextSearchRetrieverQueueService") as service_cls:
        with capture_logs() as captured_logs:
            service = service_cls.return_value
            service.full_text_search_retriever_service.return_value = PublishCounts(
                published=1, failed=1, not_found=1
            )
            summary = retrieve_documents_by_file(
                MagicMock(),
                "item",
                SolrConnectionParameters(
                    url="http://solr",
                    username="solr_user",
                    password="solr_password",
                ),
                {},
                input_file,
                tmp_path / "status.txt",
                False,
                1,
            )
            log_entries = captured_logs

    return SimpleNamespace(summary=summary, service=service, log_entries=log_entries)


@pytest.fixture
def make_args() -> Callable[[list[str]], RetrieverServiceByFileArguments]:
    def _make(argv: list[str]) -> RetrieverServiceByFileArguments:
        return RetrieverServiceByFileArguments(argparse.ArgumentParser(), argv=argv)

    return _make


@pytest.fixture()
def get_input_file() -> Path:
    """TXT file containing the list of items to process"""
    file_path = current_dir.parent / "list_htids_indexer_test.txt"

    return file_path


@pytest.fixture()
def status_file(tmp_path: Path) -> str:
    """Creates and returns a temporary TXT file to store the status of items to process"""

    return str(tmp_path / "status.txt")


@pytest.fixture
def temp_input_file(tmp_path: Path) -> str:
    f = tmp_path / "htids.txt"
    f.write_text("")
    return str(f)


class TestRunRetrieverServiceByFile:
    def test_get_non_processed_ids(self, get_input_file: Path, status_file: str) -> None:
        with open(get_input_file) as f:
            list_ids = f.read().splitlines()

            ids2process, processed_ids = get_non_processed_ids(status_file, list_ids)
            assert len(ids2process) == 12
            assert len(processed_ids) == 0

    @pytest.mark.integration
    def test_run_retriever_service_by_file(
        self,
        get_input_file: Path,
        status_file: str,
        solr_catalog_url: str,
        get_retriever_service_solr_parameters: dict[str, Any],
        make_queue_connection: Callable[..., QueueConnection],
    ) -> None:

        queue_settings = QueueTestSettings(queue_name="test_full_test_search_retriever_service")

        retrieve_documents_by_file(
            queue_settings,
            "item",
            SolrConnectionParameters(
                url=solr_catalog_url, username="solr_user", password="solr_password"
            ),
            get_retriever_service_solr_parameters,
            get_input_file,
            status_file,
            False,
            1,
        )

        consumer_instance = ConcreteQueueConsumer(
            queue_settings, make_queue_connection(queue_settings)
        )
        assert consumer_instance.channel is not None

        # Service to consume the messages
        ht_ids = drain_ht_ids(consumer_instance)

        assert all(
            item in ht_ids
            for item in [
                "nyp.33433082002258",
                "uiug.30112118465605",
                "mdp.39015086515536",
                "umn.31951001997704p",
                "wu.89039292644",
                "coo.31924093038853",
                "mdp.35112103801405",
                "mdp.35112103801975",
                "uiug.30112037580229",
            ]
        )

        # Clean up the queue, if the queue is already set up
        close_channel_and_connection(consumer_instance)

    def test_retriever_by_file_arguments_status_file_default_not_in_src_package_dir(
        self,
        temp_input_file: str,
        make_args: Callable[[list[str]], RetrieverServiceByFileArguments],
    ) -> None:
        # Arrange
        src_package_dir = str(Path(__file__).parents[2] / "src" / "document_retriever_service")

        args = make_args(["--input_document_file", temp_input_file])

        # Assert
        assert not args.status_file.startswith(src_package_dir)

    def test_retriever_by_file_arguments_status_file_overridable_via_cli(
        self,
        temp_input_file: str,
        make_args: Callable[[list[str]], RetrieverServiceByFileArguments],
    ) -> None:
        # Act
        args = make_args(
            ["--input_document_file", temp_input_file, "--status_file", "/tmp/my_custom_status.txt"]
        )

        # Assert
        assert args.status_file == "/tmp/my_custom_status.txt"

    def test_get_non_processed_ids_missing_status_file_returns_all_unprocessed(self) -> None:
        # Arrange
        missing = os.path.join(tempfile.gettempdir(), "does_not_exist_status.txt")
        if os.path.exists(missing):
            os.remove(missing)
        list_ids = ["a", "b", "c"]

        # Act
        ids2process, processed_ids = get_non_processed_ids(missing, list_ids)

        # Assert
        assert processed_ids == []
        assert sorted(ids2process) == ["a", "b", "c"]


class TestReadIdsFromFile:
    @staticmethod
    def _read(tmp_path: Path, content: str, query_field: str = "item") -> Any:
        input_file = tmp_path / "ids.txt"
        input_file.write_text(content)
        return by_file_module.read_ids_from_file(input_file, query_field)

    @pytest.mark.parametrize(
        ("content", "field", "attr", "expected"),
        [
            pytest.param(
                "  mdp.1 \n\tmdp.2\r\n", "item", "ids", ["mdp.1", "mdp.2"], id="strips-whitespace"
            ),
            pytest.param("mdp.1\n\n   \nmdp.2\n", "item", "requested", 2, id="ignores-blank-lines"),
            pytest.param(
                "mdp.2\nmdp.1\n mdp.2\nmdp.1\n",
                "item",
                "ids",
                ["mdp.2", "mdp.1"],
                id="dedupes-keeps-order",
            ),
            pytest.param(
                "mdp.2\nmdp.1\n mdp.2\nmdp.1\n", "item", "duplicates", 2, id="counts-duplicates"
            ),
            pytest.param(
                "008394936\nmdp.1\n12345\n",
                "record",
                "invalid",
                ["mdp.1", "12345"],
                id="record-rejects-htid",
            ),
            pytest.param(
                "umn.31951001997704p\nuc2.ark:/13960/t0dv1g69b\n",
                "item",
                "invalid",
                [],
                id="real-htids-valid",
            ),
        ],
    )
    def test_read_ids_from_file(
        self, tmp_path: Path, content: str, field: str, attr: str, expected: object
    ) -> None:
        f = tmp_path / "ids.txt"
        f.write_text(content)
        assert getattr(by_file_module.read_ids_from_file(f, field), attr) == expected

    def test_read_ids_from_file_item_mode_malformed_ids_returned_as_invalid(
        self, tmp_path: Path
    ) -> None:
        content = "mdp.1\n008394936\nmdp 123\nmdp.1,mdp.2\nno_namespace\nMDP.1\n"

        ids_file = self._read(tmp_path, content, query_field="item")

        assert ids_file.invalid == ["008394936", "mdp 123", "mdp.1,mdp.2", "no_namespace", "MDP.1"]


class TestRetrieveDocumentsByFileStoppedRun:
    def test_connection_lost_counts_unprocessed_ids_as_failed_and_stops(
        self, tmp_path: Path
    ) -> None:
        """450 ids = batches of 200, 200, 50. The first batch loses the connection after 3 were
        published, with 197 left in it: the 250 ids of the batches never started also count as
        failed, and the second batch is never requested."""
        input_file = tmp_path / "ids.txt"
        input_file.write_text("\n".join(f"mdp.{i}" for i in range(450)))

        with (
            patch.object(by_file_module, "FullTextSearchRetrieverQueueService") as service_cls,
            capture_logs() as entries,
        ):
            service = service_cls.return_value
            service.full_text_search_retriever_service.side_effect = QueueConnectionLostError(
                "lost", PublishCounts(published=3), 197
            )
            summary = retrieve_documents_by_file(
                MagicMock(),
                "item",
                SolrConnectionParameters(
                    url="http://solr",
                    username="solr_user",
                    password="solr_password",
                ),
                {},
                input_file,
                tmp_path / "status.txt",
                False,
                1,
            )

        assert service.full_text_search_retriever_service.call_count == 1
        assert summary.seeded == 3
        assert summary.errors == 197 + 250
        # The 250 ids of the batches never started are logged one by one (the first batch is not)
        first_batch = service.full_text_search_retriever_service.call_args.args[0]
        logged = [e["ht_id"] for e in entries if e["event"] == UNPUBLISHED_EVENT]
        assert len(logged) == 250
        assert set(logged) == {f"mdp.{i}" for i in range(450)} - set(first_batch)

    @pytest.mark.parametrize(("errors", "exits"), [(0, False), (2, True)])
    def test_main_exits_1_only_when_there_are_errors(self, errors: int, exits: bool) -> None:
        summary = by_file_module.ByFileSummary(
            requested=2,
            duplicates=0,
            invalid=[],
            already_processed=0,
            seeded=2 - errors,
            errors=errors,
            not_found=0,
        )
        with (
            patch.object(by_file_module, "RetrieverServiceByFileArguments"),
            patch.object(by_file_module, "retrieve_documents_by_file", return_value=summary),
        ):
            if exits:
                with pytest.raises(SystemExit) as raised:
                    by_file_module.main()
                assert raised.value.code == 1
            else:
                by_file_module.main()


class TestRetrieveDocumentsByFileSummary:
    def test_sends_only_valid_unique_ids(self, run: SimpleNamespace) -> None:
        sent_ids, _ = run.service.full_text_search_retriever_service.call_args.args
        assert sorted(sent_ids) == ["mdp.1", "mdp.2", "mdp.3"]

    def test_returns_summary(self, run: SimpleNamespace) -> None:
        assert run.summary == by_file_module.ByFileSummary(
            requested=5,
            duplicates=1,
            invalid=["bad id"],
            already_processed=0,
            seeded=1,
            errors=1,
            not_found=1,
        )

    def test_logs_summary_line(self, run: SimpleNamespace) -> None:
        assert_log_entry(
            run.log_entries,
            event="Retriever by file summary",
            requested=5,
            duplicates=1,
            invalid=1,
            already_processed=0,
            seeded=1,
            errors=1,
            not_found=1,
            log_level="info",
        )

    def test_logs_error_for_invalid_id(self, run: SimpleNamespace) -> None:
        assert any(
            log.get("ht_id") == "bad id" and log.get("log_level") == "error"
            for log in run.log_entries
        )

    def test_an_invalid_record_id_is_logged_as_record_id(self, tmp_path: Path) -> None:
        input_file = tmp_path / "ids.txt"
        input_file.write_text("bad id\n")

        with patch.object(by_file_module, "FullTextSearchRetrieverQueueService"):
            with capture_logs() as entries:
                retrieve_documents_by_file(
                    MagicMock(),
                    "record",
                    SolrConnectionParameters(
                        url="http://solr",
                        username="solr_user",
                        password="solr_password",
                    ),
                    {},
                    input_file,
                    tmp_path / "status.txt",
                    False,
                    1,
                )

        (failure,) = [e for e in entries if e["event"] == "Invalid id in the input file: skipped"]
        assert failure["record_id"] == "bad id"
        assert "ht_id" not in failure
