from datetime import UTC, datetime, timedelta
from secrets import token_bytes, token_urlsafe
from uuid import uuid4

import jwt
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from search_engine.api import create_app
from search_engine.bootstrap import Service
from search_engine.bootstrap.access import Credentials, set_password
from search_engine.storage import tables as t
from search_engine.storage.users import get_or_create_user

AT = datetime(2026, 12, 26, tzinfo=UTC)


def test_closed_without_secret_or_with_shared_keys():
    secret = token_urlsafe()
    for config in (
        {},
        {"SEARCH_OPERATOR_TOKEN": secret, "SEARCH_RECIPIENT_TOKEN": token_urlsafe()},
        {"SEARCH_JWT_SECRET": "weak"},
        {"SEARCH_JWT_SECRET": secret, "SEARCH_CURSOR_SECRET": secret},
    ):
        with pytest.raises(ValueError):
            Credentials.from_env(config)
    assert secret not in repr(Credentials.from_env({"SEARCH_JWT_SECRET": secret}))


def test_mounted_secret(tmp_path):
    from search_engine.bootstrap.environment import settings

    path = tmp_path / "secret"
    token = token_urlsafe()
    path.write_text(token + "\n")
    config = {"SEARCH_JWT_SECRET_FILE": str(path)}
    assert settings(config)["SEARCH_JWT_SECRET"] == token
    with pytest.raises(ValueError):
        settings(config | {"SEARCH_JWT_SECRET": token})


@pytest.mark.postgres
def test_verified_claims_and_token_format(engine):
    key = token_bytes(32)
    auth = Credentials(key)
    user = set_password(engine, "example", token_urlsafe(), AT)
    token = auth.issue(user, AT)
    assert token.access_token not in repr(token)
    bearer = "bearer " + token.access_token
    assert auth.verify(engine, bearer, AT) == user
    assert auth.verify(engine, bearer, AT - timedelta(seconds=1)) is None
    assert auth.verify(engine, bearer, AT + timedelta(minutes=30)) is None
    assert Credentials(token_bytes(32)).verify(engine, bearer, AT) is None
    for invalid in (bearer + " ", "Basic " + token.access_token, "Bearer " + token_urlsafe()):
        assert auth.verify(engine, invalid, AT) is None
    claims = jwt.decode(
        token.access_token,
        key,
        algorithms=["HS256"],
        audience="job-search-engine",
        options={"verify_iat": False, "verify_exp": False},
    )
    assert set(claims) == {"sub", "ver", "iss", "aud", "iat", "exp"}
    assert claims["sub"] == str(user.user_id)
    for changes in (
        {"sub": str(uuid4())},
        {"sub": "bad"},
        {"aud": "other"},
        {"iss": "other"},
        {"exp": None},
        {"exp": claims["exp"] + 1},
        {"iat": "0"},
        {"ver": str(uuid4())},
    ):
        other = jwt.encode(claims | changes, key, algorithm="HS256")
        assert auth.verify(engine, "Bearer " + other, AT) is None
    service = Service(engine, credentials=auth, clock=lambda: AT)
    with TestClient(create_app(service)) as client:
        duplicate = [("Authorization", bearer)] * 2
        assert client.get("/v1/me", headers=duplicate).status_code == 401
        assert client.post("/mcp", headers=duplicate, json={}).status_code == 401


@pytest.mark.postgres
def test_existing_users_need_activation_and_password_is_private(engine):
    password = token_urlsafe()
    with engine.begin() as conn:
        previous = get_or_create_user(conn, "existing", AT)
    service = Service(engine, credentials=Credentials(token_bytes(32)), clock=lambda: AT)
    with TestClient(create_app(service)) as client:
        data = {"username": "existing", "password": password}
        path = "/v1/auth/login"
        assert client.post(path, json=data).status_code == 401
        assert client.post(path, json=data | {"username": "new"}).status_code == 401
        malformed = client.post(path, json=data | {"role": "operator"})
        assert malformed.status_code == 422 and password not in malformed.text
        with pytest.raises(ValueError):
            set_password(engine, "existing", "short", AT)
        account = set_password(engine, "existing", password, AT)
        assert previous.user_id == account.user_id
        with engine.connect() as conn:
            assert list(conn.scalars(sa.select(t.app_user.c.owner))) == ["existing"]
            assert password not in conn.scalar(sa.select(t.user_credential.c.password_hash))
        token = client.post(path, json=data).json()["access_token"]
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/v1/me", headers=headers).json()["user_id"] == str(previous.user_id)
