import pytest
from ht_utils.ht_env_config import HTEnvConfig
from pydantic import ValidationError


class TestHTEnvConfig:
    @pytest.mark.parametrize(
        ("var", "validation_error"),
        [
            pytest.param("MYSQL_HT_RO_PASSWORD", "mysql_ht_ro.password"),
            pytest.param("MYSQL_HT_RO_USERNAME", "mysql_ht_ro.username"),
        ],
    )
    def test_raises_error_when_missing(
        self, var: str, validation_error: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(var, raising=False)

        with pytest.raises(ValidationError, match=validation_error):
            HTEnvConfig()

    @pytest.mark.parametrize(
        ("var", "validation_error"),
        [
            pytest.param("MYSQL_HT_RO_PASSWORD", "mysql_ht_ro.password"),
            pytest.param("MYSQL_HT_RO_USERNAME", "mysql_ht_ro.username"),
        ],
    )
    def test_raises_error_when_empty(
        self, var: str, validation_error: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(var, "")

        with pytest.raises(ValidationError, match=validation_error):
            HTEnvConfig()
