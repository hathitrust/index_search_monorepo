from pathlib import Path
from typing import Any

import orjson
import requests
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_solr import HTSolrConnection

logger = get_ht_logger(name=__name__)


# TODO eliminate this, move to HTSolrConnection
class HTSolrAPI:
    def __init__(
        self,
        solr_conn: HTSolrConnection,
    ):
        """
        :param solr_conn: The connection to use to query Solr
        """

        self.connection = solr_conn

    def get_solr_status(self) -> requests.Response:
        return self.connection.get_solr_status()

    def index_documents(
        self, list_documents: list[dict[str, Any]], solr_url_json: str = "/update/json/docs"
    ) -> requests.Response:
        """Send a list of documents to Solr for indexing.

        :raises requests.exceptions.HTTPError: If Solr answers with an error status (4xx or 5xx)
        :raises requests.exceptions.RequestException: If the request fails (connection, timeout)
        """
        return self.connection.post(endpoint=solr_url_json, data=orjson.dumps(list_documents))

    def index_documents_from_file(
        self, file: Path | str, solr_url_json: str = "/update/json/docs"
    ) -> requests.Response:
        """Read a file feed it into SOLR for indexing

        :raises requests.exceptions.HTTPError: If Solr answers with an error status (4xx or 5xx).
        :raises requests.exceptions.RequestException: If a request fails (connection, timeout)
        :return: The response
        """
        logger.info(f"Indexing {file}")
        with open(file, "rb") as fh:
            return self.connection.post(endpoint=solr_url_json, data=fh.read())
