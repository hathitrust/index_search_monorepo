import argparse
import multiprocessing
import os
import sys
import tempfile

from ht_queue_service.queue_settings import QueueSettings
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_solr import HTSolrConnection, HTSolrParameters
from ht_utils.ht_utils import comma_separated_list
from pydantic import ValidationError
from pydantic_settings import SettingsConfigDict

from . import retriever_config_file_path

logger = get_ht_logger(name=__name__)

SOLR_ROW_START = 0
SOLR_TOTAL_ROWS = 200
MAX_WORKERS = 20


class RetrieverQueueSettings(QueueSettings):
    model_config = SettingsConfigDict(
        env_prefix="RABBITMQ_RETRIEVER_",
        yaml_file=retriever_config_file_path / "retriever_config.yml",
        yaml_config_section="queue",
    )


class RetrieverServiceArguments:
    # Add argv parameter to allow custom args and avoid mocking sys.argv in tests
    def __init__(self, parser: argparse.ArgumentParser, argv: list[str] | None = None) -> None:
        parser.add_argument(
            "--list_documents",
            help="List of items to process",
            default=[],
            type=comma_separated_list,
        )

        parser.add_argument(
            "--query_field",
            help="Could be item or record. If item, the query contains the ht_id of the item",
            choices=["item", "record"],
            default="item",
        )
        parser.add_argument(
            "--parallelize",
            help="Retrieve documents in parallel using multiple threads",
            action="store_true",
            default=False,
        )

        self.args = parser.parse_args(argv)

        self.parallelize = self.args.parallelize
        self.max_workers = 1
        if self.parallelize:
            self.max_workers = min(multiprocessing.cpu_count() * 2, MAX_WORKERS)

        self.list_documents = self.args.list_documents
        self.query_field = self.args.query_field

        try:
            self.queue_settings = RetrieverQueueSettings()
        except ValidationError as e:
            logger.error(f"Invalid queue configuration: {e}")
            sys.exit(1)

        self.solr_catalog_conn = HTSolrConnection(HTSolrParameters(_env_prefix="SOLR_CATALOG_RO_"))

        self.solr_retriever_query_params = {"q": "*:*", "rows": SOLR_TOTAL_ROWS, "wt": "json"}


class RetrieverServiceByFileArguments(RetrieverServiceArguments):
    def __init__(self, parser: argparse.ArgumentParser, argv: list[str] | None = None) -> None:
        parser.add_argument(
            "--input_document_file",
            help="TXT file containing the list of items to process",
            default="",
        )
        parser.add_argument(
            "--status_file",
            help="Path to the file used to track which document IDs have been processed.",
            default=os.path.join(tempfile.gettempdir(), "document_retriever_status.txt"),
        )

        super().__init__(parser, argv)

        self.input_documents_file = self.args.input_document_file
        if not os.path.isfile(self.input_documents_file):
            logger.error(f"File {self.input_documents_file} does not exist")
            sys.exit(1)
        self.status_file: str = self.args.status_file
