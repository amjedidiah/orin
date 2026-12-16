"""Sealing what Orin keeps (an OAuth token, memory, conversations) with a key only the
deployment holds.

ORIN_ENCRYPTION_KEY is a Fernet key (AES-128-CBC with an HMAC-SHA256 check), made with
`uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
Without it Orin refuses to store a secret such as a token, and keeps memory and conversations
as plain text (the health check then says encryption is off). Keys listed in
ORIN_OLD_ENCRYPTION_KEYS still open what they sealed, while a rotation runs.
"""

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from orin.config import Settings


class NoKey(Exception):
    """ORIN_ENCRYPTION_KEY isn't set, or isn't a valid key."""


class Unreadable(Exception):
    """A sealed value that this key can't open: another key sealed it, or it was changed."""


def _fernet(settings: Settings) -> MultiFernet:
    """Seals with ORIN_ENCRYPTION_KEY; opens with it or any of ORIN_OLD_ENCRYPTION_KEYS."""
    key = settings.orin_encryption_key
    if key is None or not key.get_secret_value():
        raise NoKey("set ORIN_ENCRYPTION_KEY first")
    old = settings.orin_old_encryption_keys
    keys = [key.get_secret_value()]
    if old:
        keys += [k.strip() for k in old.get_secret_value().split(",") if k.strip()]
    try:
        return MultiFernet([Fernet(k.encode()) for k in keys])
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


def reseal_secret(settings: Settings, sealed: str) -> str:
    """A secret sealed by `seal`, sealed again with the current key (for a key rotation)."""
    try:
        return _fernet(settings).rotate(sealed.encode()).decode()
    except InvalidToken as error:
        raise Unreadable("a stored secret was sealed with a key Orin doesn't have") from error


class Cipher:
    """Seals memory and conversation text in the database with ORIN_ENCRYPTION_KEY.

    Whether a stored value is sealed is kept beside it (each table's `sealed` column), never
    guessed from the text, so any plain text written before a key was set still reads as it is,
    and a sealed value that no key opens fails instead of being shown as text.

    With no key it is off: text is stored as is, and sealed text can't be read. Older keys in
    ORIN_OLD_ENCRYPTION_KEYS still open what they sealed, so a key can be rotated (see
    scripts/rotate_key.py), while new text is always sealed with the current key. Old keys
    alone never seal anything: with no current key, they only read.
    """

    def __init__(self, keys: list[str] | None = None, current: bool = True) -> None:
        keys = [key for key in (keys or []) if key]
        try:
            fernets = [Fernet(key.encode()) for key in keys]
        except ValueError as error:
            raise NoKey("an encryption key isn't a valid Fernet key") from error
        # `current=False`: every key is a retired one, so nothing new is sealed with it.
        self._current = fernets[0] if fernets and current else None
        self._fernet = MultiFernet(fernets) if fernets else None

    @classmethod
    def from_settings(cls, settings: Settings) -> "Cipher":
        current = settings.orin_encryption_key
        old = settings.orin_old_encryption_keys
        keys = [current.get_secret_value()] if current and current.get_secret_value() else []
        has_current = bool(keys)
        if old:
            keys += [key.strip() for key in old.get_secret_value().split(",") if key.strip()]
        return cls(keys, current=has_current)

    @property
    def on(self) -> bool:
        """New text is sealed (a current key is set)."""
        return self._current is not None

    @property
    def can_read_sealed(self) -> bool:
        """Some key, current or old, can open sealed text."""
        return self._fernet is not None

    def seal(self, text: str) -> str:
        """`text` sealed with the current key, or as it is when encryption is off. Store
        `self.on` beside it, so it is read back the same way."""
        if self._current is None:
            return text
        return self._current.encrypt(text.encode()).decode()

    def open(self, value: str, sealed: bool) -> str:
        """A stored value as text; `sealed` is the flag stored beside it."""
        if not sealed:
            return value
        if self._fernet is None:
            raise Unreadable("this text is sealed; set ORIN_ENCRYPTION_KEY to read it")
        try:
            return self._fernet.decrypt(value.encode()).decode()
        except InvalidToken as error:
            raise Unreadable("this text was sealed with a key Orin doesn't have") from error

    def reseal(self, value: str, sealed: bool) -> str:
        """`value` sealed with the current key: plain text is sealed, older keys' re-sealed.
        Only call it with encryption on."""
        if self._current is None or self._fernet is None:
            raise NoKey("set ORIN_ENCRYPTION_KEY first")
        if not sealed:
            return self.seal(value)
        token = value.encode()
        if self._opens(self._current, token):
            return value  # already sealed with the current key
        try:
            return self._fernet.rotate(token).decode()
        except InvalidToken as error:
            raise Unreadable("this text was sealed with a key Orin doesn't have") from error

    @staticmethod
    def _opens(fernet: Fernet, token: bytes) -> bool:
        try:
            fernet.decrypt(token)
        except InvalidToken:
            return False
        return True


PLAIN = Cipher()
