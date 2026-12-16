"""Sealing secrets Orin keeps, such as an OAuth token, with a key only the deployment holds.

ORIN_ENCRYPTION_KEY is a Fernet key (AES-128-CBC with an HMAC-SHA256 check), made with
`uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
Without it Orin refuses to store such secrets rather than keep them in the clear.
"""

from cryptography.fernet import Fernet, InvalidToken

from orin.config import Settings


class NoKey(Exception):
    """ORIN_ENCRYPTION_KEY isn't set, or isn't a valid key."""


class Unreadable(Exception):
    """A sealed value that this key can't open: another key sealed it, or it was changed."""


def _fernet(settings: Settings) -> Fernet:
    key = settings.orin_encryption_key
    if key is None or not key.get_secret_value():
        raise NoKey("set ORIN_ENCRYPTION_KEY first")
    try:
        return Fernet(key.get_secret_value().encode())
    except ValueError as error:
        raise NoKey("ORIN_ENCRYPTION_KEY isn't a valid Fernet key") from error


def can_seal(settings: Settings) -> bool:
    try:
        _fernet(settings)
    except NoKey:
        return False
    return True


def seal(settings: Settings, text: str) -> str:
    return _fernet(settings).encrypt(text.encode()).decode()


def unseal(settings: Settings, sealed: str) -> str:
    try:
        return _fernet(settings).decrypt(sealed.encode()).decode()
    except InvalidToken as error:
        raise Unreadable("this value was sealed with another key") from error
