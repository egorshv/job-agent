"""User-scoped records shared by the account service and PostgreSQL."""

from uuid import UUID

from pydantic import AwareDatetime, Field, SecretStr

from search_engine.ports import Mode, Record


class Account(Record):
    owner: str
    user_id: UUID
    version: UUID


class Login(Record):
    username: str = Field(min_length=1, max_length=256, pattern=r"\S")
    password: SecretStr = Field(min_length=1, max_length=1024)


class Token(Record):
    access_token: str = Field(repr=False)
    token_type: str = "Bearer"
    expires_in: int = 1800


class Profile(Record):
    user_id: UUID
    username: str


class Settings(Record):
    refresh_mode: Mode = "auto"
    page_size: int = Field(default=20, strict=True, ge=1, le=100)


class SearchInput(Record):
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    request: dict


class SavedSearch(SearchInput):
    saved_search_id: UUID
    created_at: AwareDatetime
