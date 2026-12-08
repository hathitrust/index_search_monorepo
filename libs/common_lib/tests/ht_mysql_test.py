import threading
import time
from collections.abc import Generator
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy.exc
from ht_utils.ht_mysql import HTMysql, HTMysqlParameters, get_mysql_conn
from ht_utils.testing import capture_logs
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool


@pytest.fixture(autouse=True)
def reset_ht_mysql_singleton() -> Generator[None]:
    """HTMysql._engine/_mysql_params are class-level singletons; reset them before each
    test so tests don't depend on execution order or leak config across the test session."""
    HTMysql._engine = None
    HTMysql._mysql_params = None
    yield
    HTMysql._engine = None
    HTMysql._mysql_params = None


def fake_mysql_parameters() -> HTMysqlParameters:
    return HTMysqlParameters(
        _env_prefix="MYSQL_TEST_",
        host="host",
        username="user",
        password="pass",
        database="db",
    )


class TestHTMysqlParameters:
    class TestHTEnvConfig:
        @pytest.mark.parametrize(
            ("var", "validation_error"),
            [
                pytest.param("MYSQL_TEST_PASSWORD", "password"),
                pytest.param("MYSQL_TEST_USERNAME", "username"),
            ],
        )
        def test_raises_error_when_missing(
            self, var: str, validation_error: str, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            monkeypatch.delenv(var, raising=False)

            with pytest.raises(ValidationError, match=validation_error):
                HTMysqlParameters(_env_prefix="MYSQL_TEST_")

        @pytest.mark.parametrize(
            ("var", "validation_error"),
            [
                pytest.param("MYSQL_TEST_PASSWORD", "password"),
                pytest.param("MYSQL_TEST_USERNAME", "username"),
            ],
        )
        def test_raises_error_when_empty(
            self, var: str, validation_error: str, monkeypatch: pytest.MonkeyPatch
        ) -> None:
            monkeypatch.setenv(var, "")

            with pytest.raises(ValidationError, match=validation_error):
                HTMysqlParameters(_env_prefix="MYSQL_TEST_")


class TestHTMysql:
    @patch("ht_utils.ht_mysql.create_engine")
    def test_init_raises_when_database_is_unreachable(self, mock_create_engine: MagicMock) -> None:
        """A bad password or unreachable host must fail at construction time,
        not be silently until the first query happens to run."""
        mock_create_engine.return_value.connect.side_effect = sqlalchemy.exc.SQLAlchemyError(
            "Access denied for user"
        )

        with pytest.raises(sqlalchemy.exc.SQLAlchemyError):
            get_mysql_conn()

    @patch("ht_utils.ht_mysql.create_engine")
    def test_second_construction_with_same_config_reuses_the_engine(
        self, mock_create_engine: MagicMock
    ) -> None:
        HTMysql(fake_mysql_parameters())
        engine_after_first = HTMysql._engine

        HTMysql(fake_mysql_parameters())

        assert HTMysql._engine is engine_after_first
        mock_create_engine.assert_called_once()

    @patch("ht_utils.ht_mysql.create_engine")
    def test_second_construction_with_different_config_raises(
        self, mock_create_engine: MagicMock
    ) -> None:
        HTMysql(fake_mysql_parameters())

        with pytest.raises(
            RuntimeError, match="Engine already created with different configuration"
        ):
            HTMysql(
                HTMysqlParameters(
                    host="other_host", username="user", password="pass", database="db"
                )
            )

    def test_get_engine_raises_before_any_construction(self) -> None:
        with pytest.raises(RuntimeError, match="HTMysql engine not initialized"):
            HTMysql._get_engine()

    def test_concurrent_construction_with_same_config_creates_engine_exactly_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression test for the _lock: without it, two threads could both observe
        _engine is None and each call create_engine(), leaving the second one to silently
        win. Slowing create_engine down widens the race window so the test would actually
        catch a regression, rather than passing by luck on a fast machine.
        """
        created_engines: list[object] = []

        def slow_create_engine(*args: object, **kwargs: object) -> MagicMock:
            time.sleep(0.01)
            engine = MagicMock()
            created_engines.append(engine)
            return engine

        monkeypatch.setattr("ht_utils.ht_mysql.create_engine", slow_create_engine)

        threads = [
            threading.Thread(target=HTMysql, args=(fake_mysql_parameters(),)) for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(created_engines) == 1

    @pytest.mark.parametrize("blank_query", ["", "   ", "\n\t"])
    @patch("ht_utils.ht_mysql.create_engine")
    def test_query_mysql_raises_for_blank_query(
        self, mock_create_engine: MagicMock, blank_query: str
    ) -> None:
        ht_mysql = get_mysql_conn()

        with pytest.raises(ValueError, match="must not be empty"):
            ht_mysql.query_mysql(blank_query)

        # A blank query is rejected before any connection is used
        mock_create_engine.return_value.connect.assert_called_once()  # only the constructor's check

    @patch("ht_utils.ht_mysql.create_engine")
    def test_query_mysql_raises_on_sqlalchemy_error(self, mock_create_engine: MagicMock) -> None:
        # Construct successfully first (the fail-fast connect check in __init__ must
        # pass), then break the *next* connect() call, made by query_mysql itself.
        ht_mysql = get_mysql_conn()
        mock_create_engine.return_value.connect.side_effect = sqlalchemy.exc.SQLAlchemyError("boom")

        with pytest.raises(sqlalchemy.exc.SQLAlchemyError, match="boom"):
            ht_mysql.query_mysql("SELECT 1")

    def test_connection_error_is_logged_and_raised_without_the_password(self) -> None:
        # Real mysql-connector error (no mock): nothing is listening for these made-up
        # credentials, so the driver refuses or rejects the connection. The password is
        # deliberately different from the username so a leak can't hide behind it.
        secret = "S3cr3t-Pa55word-do-not-log"

        with capture_logs() as entries, pytest.raises(sqlalchemy.exc.SQLAlchemyError) as exc_info:
            HTMysql(
                HTMysqlParameters(
                    host="default.invalid",
                    username="some-user",
                    password=secret,
                    database="some_database",
                )
            )

        errors = [e for e in entries if e["log_level"] == "error"]
        assert errors
        assert all(secret not in str(e) for e in errors)
        assert secret not in str(exc_info.value)

    def test_query_mysql_raises_when_connection_pool_is_exhausted(self) -> None:
        # A real (SQLite) pool of one connection with no overflow: the second caller waits
        # pool_timeout seconds and SQLAlchemy raises. This must reach the caller, not become [].
        engine = create_engine(
            "sqlite://",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=0.1,
            connect_args={"check_same_thread": False},
        )
        HTMysql._engine = engine
        ht_mysql = HTMysql.__new__(HTMysql)

        with engine.connect(), pytest.raises(sqlalchemy.exc.TimeoutError):
            ht_mysql.query_mysql("SELECT 1")

        assert issubclass(sqlalchemy.exc.TimeoutError, sqlalchemy.exc.SQLAlchemyError)

    @patch("ht_utils.ht_mysql.create_engine")
    def test_query_mysql_returns_empty_list_when_no_rows_match(
        self, mock_create_engine: MagicMock
    ) -> None:
        ht_mysql = get_mysql_conn()
        conn = mock_create_engine.return_value.connect.return_value.__enter__.return_value
        conn.execute.return_value = []

        assert ht_mysql.query_mysql("SELECT 1 WHERE 0") == []

    @patch("ht_utils.ht_mysql.create_engine")
    def test_query_mysql_returns_rows_as_dicts(self, mock_create_engine: MagicMock) -> None:
        ht_mysql = get_mysql_conn()
        row = MagicMock()
        row._mapping = {"member_id": "umich"}
        conn = mock_create_engine.return_value.connect.return_value.__enter__.return_value
        conn.execute.return_value = [row]

        assert ht_mysql.query_mysql("SELECT member_id FROM t") == [{"member_id": "umich"}]
