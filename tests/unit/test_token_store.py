from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from mtd_mcp.token_store import EncryptedStore, TokenSet, TokenStoreError, new_key


def tokens() -> TokenSet:
    return TokenSet(
        access_token=SecretStr("access-123"),
        refresh_token=SecretStr("refresh-456"),
        expires_at=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        scope="read:self-assessment",
    )


def test_round_trip_keeps_secret_values(tmp_path: Path) -> None:
    store = EncryptedStore(tmp_path, SecretStr(new_key()))
    store.save("t", tokens())

    loaded = store.load("t", TokenSet)

    assert loaded is not None
    assert loaded.refresh_token.get_secret_value() == "refresh-456"


def test_file_on_disk_is_not_plaintext(tmp_path: Path) -> None:
    EncryptedStore(tmp_path, SecretStr(new_key())).save("t", tokens())

    raw = (tmp_path / "t.enc").read_bytes()

    assert b"refresh-456" not in raw
    assert b"access-123" not in raw


def test_secrets_stay_masked_in_normal_dumps() -> None:
    assert "refresh-456" not in tokens().model_dump_json()


def test_wrong_key_gives_clear_error(tmp_path: Path) -> None:
    EncryptedStore(tmp_path, SecretStr(new_key())).save("t", tokens())

    with pytest.raises(TokenStoreError, match="wrong HMRC_TOKEN_KEY"):
        EncryptedStore(tmp_path, SecretStr(new_key())).load("t", TokenSet)


def test_tampered_file_is_rejected(tmp_path: Path) -> None:
    store = EncryptedStore(tmp_path, SecretStr(new_key()))
    store.save("t", tokens())
    path = tmp_path / "t.enc"
    data = bytearray(path.read_bytes())
    data[20] ^= 1  # flip one bit
    path.write_bytes(bytes(data))

    with pytest.raises(TokenStoreError):
        store.load("t", TokenSet)


def test_missing_file_loads_as_none(tmp_path: Path) -> None:
    assert EncryptedStore(tmp_path, SecretStr(new_key())).load("nope", TokenSet) is None


def test_missing_key_explains_how_to_fix() -> None:
    with pytest.raises(TokenStoreError, match="quarterly-auth new-key"):
        EncryptedStore(Path("."), None)


def test_expires_within() -> None:
    t = tokens()
    assert t.expires_within(timedelta(minutes=5), now=t.expires_at - timedelta(minutes=4))
    assert not t.expires_within(timedelta(minutes=5), now=t.expires_at - timedelta(minutes=6))


def test_failed_write_keeps_the_previous_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = EncryptedStore(tmp_path, SecretStr(new_key()))
    store.save("t", tokens())  # the existing, valid token pair

    def crash(*_args: object) -> None:
        raise OSError("simulated crash during replace")

    monkeypatch.setattr("mtd_mcp.token_store.os.replace", crash)
    newer = tokens().model_copy(update={"refresh_token": SecretStr("refresh-NEW")})
    with pytest.raises(OSError, match="simulated crash"):
        store.save("t", newer)

    loaded = store.load("t", TokenSet)
    assert loaded is not None
    assert loaded.refresh_token.get_secret_value() == "refresh-456"  # old pair intact
    assert [p.name for p in tmp_path.iterdir()] == ["t.enc"]  # no temp file left


def test_save_overwrites_existing_file(tmp_path: Path) -> None:
    store = EncryptedStore(tmp_path, SecretStr(new_key()))
    store.save("t", tokens())
    store.save("t", tokens().model_copy(update={"refresh_token": SecretStr("refresh-NEW")}))

    loaded = store.load("t", TokenSet)
    assert loaded is not None
    assert loaded.refresh_token.get_secret_value() == "refresh-NEW"
