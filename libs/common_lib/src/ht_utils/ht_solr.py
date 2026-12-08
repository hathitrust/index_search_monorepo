from pathlib import Path
from typing import Annotated, Any

import orjson
import requests
from pydantic import AfterValidator, AllowInfNan, Field, PositiveFloat, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from requests.auth import HTTPBasicAuth

from ht_utils.ht_logger import get_ht_logger

logger = get_ht_logger(name=__name__)

# Higher than the HTSolrParameters default (10s), which the search and
# retriever code still use: while uploading a batch, Solr may stop reading for
# longer than that and the upload is cut.
INDEXER_CONNECT_TIMEOUT_SECONDS = 60.0


class HTSolrParameters(BaseSettings):
    @staticmethod
    def remove_empty(value: str | None) -> str | None:
        return value if value else None

    @staticmethod
    def remove_slash(value: str) -> str:
        return value.rstrip("/")

    url: Annotated[str, AfterValidator(remove_slash)] = Field(min_length=1)
    username: Annotated[str | None, AfterValidator(remove_empty)] = None
    password: Annotated[SecretStr | None, AfterValidator(remove_empty)] = None
    # Seconds to wait for Solr to accept the connection.
    # This includes time spent sending data to solr
    connect_timeout: Annotated[PositiveFloat, AllowInfNan(False)] = 10.0
    # Seconds to wait for Solr to send data. It is the longest silence allowed between bytes, not a limit
    # on the whole request, so a slow batch that keeps sending data does not hit it.
    read_timeout: Annotated[PositiveFloat, AllowInfNan(False)] = 120.0

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class HTSolrConnection:
    @staticmethod
    def catalog_search(**kwargs: Any) -> HTSolrConnection:
        return HTSolrConnection.for_env("solr_catalog_ro", **kwargs)

    @staticmethod
    def full_text_indexer(**kwargs: Any) -> HTSolrConnection:
        return HTSolrConnection.for_env(
            "solr_full_text_rw", connect_timeout=INDEXER_CONNECT_TIMEOUT_SECONDS, **kwargs
        )

    @staticmethod
    def full_text_search(**kwargs: Any) -> HTSolrConnection:
        return HTSolrConnection.for_env("solr_full_text_ro", **kwargs)

    @staticmethod
    def for_env(env: str, **kwargs: Any) -> HTSolrConnection:
        return HTSolrConnection(HTSolrParameters(_env_prefix=env.upper() + "_", **kwargs))

    def __init__(
        self,
        solr_params: HTSolrParameters,
    ):
        """
        :param solr_params: The Solr connection parameters, including URL and optionally user and password
        """
        self.url = solr_params.url
        self.auth: HTTPBasicAuth | None
        if solr_params.username and solr_params.password:
            self.auth = HTTPBasicAuth(solr_params.username, solr_params.password.get_secret_value())
        else:
            self.auth = None

        self.timeout = (solr_params.connect_timeout, solr_params.read_timeout)

    def get_solr_status(self) -> requests.Response:
        response = requests.get(self.url, timeout=self.timeout)
        return response

    def post(
        self, endpoint: str, data: bytes | str | None, params: dict[str, str] | None = None
    ) -> requests.Response:
        """
        POST a request to Solr and return the response.

        :param endpoint The path to request in solr, for example /update/json/docs
        :param data The data to post - must be JSON
        :param params A dictionary of additional parameters to send
        :raises requests.exceptions.RequestException: If a request fails (connection, timeout)
        """

        response = requests.post(
            # endpoint may or may not start with '/'
            self.url + "/" + endpoint.lstrip("/"),
            params=params,
            auth=self.auth,
            timeout=self.timeout,
            data=data,
            headers={"Content-type": "application/json"},
        )
        response.raise_for_status()
        return response

    def query_stream(self, params: dict[str, Any]) -> requests.Response:
        """
        POST a query to solr and stream the results
        """
        response = requests.post(
            self.url + "/query",
            params=params,
            auth=self.auth,
            timeout=self.timeout,
            headers={"Content-type": "application/json"},
            stream=True,
        )

        response.raise_for_status()
        return response

    def index_documents(
        self, list_documents: list[dict[str, Any]], solr_url_json: str = "/update/json/docs"
    ) -> requests.Response:
        """Send a list of documents to Solr for indexing.

        :raises requests.exceptions.HTTPError: If Solr answers with an error status (4xx or 5xx)
        :raises requests.exceptions.RequestException: If the request fails (connection, timeout)
        """
        return self.post(endpoint=solr_url_json, data=orjson.dumps(list_documents))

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
            return self.post(endpoint=solr_url_json, data=fh.read())
