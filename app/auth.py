"""Password hashing + signed session tokens. Stdlib only, no new deps.

Passwords: PBKDF2-HMAC-SHA256, 600k iterations, 16-byte random salt, stored as
``salt_hex$hash_hex``. Verification is constant-time.

Sessions: a stateless signed token ``base64url(payload).hmac_sha256(secret, body)``.
The signing secret is a per-install random value persisted in the DB, so tokens
are tied to this instance and die with it. Expiry is checked on verify.
"""
import base64
import hashlib
import hmac
import json
import secrets
import time

_PBKDF2_ITERATIONS = 600_000
_SALT_BYTES = 16
_DK_BYTES = 32
_SESSION_TTL = 60 * 60 * 24 * 30  # 30 days


def hash_password(password: str) -> str:
    """Return ``salt_hex$hash_hex`` for a plaintext password."""
    salt = secrets.token_bytes(_SALT_BYTES)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS, dklen=_DK_BYTES
    )
    return f"{salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check of a plaintext password against a stored hash."""
    if not stored or "$" not in stored:
        return False
    salt_hex, _, dk_hex = stored.partition("$")
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except ValueError:
        return False
    if not salt or not expected:
        return False
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS, dklen=len(expected)
    )
    return hmac.compare_digest(dk, expected)


def make_session(secret: str, ttl: int = _SESSION_TTL) -> str:
    """Mint a signed session token valid for ``ttl`` seconds."""
    payload = {"exp": int(time.time()) + ttl}
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_session(token: str | None, secret: str) -> bool:
    """True if the token is well-formed, correctly signed, and unexpired."""
    if not token or not secret or "." not in token:
        return False
    body, _, sig = token.rpartition(".")
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        pad = "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    exp = payload.get("exp")
    return isinstance(exp, (int, float)) and exp > time.time()