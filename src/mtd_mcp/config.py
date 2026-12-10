"""Settings for the mtd-mcp server, loaded from environment variables / .env.

Design note: the HMRC base URL is *not* configurable to an arbitrary value. It is
validated against an allow-list containing only the sandbox host, so a mistyped
or malicious .env cannot point this project at production HMRC. That turns the
"sandbox only" rule from a convention into something the code enforces.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import HttpUrl, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SANDBOX_HOST = "test-api.service.hmrc.gov.uk"


class Settings(BaseSettings):
    """Everything the server needs, read from env vars prefixed ``HMRC_``.

    Example: ``HMRC_CLIENT_ID`` populates ``client_id``.
    """

    model_config = SettingsConfigDict(
        env_prefix="HMRC_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Treat `HMRC_CLIENT_ID=` (blank, as in .env.example) as missing, not "".
        env_ignore_empty=True,
    )

    base_url: HttpUrl = HttpUrl(f"https://{SANDBOX_HOST}")
    client_id: str
    # SecretStr hides the value in repr() and logs; call .get_secret_value() to use it.
    client_secret: SecretStr
    # A plain str, not HttpUrl: HMRC compares it character-for-character with the
    # URI registered on the app, and HttpUrl may normalise it (e.g. a trailing "/").
    redirect_uri: str = "http://localhost:8765/callback"
    request_timeout_seconds: float = 30.0
    # Fernet key that encrypts .tokens/*. Generate with `quarterly-auth new-key`.
    token_key: SecretStr | None = None
    token_dir: Path = Path(".tokens")
    # Optional sandbox Gov-Test-Scenario header, e.g. "STATEFUL".
    test_scenario: str | None = None

    @field_validator("base_url")
    @classmethod
    def _sandbox_only(cls, value: HttpUrl) -> HttpUrl:
        if value.scheme != "https" or value.host != SANDBOX_HOST:
            raise ValueError(
                f"Only the HMRC sandbox ({SANDBOX_HOST}) is allowed; got {value.host!r}."
            )
        return value


class SettingsError(Exception):
    """Configuration is missing or invalid; the message says what to fix."""


def load_settings() -> Settings:
    """Build Settings, turning pydantic's ValidationError into a short message that
    names the environment variables to set, instead of a traceback.

    The message never includes values: they may be secrets.
    """
    try:
        return Settings()
    except ValidationError as e:
        problems = []
        for err in e.errors():
            var = "HMRC_" + "_".join(str(part) for part in err["loc"]).upper()
            if err["type"] == "missing":
                problems.append(f"{var} is not set")
            else:
                problems.append(f"{var}: {err['msg']}")  # msg describes the rule, not the value
        details = "\n  ".join(problems)
        # `from None`: pydantic's original error echoes the input values, which may be secret.
        raise SettingsError(
            f"Configuration problem in .env (see .env.example):\n  {details}"
        ) from None
