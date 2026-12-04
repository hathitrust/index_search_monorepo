import argparse
import math
from pathlib import Path
from typing import Any

import orjson
import requests
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_solr import HTSolrConnection

logger = get_ht_logger(name=__name__)


def validate_timeout_seconds(name: str, value: float) -> float:
    """Return the timeout if it is a finite number greater than 0, otherwise raise ValueError.
    requests waits forever for None, rejects 0, and an infinite value would also never time out.
    """
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number greater than 0 seconds, got {value}")
    return value


def positive_seconds(value: str) -> float:
    """argparse type for a timeout option, in seconds."""
    try:
        return validate_timeout_seconds("--solr_timeout", float(value))
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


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

    # TODO remove uses of this that are just for query; use query_stream directly
    def send_solr_request(self, endpoint: str, solr_params: dict[str, Any]) -> requests.Response:
        """
        Send a request to Solr and return the response.
        """
        try:
            return self.connection.post(endpoint=endpoint, params=solr_params, data=None)
        except requests.exceptions.RequestException as e:
            logger.info(f"Error {e} in query: {solr_params}")
            raise e
