from pydantic_settings import BaseSettings, SettingsConfigDict


class HTEnvConfig(BaseSettings):
    """Object for configuration as defined by environment variables.

    This gives a single place to define what environment variables are used, to
    fetch them when needed, and to usefully report errors when missing.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"
    sdr_dir: str | None = None


ht_env_config = HTEnvConfig()
