from dotenv import load_dotenv
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()


# TODO inherit from BaseSettings
class MysqlConnectionParameters(BaseModel):
    host: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: SecretStr = Field(min_length=1)
    database: str = Field(min_length=1)


class HTEnvConfig(BaseSettings):
    """Object for configuration as defined by environment variables.

    This gives a single place to define what environment variables are used, to
    fetch them when needed, and to usefully report errors when missing.
    """

    model_config = SettingsConfigDict(
        env_nested_delimiter="_", nested_model_default_partial_update=True
    )

    log_level: str = "INFO"
    sdr_dir: str

    mysql_ht_ro: MysqlConnectionParameters


ht_env_config = HTEnvConfig()
