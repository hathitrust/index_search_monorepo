import pytest
from ht_utils.ht_env_config import HTEnvConfig


class TestHTEnvConfig:
    def test_log_level_from_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        assert HTEnvConfig().log_level == "DEBUG"

    def test_sdr_dir_from_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SDR_DIR", "/some-location")
        assert HTEnvConfig().sdr_dir == "/some-location"
