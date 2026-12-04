import socket
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
from document_indexer_service.failure_classifier import FailureKind, classify_failure
from ht_indexer_api.ht_indexer_api import HTSolrAPI
from ht_utils.ht_solr import HTSolrConnection, HTSolrParameters


class TestHTSolrAPI:
    def test_connection(self) -> None:
        """
        Check if solr server is running. Mocks the HTTP call, not get_solr_status itself,
        so the method's own logic (which URL it hits) actually runs.
        """
        # Arrange
        # TODO see if it makes sense to pull this out as a fixture?
        solr_conn = MagicMock()
        solr_conn.get_solr_solr_status = MagicMock()
        solr_api = HTSolrAPI(solr_conn)

        # Act
        solr_api.get_solr_status()

        # Assert
        solr_conn.get_solr_status.assert_called_once()

    def test_index_document_add(self) -> None:
        # Arrange
        solr_conn = MagicMock()
        solr_conn.post = MagicMock()
        solr_api = HTSolrAPI(solr_conn)

        document_path = Path(__file__).parent / "data" / "add" / "39015078560292_solr_full_text.xml"

        # Act
        solr_api.index_documents_from_file(document_path, solr_url_json="update/")

        # Assert
        solr_conn.post.assert_called_once()
        assert solr_conn.post.call_args.kwargs["data"] == document_path.read_bytes()


@pytest.fixture
def silent_server() -> Generator[str]:
    """A local server that accepts connections and never answers, like a hung Solr."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        yield f"http://127.0.0.1:{server.getsockname()[1]}/solr/core-x/"


def test_a_hung_solr_raises_a_timeout_that_the_indexer_treats_as_temporary(
    silent_server: str,
) -> None:
    """The setting really stops the wait, and the error is the one ETT-1894 keeps on the queue."""
    api = HTSolrAPI(HTSolrConnection(HTSolrParameters(url=silent_server, read_timeout=0.3)))

    with pytest.raises(requests.exceptions.ReadTimeout) as error:
        api.index_documents([{"id": "mdp.1"}])

    assert classify_failure(error.value) is FailureKind.TRANSIENT
