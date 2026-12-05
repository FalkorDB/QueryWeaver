"""Saved data-source connection URLs, encrypted at rest.

Connecting a database saves its URL -- password included -- on the graph's
``Database`` node, because every later question has to reach that database
again. Anyone who can read the graph (a FalkorDB backup, a shared instance, the
FalkorDB browser) could read the password straight off that node, so the URL is
sealed before it is written and opened again when it is read.

The key comes from ``CONNECTION_ENCRYPTION_KEY`` and never from FalkorDB:
keeping it beside the ciphertext would protect nothing. Any long random string
works; HKDF-SHA256 turns it into a Fernet key.

What happens without a key follows the rule ``api.mail`` uses for its console
transport. A missing key is reached by *omitting* configuration, so it must not
quietly turn into "passwords in plaintext":

* ``APP_ENV=development`` -- the URL is stored as plaintext and a warning is
  logged, so a laptop works with no extra setup;
* anywhere else -- saving a new connection is refused with a message that names
  the variable.

URLs saved before this module existed are plaintext. They keep working, and
they are re-encrypted the next time they are read once a key is configured.

Changing the key makes every connection sealed with the old one unreadable;
those databases have to be connected again.
"""

import base64
import functools
import logging
import os
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

KEY_ENV_VAR = "CONNECTION_ENCRYPTION_KEY"

# Bumped if the derivation or the cipher ever changes, so values sealed by an
# older scheme can still be recognised.
SEALED_PREFIX = "enc:v1:"

# HKDF does no key stretching, so the secret itself has to carry the entropy.
# ``openssl rand -base64 32`` gives 44 characters.
MIN_KEY_LENGTH = 32

_HKDF_INFO = b"queryweaver/stored-connection-url/v1"


class StoredConnectionError(Exception):
    """A saved connection cannot be written or read.

    The message is meant for the person using QueryWeaver: it names what is
    wrong and never contains the URL.
    """


def _configured_key() -> Optional[str]:
    value = os.getenv(KEY_ENV_VAR, "").strip()
    return value or None


def plaintext_allowed() -> bool:
    """Whether a URL may be stored unencrypted when no key is configured.

    Only an explicit ``APP_ENV=development`` opts in, as in
    ``api.mail.console_transport_allowed``.
    """
    app_env = os.getenv("APP_ENV")
    return app_env is not None and app_env.strip().lower() == "development"


@functools.lru_cache(maxsize=4)
def _fernet_for(secret: str) -> Fernet:
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_HKDF_INFO,
    ).derive(secret.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(derived))


def _key_problem(secret: Optional[str]) -> Optional[str]:
    if secret is not None and len(secret) < MIN_KEY_LENGTH:
        return (
            f"{KEY_ENV_VAR} is set but shorter than {MIN_KEY_LENGTH} characters. "
            "Set it to a long random value (for example the output of "
            "`openssl rand -base64 32`) and restart QueryWeaver."
        )
    return None


def _fernet() -> Optional[Fernet]:
    """The cipher for the configured key, or ``None`` when no key is set."""
    secret = _configured_key()
    problem = _key_problem(secret)
    if problem:
        raise StoredConnectionError(problem)
    return _fernet_for(secret) if secret else None


def storage_problem() -> Optional[str]:
    """Why a connection cannot be saved right now, or ``None`` if it can.

    Checked before a connect or a schema refresh does any work, so a deployment
    that cannot store the URL fails before introspection, LLM calls, or -- for
    a refresh -- dropping the graph it is about to rebuild.
    """
    secret = _configured_key()
    if secret is not None:
        return _key_problem(secret)
    if plaintext_allowed():
        return None
    return (
        f"Saving a database connection requires {KEY_ENV_VAR} to be set on the "
        "server, so the connection's password is not stored in plaintext. Ask "
        "your administrator to set it (or set APP_ENV=development for local "
        "use), then connect again."
    )


def is_sealed(stored: Optional[str]) -> bool:
    """Whether *stored* was written by :func:`seal_connection_url`."""
    return isinstance(stored, str) and stored.startswith(SEALED_PREFIX)


def seal_connection_url(url: str) -> str:
    """Return the form of *url* to write to the graph.

    Raises:
        StoredConnectionError: No usable key and plaintext is not allowed.
    """
    cipher = _fernet()
    if cipher is not None:
        token = cipher.encrypt(url.encode("utf-8")).decode("ascii")
        return SEALED_PREFIX + token

    problem = storage_problem()
    if problem:
        raise StoredConnectionError(problem)

    logging.warning(
        "%s is not set: storing the database connection URL in plaintext "
        "(allowed because APP_ENV=development)",
        KEY_ENV_VAR,
    )
    return url


def open_connection_url(stored: str) -> str:
    """Return the usable URL for a value read from the graph.

    Plaintext values -- saved before encryption existed, or in development
    without a key -- are returned unchanged.

    Raises:
        StoredConnectionError: The value is encrypted and the configured key is
            missing, too short, or not the one it was sealed with.
    """
    if not is_sealed(stored):
        return stored

    cipher = _fernet()
    if cipher is None:
        raise StoredConnectionError(
            "This database's saved connection is encrypted, but "
            f"{KEY_ENV_VAR} is not set on the server. Restore the key it was "
            "saved with, or connect the database again."
        )
    try:
        return cipher.decrypt(stored[len(SEALED_PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError) as exc:
        raise StoredConnectionError(
            "This database's saved connection could not be decrypted with the "
            f"current {KEY_ENV_VAR}. Restore the key it was saved with, or "
            "connect the database again."
        ) from exc


def resealed_if_legacy(stored: Optional[str]) -> Optional[str]:
    """Encrypted form of a plaintext value, when a key is configured.

    Returns ``None`` when there is nothing to migrate: the value is empty,
    already sealed, or no key is set.
    """
    if not stored or not isinstance(stored, str) or is_sealed(stored):
        return None
    if _configured_key() is None:
        return None
    return seal_connection_url(stored)
