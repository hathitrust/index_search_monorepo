import argparse
import math
from pathlib import Path
from typing import Any

import orjson
import requests
from ht_utils.ht_env_config import SolrConnectionParameters
from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_solr import HtSolrConnection, HtSolrParameters
from requests.auth import HTTPBasicAuth

logger = get_ht_logger(name=__name__)

# Seconds to wait for Solr to accept the connection.
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
# Seconds to wait for Solr to send data. It is the longest silence allowed between bytes, not a limit
# on the whole request, so a slow batch that keeps sending data does not hit it.
DEFAULT_READ_TIMEOUT_SECONDS = 120.0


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
        solr_params: SolrConnectionParameters,
        read_timeout: float = DEFAULT_READ_TIMEOUT_SECONDS,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
    ):
        """
        :param solr_params: The Solr connection parameters, including URL and optionally user and password
        :param read_timeout: Seconds to wait for Solr to send data before the request fails
        with a requests.exceptions.Timeout. Applies to every request to Solr.
        :param connect_timeout: Seconds to wait for Solr to accept the connection
        :raises ValueError: If a timeout is not a finite number greater than 0
        """
        validate_timeout_seconds("read_timeout", read_timeout)
        validate_timeout_seconds("connect_timeout", connect_timeout)
        self.connection = HtSolrConnection(
            HtSolrParameters(
                url=solr_params.url,
                username=solr_params.username,
                password=None
                if solr_params.password is None
                else solr_params.password.get_secret_value(),
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
            )
        )

        self.url = solr_params.url
        self.auth: HTTPBasicAuth | None
        if solr_params.username and solr_params.password:
            self.auth = HTTPBasicAuth(solr_params.username, solr_params.password.get_secret_value())
        else:
            self.auth = None

        self.timeout = (connect_timeout, read_timeout)

    def get_solr_status(self) -> requests.Response:
        return self.connection.get_solr_status()
        response = requests.get(self.url, timeout=self.timeout)
        return response

    def index_documents(
        self, list_documents: list[dict[str, Any]], solr_url_json: str = "update/json/docs"
    ) -> requests.Response:
        """Send a list of documents to Solr for indexing.

        :raises requests.exceptions.HTTPError: If Solr answers with an error status (4xx or 5xx)
        :raises requests.exceptions.RequestException: If the request fails (connection, timeout)
        """
        return self.connection.post(endpoint=solr_url_json, data=orjson.dumps(list_documents))

    def index_documents_from_file(
        self, file: Path | str, solr_url_json: str = "update/json/docs"
    ) -> requests.Response:
        """Read a file feed it into SOLR for indexing

        :raises requests.exceptions.HTTPError: If Solr answers with an error status (4xx or 5xx).
        :raises requests.exceptions.RequestException: If a request fails (connection, timeout)
        :return: The response
        """
        logger.info(f"Indexing {file}")
        with open(file, "rb") as fh:
            return self.connection.post(endpoint=solr_url_json, data=fh.read())

    def send_solr_request(self, endpoint: str, solr_params: dict[str, Any]) -> requests.Response:
        """
        Send a request to Solr and return the response.
        """
        try:
            return self.connection.post(endpoint=endpoint, params=solr_params, data=None)
        except requests.exceptions.RequestException as e:
            logger.info(f"Error {e} in query: {solr_params}")
            raise e
