import re
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from ht_utils.ht_solr import HTSolrConnection, HTSolrParameters

SOLR_CALLS: list[tuple[str, str, Callable[[HTSolrConnection], Any]]] = [
    ("get", "get_solr_status", lambda solr: solr.get_solr_status()),
    ("post", "post", lambda solr: solr.post("/update/json/docs", '[{"id": "1"}]')),
    ("post", "query_stream", lambda solr: solr.query_stream({"q": "*"})),
]

CALL_IDS = [name for _, name, _ in SOLR_CALLS]


@pytest.fixture
def solr_connection() -> HTSolrConnection:
    return HTSolrConnection(HTSolrParameters(url="http://solr"))


@pytest.mark.parametrize(
    ("solr_conn", "expected"),
    [
        pytest.param(
            HTSolrConnection(HTSolrParameters(url="http://solr")), (10.0, 120.0), id="default"
        ),
        pytest.param(
            HTSolrConnection(
                HTSolrParameters(url="http://solr", read_timeout=30, connect_timeout=2)
            ),
            (2, 30),
            id="configured",
        ),
    ],
)
@pytest.mark.parametrize(("method", "name", "call"), SOLR_CALLS, ids=CALL_IDS)
def test_every_solr_request_uses_the_timeout(
    method: str,
    name: str,
    call: Callable[[HTSolrConnection], Any],
    solr_conn: HTSolrConnection,
    expected: tuple[float, float],
) -> None:
    with patch(f"ht_utils.ht_solr.requests.{method}") as mock_request:
        mock_request.return_value = MagicMock(status_code=200)
        call(solr_conn)

    assert mock_request.call_args.kwargs["timeout"] == expected


# --- Raising on Solr errors (ETT-2015) -------------------------------------------------------


def _solr_response(status_code: int) -> requests.Response:
    """A real requests.Response, so raise_for_status() behaves exactly like it does for Solr."""
    response = requests.Response()
    response.status_code = status_code
    response.url = "http://solrupdate/json/docs"
    return response


def test_post_returns_the_response_when_solr_accepts_the_data(
    solr_connection: HTSolrConnection,
) -> None:
    with patch("ht_utils.ht_solr.requests.post") as mock_post:
        mock_post.return_value = _solr_response(200)

        response = solr_connection.post("/update/json/docs", '[{"id": "mdp.1"}]')

    assert response.status_code == 200


@pytest.mark.parametrize("status_code", [400, 401, 404, 500, 503])
def test_index_documents_raises_when_solr_answers_with_an_error(
    solr_connection: HTSolrConnection, status_code: int
) -> None:
    with patch("ht_utils.ht_solr.requests.post") as mock_post:
        mock_post.return_value = _solr_response(status_code)

        with pytest.raises(requests.exceptions.HTTPError) as error:
            solr_connection.post("/update/json/docs", '[{"id": "mdp.1"}]')

    # The indexer's failure classifier reads the status from the exception
    assert error.value.response is not None
    assert error.value.response.status_code == status_code


def test_get_solr_status_still_returns_error_responses(solr_connection: HTSolrConnection) -> None:
    """The solr_query /ping endpoint reports Solr's status code, so this one must not raise."""
    with patch("ht_utils.ht_solr.requests.get") as mock_get:
        mock_get.return_value = _solr_response(503)

        response = solr_connection.get_solr_status()

    assert response.status_code == 503


@pytest.mark.parametrize("value", [0, -1])
@pytest.mark.parametrize("name", ["read_timeout", "connect_timeout"])
def test_a_timeout_that_is_not_positive_is_rejected(name: str, value: float) -> None:
    with pytest.raises(ValueError, match=re.compile(f"{name}\n.*greater than 0", re.MULTILINE)):
        if name == "read_timeout":
            HTSolrParameters(url="http://solr", read_timeout=value)
        else:
            HTSolrParameters(url="http://solr", connect_timeout=value)


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
@pytest.mark.parametrize("name", ["read_timeout", "connect_timeout"])
def test_a_timeout_that_is_not_finite_is_rejected(name: str, value: float) -> None:
    with pytest.raises(ValueError, match=re.compile(f"{name}\n.*finite number", re.MULTILINE)):
        if name == "read_timeout":
            HTSolrParameters(url="http://solr", read_timeout=value)
        else:
            HTSolrParameters(url="http://solr", connect_timeout=value)


@pytest.mark.parametrize(
    "solr_url",
    [
        pytest.param("http://solr:8983/solr/catalog", id="without-trailing-slash"),
        pytest.param("http://solr:8983/solr/catalog/", id="with-trailing-slash"),
    ],
)
def test_query_stream_has_single_slash_before_query(solr_url: str) -> None:
    """Use case: solr_url with or without trailing slash is handled correctly"""
    solr_conn = HTSolrConnection(HTSolrParameters(url=solr_url))

    with patch("ht_utils.ht_solr.requests.post") as mock_request:
        solr_conn.query_stream({"q": "*:*"})
        assert mock_request.call_args.args[0] == "http://solr:8983/solr/catalog/query"


def solr_test_parameters() -> HTSolrParameters:
    return HTSolrParameters(_env_prefix="SOLR_TEST_", url="http://solr")


def test_solr_params_read_connect_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLR_TEST_CONNECT_TIMEOUT", "99.9")

    assert solr_test_parameters().connect_timeout == 99.9


def test_solr_params_read_read_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLR_TEST_READ_TIMEOUT", "12.3")

    assert solr_test_parameters().read_timeout == 12.3


def test_solr_params_read_creds_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLR_TEST_USERNAME", "catalog-user")
    monkeypatch.setenv("SOLR_TEST_PASSWORD", "catalog-pass")

    solr_params = solr_test_parameters()
    assert solr_params.username == "catalog-user"
    assert solr_params.password is not None
    assert solr_params.password.get_secret_value() == "catalog-pass"
