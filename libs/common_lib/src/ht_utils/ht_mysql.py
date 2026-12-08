import threading
from typing import Any

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL, create_engine, exc, text
from sqlalchemy.engine import Engine

from ht_utils.ht_logger import get_ht_logger
from ht_utils.ht_utils import get_general_error_message

logger = get_ht_logger(name=__name__)


class HTMysqlParameters(BaseSettings):
    host: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: SecretStr = Field(min_length=1)
    database: str = Field(min_length=1)

    pool_size: int = 1
    # Recycle connections after 30 minutes - Avoid timeout
    pool_recycle: int = 1800
    max_overflow: int = 10

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="MYSQL_HT_RO_")


class HTMysql:
    _engine: Engine | None = None  # Class variable to store the SQLAlchemy engine
    _lock = threading.Lock()  # Lock for thread-safe engine creation
    _mysql_params: HTMysqlParameters | None = None

    def __init__(self, mysql_params: HTMysqlParameters):
        """Initialize MySQL connection using SQLAlchemy engine with connection pooling.

        Opens and discards one connection to check if a bad credential or an
        unreachable host were provided, so it raises immediately here, instead of waiting for the the first
        service quering MySQL.
        """
        # TODO: Check if we need to handle disconnects and retries here or SQLAlchemy handles is enough
        with HTMysql._lock:
            if HTMysql._engine is None:
                url = URL.create(
                    "mysql+mysqlconnector",
                    username=mysql_params.username,
                    password=mysql_params.password.get_secret_value(),
                    host=mysql_params.host,
                    database=mysql_params.database,
                )
                # This set up will automatically reconnect if the connection is lost
                engine = create_engine(
                    url,
                    pool_size=mysql_params.pool_size,
                    pool_pre_ping=True,  # Check if connections are alive - test connection before using
                    pool_recycle=mysql_params.pool_recycle,
                    max_overflow=mysql_params.max_overflow,
                )
                try:
                    with engine.connect():
                        pass
                except exc.SQLAlchemyError as e:
                    logger.error(
                        f"Unable to connect to MySQL: {get_general_error_message('DatabaseConnection', e)}"
                    )
                    raise
                HTMysql._engine = engine
                HTMysql._mysql_params = mysql_params
                logger.info(f"SQLAlchemy engine created with pool size {mysql_params.pool_size}")
            elif HTMysql._mysql_params != mysql_params:
                raise RuntimeError("Engine already created with different configuration.")

    @classmethod
    def _get_engine(cls) -> Engine:
        if cls._engine is None:
            raise RuntimeError("HTMysql engine not initialized")
        return cls._engine

    def query_mysql(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Execute a query in MySQL and return the results as a list of dictionaries
        :param query: The SQL query to execute
        :param params: Optional dictionary of parameters to bind to the query
        :return: List of dictionaries representing the query results; [] only when the query
            matched no rows
        :raises sqlalchemy.exc.SQLAlchemyError: if the query fails, so callers can tell an
            error from an empty result
        :raises ValueError: if the query is empty or blank (a caller bug, not "no rows")
        """

        if not query or not query.strip():
            raise ValueError("query must not be empty")
        try:
            with self._get_engine().connect() as conn:
                result = conn.execute(text(query), params or {})
                # Use row._mapping to retorn a RowMapping object that behaves like a dictionary
                rows = [dict(row._mapping) for row in result]
                return rows
        except exc.SQLAlchemyError as e:
            logger.error(f"MySQL Query Error: {get_general_error_message('DatabaseQuery', e)}")
            raise


def get_mysql_conn(**kwargs: Any) -> HTMysql:
    """Connection info must be provided as environment variables:

    MYSQL_HT_RO_HOST
    MYSQL_HT_RO_USERNAME
    MYSQL_HT_RO_PASSWORD
    MYSQL_HT_RO_DATABASE

    Keyword arguments will be passed on to HTMysqlParameters to override defaults there.
    :return: HTMysql instance
    """
    mysql_params = HTMysqlParameters(**kwargs)

    logger.info(f"Connecting to MySql_Host: {mysql_params.host} database: {mysql_params.database}")

    ht_mysql = HTMysql(mysql_params)

    logger.info(f"Connected to MySql database `{mysql_params.database}`")

    return ht_mysql
