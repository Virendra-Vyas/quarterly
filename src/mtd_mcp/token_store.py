"""Encrypted local storage for OAuth tokens and sandbox test-user details.

Files live under ``.tokens/`` (git-ignored) and are encrypted with Fernet
(AES-128-CBC + HMAC-SHA256, from the ``cryptography`` package). The key comes from
``HMRC_TOKEN_KEY`` in .env, so a copied token file is useless without it.

Generate a key with:  uv run quarterly-auth new-key
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, FieldSerializationInfo, SecretStr, field_serializer


class StoredModel(BaseModel):
    """Base for models we persist. SecretStr fields stay masked in logs and normal
    dumps; only ``context={"reveal_secrets": True}`` (used by EncryptedStore) writes
    the real values.
    """

    @field_serializer("*", when_used="json")
    def _reveal_secrets(self, value: Any, info: FieldSerializationInfo) -> Any:
        if isinstance(value, SecretStr) and (info.context or {}).get("reveal_secrets"):
            return value.get_secret_value()
        return value


class TokenSet(StoredModel):
    """A user-restricted token pair as we keep it (not HMRC's wire format)."""

    access_token: SecretStr
    refresh_token: SecretStr
    expires_at: datetime  # absolute UTC time; HMRC gives a relative expires_in
    scope: str

    def expires_within(self, margin: timedelta, *, now: datetime | None = None) -> bool:
        return (now or datetime.now(UTC)) + margin >= self.expires_at


class TokenStoreError(Exception):
    pass


class EncryptedStore:
    """Reads and writes one pydantic model per file, encrypted at rest."""

    def __init__(self, directory: Path, key: SecretStr | None) -> None:
        if key is None:
            raise TokenStoreError(
                "HMRC_TOKEN_KEY is not set. Run `uv run quarterly-auth new-key` and put "
                "the output in .env."
            )
        self._dir = directory
        self._fernet = Fernet(key.get_secret_value().encode())

    def save(self, name: str, model: BaseModel) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        # Secrets are revealed only here, and only inside the encrypted blob.
        plaintext = model.model_dump_json(context={"reveal_secrets": True})
        self._path(name).write_bytes(self._fernet.encrypt(plaintext.encode()))

    def load[M: BaseModel](self, name: str, model_type: type[M]) -> M | None:
        path = self._path(name)
        if not path.exists():
            return None
        try:
            plaintext = self._fernet.decrypt(path.read_bytes())
        except InvalidToken as e:
            raise TokenStoreError(
                f"Could not decrypt {path}: wrong HMRC_TOKEN_KEY, or the file was altered."
            ) from e
        return model_type.model_validate_json(plaintext)

    def _path(self, name: str) -> Path:
        return self._dir / f"{name}.enc"


def new_key() -> str:
    return Fernet.generate_key().decode()
