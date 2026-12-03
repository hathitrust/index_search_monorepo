import itertools
from typing import Any
from unittest.mock import Mock

import pytest
import sqlalchemy.exc
from document_generator.mysql_data_extractor import (
    DATABASE_MAX_RETRIES,
    MysqlMetadataExtractor,
    create_coll_id_field,
)
from ht_utils.testing import assert_log_entry, capture_logs


class TestMysqlMetadataExtractorBoundParams:
    def test_add_large_coll_id_field_binds_doc_id(self) -> None:
        db_conn = Mock()
        db_conn.query_mysql.return_value = []
        extractor = MysqlMetadataExtractor(db_conn)

        extractor.add_large_coll_id_field("mdp.39015012345678")

        args, kwargs = db_conn.query_mysql.call_args
        query = args[0]
        assert "mdp.39015012345678" not in query
        assert kwargs["params"]["doc_id"] == "mdp.39015012345678"

    def test_add_rights_field_binds_namespace_and_id(self) -> None:
        db_conn = Mock()
        db_conn.query_mysql.return_value = []
        extractor = MysqlMetadataExtractor(db_conn)

        extractor.add_rights_field("mdp.39015012345678")

        args, kwargs = db_conn.query_mysql.call_args
        query = args[0]
        assert "mdp" not in query
        assert "39015012345678" not in query
        assert kwargs["params"] == {"namespace": "mdp", "id": "39015012345678"}

    def test_add_rights_field_query_text_is_constant_regardless_of_sql_injection_payload(
        self,
    ) -> None:

        db_conn = Mock()
        db_conn.query_mysql.return_value = []
        extractor = MysqlMetadataExtractor(db_conn)

        extractor.add_rights_field("mdp.39015012345678")
        benign_query = db_conn.query_mysql.call_args.args[0]

        db_conn.query_mysql.reset_mock()
        extractor.add_rights_field('mdp.39015012345678" OR "1"="1')
        payload_query = db_conn.query_mysql.call_args.args[0]

        assert benign_query == payload_query


class TestMysqlMetadataExtractorCollections:
    def test_create_coll_id_field_with_contents(self) -> None:
        entry = create_coll_id_field(
            [{"MColl_ID": 100}, {"MColl_ID": 10}, {"MColl_ID": 9}, {"MColl_ID": 10}]
        )
        assert entry == {"coll_id": [9, 10, 100]}


class TestMysqlMetadataExtractorLogs:
    def test_the_query_log_has_the_ht_id_as_a_field(self) -> None:
        db_conn = Mock()
        db_conn.query_mysql.return_value = []
        extractor = MysqlMetadataExtractor(db_conn)

        with capture_logs() as entries:
            extractor.add_rights_field("mdp.39015012345678")

        assert_log_entry(entries, event="MySQL query", ht_id="mdp.39015012345678")


class TestMysqlMetadataExtractorDatabaseErrors:
    """A MySQL error must reach the caller (the generator logs it with the ht_id and rejects the
    message) and must not produce a document with missing rights or collection data."""

    @pytest.mark.parametrize(
        "failing_call",
        [
            pytest.param(0, id="rights-query-fails"),
            pytest.param(1, id="large-collection-query-fails"),
        ],
    )
    def test_retrieve_mysql_data_raises_when_a_query_fails(self, failing_call: int) -> None:
        results: list[Any] = [[{"attr": "pd"}], []]
        results[failing_call] = sqlalchemy.exc.SQLAlchemyError("mysql down")
        db_conn = Mock()
        db_conn.query_mysql.side_effect = results
        extractor = MysqlMetadataExtractor(db_conn)

        with pytest.raises(sqlalchemy.exc.SQLAlchemyError, match="mysql down"):
            extractor.retrieve_mysql_data("mdp.39015012345678")

    def test_retrieve_mysql_data_with_empty_results_returns_an_entry(self) -> None:
        db_conn = Mock()
        db_conn.query_mysql.return_value = []
        extractor = MysqlMetadataExtractor(db_conn)

        entry = extractor.retrieve_mysql_data("mdp.39015012345678")

        # Genuinely empty results are not an error: no rights, and the "no large collection" marker
        assert entry == {"coll_id": [0]}


class TestMysqlMetadataExtractorDatabaseRetry:
    """A transient MySQL error causes the query to be retried a bounded number of times before raising."""

    def test_retrieve_mysql_data_retries_until_success(self) -> None:
        db_conn = Mock()
        err = sqlalchemy.exc.OperationalError(
            statement="SELECT * FROM test", params={}, orig=Exception("something went wrong")
        )
        db_conn.query_mysql.side_effect = itertools.chain([err, err], itertools.repeat([]))
        extractor = MysqlMetadataExtractor(db_conn)
        entry = extractor.retrieve_mysql_data("mdp.39015012345678")
        assert entry == {"coll_id": [0]}

    def test_retrieve_mysql_data_raises_after_exhausting_retries(self) -> None:
        db_conn = Mock()
        err = sqlalchemy.exc.OperationalError(
            statement="SELECT * FROM test", params={}, orig=Exception("something went wrong")
        )
        db_conn.query_mysql.side_effect = [err for x in range(DATABASE_MAX_RETRIES + 1)]
        extractor = MysqlMetadataExtractor(db_conn)
        with capture_logs() as entries:
            with pytest.raises(sqlalchemy.exc.SQLAlchemyError, match="something went wrong"):
                extractor.retrieve_mysql_data("mdp.39015012345678")
        assert_log_entry(entries, event="MySQL retry 1", ht_id="mdp.39015012345678")
        assert_log_entry(entries, event="MySQL retry 2", ht_id="mdp.39015012345678")
        assert_log_entry(entries, event="MySQL retry 3", ht_id="mdp.39015012345678")
        assert_log_entry(entries, event="MySQL retry 4", ht_id="mdp.39015012345678")
        assert_log_entry(entries, level="warning", ht_id="mdp.39015012345678")
