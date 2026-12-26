from secrets import token_urlsafe

import pytest

from search_engine.bootstrap.access import Credentials


def test_closed_without_secrets_and_separate_purposes():
    op, downstream = token_urlsafe(), token_urlsafe()
    assert Credentials.from_env({}).verify(f"Bearer {op}") is None
    with pytest.raises(ValueError):
        Credentials.from_env({"SEARCH_OPERATOR_TOKEN": op, "SEARCH_RECIPIENT_TOKEN": op})
    with pytest.raises(ValueError):
        Credentials.from_env({"SEARCH_OPERATOR_TOKEN": "weak"})
    auth = Credentials.from_env({"SEARCH_OPERATOR_TOKEN": op, "SEARCH_RECIPIENT_TOKEN": downstream})
    assert auth.verify(f"Bearer {op}").role == "operator"
    assert auth.verify(f"bearer {downstream}").recipient == "agent"
    assert auth.verify(f"Basic {op}") is None
    assert auth.verify(f"Bearer {op} ") is None
    assert op not in repr(auth)
