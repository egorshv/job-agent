"""Local password provisioning and short-lived, account-bound access tokens."""

import re
from base64 import urlsafe_b64encode
from datetime import datetime
from hashlib import scrypt
from hmac import compare_digest
from secrets import token_bytes
from threading import BoundedSemaphore
from uuid import UUID

import jwt
from sqlalchemy import Engine

from search_engine.bootstrap import Problem
from search_engine.ports.accounts import Account, Login, Token
from search_engine.storage.accounts import get_account, get_credential, put_credential
from search_engine.storage.users import get_or_create_user

ISSUER = "job-agent"
AUDIENCE = "job-search-engine"
LIFETIME = 1800
# Each derivation uses 32 MiB. Never let a burst exhaust the process's memory.
_PASSWORD_SLOTS = BoundedSemaphore(2)


def _derive(password: str, salt: bytes) -> bytes:
    return scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, dklen=32, maxmem=64 * 1024**2)


def set_password(engine: Engine, username: str, password: str, at: datetime) -> Account:
    """Trusted local administration only. Changing the password rotates the JWT version."""
    if (
        not username.strip()
        or len(username) > 256
        or "\x00" in username
        or not 12 <= len(password) <= 1024
        or not password.strip()
    ):
        raise ValueError("Invalid username or password length")
    salt = token_bytes(16)
    encoded = f"scrypt-v1${salt.hex()}${_derive(password, salt).hex()}"
    with engine.begin() as conn:
        user = get_or_create_user(conn, username, at)
        return put_credential(conn, user, encoded)


class Credentials:
    def __init__(self, secret: bytes, recipient: str = "agent"):
        if len(secret) < 32 or not recipient.strip():
            raise ValueError("Expected a private JWT key of at least 32 bytes and a recipient")
        self._secret = secret
        self.recipient = recipient

    @classmethod
    def from_env(cls, env):
        key = env.get("SEARCH_JWT_SECRET", "")
        if not key.strip() or key == env.get("SEARCH_CURSOR_SECRET"):
            raise ValueError("Configure a separate SEARCH_JWT_SECRET")
        return cls(key.encode(), env.get("SEARCH_RECIPIENT", "agent"))

    def login(self, engine: Engine, login: Login, clock) -> Token:
        if not _PASSWORD_SLOTS.acquire(blocking=False):
            raise Problem(429, "LOGIN_BUSY")
        try:
            with engine.connect() as conn:
                row = get_credential(conn, login.username)
            # Equal work for missing users and invalid passwords. No DB connection during scrypt.
            encoded = row[1] if row else ""
            match = re.fullmatch(r"scrypt-v1\$([0-9a-f]{32})\$([0-9a-f]{64})", encoded)
            salt, expected = (
                (bytes.fromhex(match[1]), bytes.fromhex(match[2]))
                if match
                else (bytes(16), bytes(32))
            )
            actual = _derive(login.password.get_secret_value(), salt)
            if not compare_digest(actual, expected) or not row or not match:
                raise Problem(401, "UNAUTHORIZED")
            return self.issue(row[0], clock())
        finally:
            _PASSWORD_SLOTS.release()

    def issue(self, account: Account, at: datetime) -> Token:
        issued = int(at.timestamp())
        payload = {
            "sub": str(account.user_id),
            "ver": str(account.version),
            "iss": ISSUER,
            "aud": AUDIENCE,
            "iat": issued,
            "exp": issued + LIFETIME,
        }
        return Token(
            access_token=jwt.encode(payload, self._secret, algorithm="HS256"), expires_in=LIFETIME
        )

    def verify(self, engine: Engine, authorization: str, at: datetime) -> Account | None:
        scheme, _, value = authorization.partition(" ")
        if (
            scheme.lower() != "bearer"
            or len(value) > 4096
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}", value)
        ):
            return None
        try:
            decoded = jwt.decode_complete(
                value,
                self._secret,
                algorithms=["HS256"],
                audience=AUDIENCE,
                issuer=ISSUER,
                options={
                    "require": ["sub", "ver", "iat", "exp", "iss", "aud"],
                    "strict_aud": True,
                    # Use the same injected clock for issuance and both validity bounds.
                    "verify_exp": False,
                    "verify_iat": False,
                },
            )
            # Reject alternate Base64 spellings of the same signature.
            signature = urlsafe_b64encode(decoded["signature"]).rstrip(b"=").decode("ascii")
            if value.rsplit(".", 1)[1] != signature:
                return None
            claims = decoded["payload"]
            issued, expires = claims["iat"], claims["exp"]
            if (
                type(issued) is not int
                or type(expires) is not int
                or expires - issued != LIFETIME
                or not issued <= at.timestamp() < expires
            ):
                return None
            user_id = UUID(claims["sub"])
        except (jwt.InvalidTokenError, ValueError, TypeError, RecursionError, OverflowError):
            return None
        with engine.connect() as conn:
            account = get_account(conn, user_id)
        if account and claims["ver"] == str(account.version):
            return account
        return None
