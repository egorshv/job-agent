"""Private service principals. Operator and downstream roles never share tokens."""

from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from typing import Literal


@dataclass(frozen=True)
class Principal:
    owner: str
    role: Literal["operator", "downstream"]
    recipient: str | None = None

    def __post_init__(self):
        if not self.owner.strip() or self.role not in ("operator", "downstream"):
            raise ValueError("Invalid service principal")
        if (self.role == "downstream") != bool(self.recipient and self.recipient.strip()):
            raise ValueError("Invalid recipient scope")


class Credentials:
    def __init__(self, tokens: dict[str, Principal]):
        if any(
            len(value) < 32 or not value.isascii() or not value.isprintable() or " " in value
            for value in tokens
        ):
            raise ValueError("Use distinct, random high-entropy service credentials")
        self._tokens = [(sha256(k.encode()).digest(), v) for k, v in tokens.items()]

    @classmethod
    def from_env(cls, env):
        owner = env.get("SEARCH_OWNER", "local")
        op = env.get("SEARCH_OPERATOR_TOKEN")
        agent = env.get("SEARCH_RECIPIENT_TOKEN")
        if op and op == agent:
            raise ValueError("Two service roles require distinct credentials")
        tokens = {}
        if op:
            tokens[op] = Principal(owner, "operator")
        if agent:
            tokens[agent] = Principal(owner, "downstream", env.get("SEARCH_RECIPIENT", "agent"))
        return cls(tokens)

    def verify(self, authorization: str) -> Principal | None:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() != "bearer" or not value:
            return None
        digest = sha256(value.encode()).digest()
        match = None
        for expected, principal in self._tokens:
            if compare_digest(digest, expected):
                match = principal
        return match
