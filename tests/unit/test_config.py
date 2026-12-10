from pathlib import Path

import pytest
from pydantic import ValidationError

from mtd_mcp.config import Settings, SettingsError, load_settings


def make(**overrides: str) -> Settings:
    # _env_file=None stops the test reading a developer's real .env file.
    values = {"client_id": "test-id", "client_secret": "test-secret", **overrides}
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_defaults_to_sandbox() -> None:
    assert make().base_url.host == "test-api.service.hmrc.gov.uk"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.service.hmrc.gov.uk",  # production
        "http://test-api.service.hmrc.gov.uk",  # sandbox host, but not https
        "https://test-api.service.hmrc.gov.uk.evil.example",  # look-alike host
    ],
)
def test_rejects_anything_but_sandbox(url: str) -> None:
    with pytest.raises(ValidationError, match="Only the HMRC sandbox"):
        make(base_url=url)


def test_secret_is_not_shown_in_repr() -> None:
    assert "test-secret" not in repr(make())


def test_load_settings_names_missing_vars_without_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    for var in ("HMRC_CLIENT_ID", "HMRC_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)

    with pytest.raises(SettingsError) as info:
        load_settings()

    message = str(info.value)
    assert "HMRC_CLIENT_ID is not set" in message
    assert "HMRC_CLIENT_SECRET is not set" in message


def test_blank_value_counts_as_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HMRC_CLIENT_ID", "")
    monkeypatch.setenv("HMRC_CLIENT_SECRET", "s")

    with pytest.raises(SettingsError, match="HMRC_CLIENT_ID is not set"):
        load_settings()


def test_settings_error_never_echoes_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HMRC_CLIENT_ID", "id")
    monkeypatch.setenv("HMRC_CLIENT_SECRET", "super-secret-value")
    monkeypatch.setenv("HMRC_BASE_URL", "https://api.service.hmrc.gov.uk")  # production: rejected

    with pytest.raises(SettingsError) as info:
        load_settings()

    assert "HMRC_BASE_URL" in str(info.value)
    assert "super-secret-value" not in str(info.value)
    assert info.value.__cause__ is None  # pydantic's error (which echoes inputs) is not chained
