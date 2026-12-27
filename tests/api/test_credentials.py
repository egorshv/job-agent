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


def test_mounted_secret(tmp_path):
    from search_engine.bootstrap.environment import settings

    path = tmp_path / "secret"
    token = token_urlsafe()
    path.write_text(token + "\n")
    config = {"SEARCH_OPERATOR_TOKEN_FILE": str(path)}
    assert settings(config)["SEARCH_OPERATOR_TOKEN"] == token
    with pytest.raises(ValueError):
        settings(config | {"SEARCH_OPERATOR_TOKEN": token})
