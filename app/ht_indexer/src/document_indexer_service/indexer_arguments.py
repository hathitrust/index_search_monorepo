import argparse
import sys
from typing import Annotated

from ht_indexer_api.ht_indexer_api import (
    HTSolrAPI,
)
from ht_queue_service.queue_settings import QueueSettings
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_solr import HTSolrConnection, HTSolrParameters
from pydantic import AllowInfNan, PositiveFloat, ValidationError
from pydantic_settings import SettingsConfigDict

from . import indexer_config_file_path

logger = get_ht_logger(name=__name__)

# Higher than the HTSolrAPI default (10s), which the search and retriever code still use: while
# uploading a batch, Solr may stop reading for longer than that and the upload is cut.
INDEXER_CONNECT_TIMEOUT_SECONDS = 60.0


class IndexerSolrParameters(HTSolrParameters):
    model_config = SettingsConfigDict(env_prefix="SOLR_FULL_TEXT_RW_")
    connect_timeout: Annotated[PositiveFloat, AllowInfNan(False)] = INDEXER_CONNECT_TIMEOUT_SECONDS


class IndexerQueueSettings(QueueSettings):
    model_config = SettingsConfigDict(
        env_prefix="RABBITMQ_INDEXER_",
        yaml_file=indexer_config_file_path / "indexer_config.yml",
        yaml_config_section="queue",
    )


class IndexerServiceArguments:
    def __init__(self, parser: argparse.ArgumentParser) -> None:
        # Path to the folder where the documents are stored. This parameter is useful for running the script locally
        parser.add_argument(
            "--document_local_path",
            help="Path of the folder where the documents are stored.",
            required=False,
            default=None,
        )

        parser.add_argument(
            "--batch_size",
            type=int,
            default=None,
            help="Number of documents to process in a batch (1 to 65535). "
            "Overrides batch_size in indexer_config.yml; without it, the config value is used.",
        )

        self.args = parser.parse_args()

        self.solr_api_full_text = HTSolrAPI(HTSolrConnection(IndexerSolrParameters()))

        self.document_local_path = self.args.document_local_path

        overrides = {}

        if self.args.batch_size is not None:
            overrides["batch_size"] = self.args.batch_size

        try:
            self.queue_settings = IndexerQueueSettings(**overrides)
        except ValidationError as e:
            logger.error(f"Invalid queue configuration: {e}")
            sys.exit(1)
