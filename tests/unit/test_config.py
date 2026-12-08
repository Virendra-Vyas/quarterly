import pytest
from pydantic import ValidationError

from mtd_mcp.config import Settings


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
