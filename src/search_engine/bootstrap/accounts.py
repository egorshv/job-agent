"""Operations available to one authenticated account, shared by HTTP and MCP."""

from functools import cached_property
from uuid import UUID

from search_engine.bootstrap import Problem, Service
from search_engine.ports.accounts import Account, Profile, SearchInput, Settings
from search_engine.storage import accounts


def _found(value):
    if value is None:
        raise Problem(404, "NOT_FOUND")
    return value


class AccountService:
    """A request-local view. Never put account preferences on the shared Service."""

    def __init__(self, service: Service, account: Account):
        self.service = service
        self.account = account
        self.owner = account.owner
        self.recipient = service.credentials.recipient

    def profile(self):
        return Profile(user_id=self.account.user_id, username=self.owner)

    @cached_property
    def settings(self):
        with self.service.db.connect() as conn:
            return accounts.get_settings(conn, self.account) or Settings(
                page_size=self.service.page_size
            )

    def update_settings(self, data: Settings):
        with self.service.db.begin() as conn:
            accounts.put_settings(conn, self.account, data)
        self.settings = data
        return data

    def list_searches(self, limit: int, offset: int):
        with self.service.db.connect() as conn:
            return accounts.list_searches(conn, self.account, limit, offset)

    def get_search(self, saved_search_id: UUID):
        with self.service.db.connect() as conn:
            return _found(accounts.get_search(conn, self.account, saved_search_id))

    def save_search(self, data: SearchInput, saved_search_id: UUID | None = None):
        if "\x00" in data.name:
            raise Problem(422, "INVALID_INPUT", "name")
        self.service.search.normalize(data.request)
        with self.service.db.begin() as conn:
            if saved_search_id is None:
                return accounts.create_search(conn, self.account, data, self.service.clock())
            return _found(accounts.update_search(conn, self.account, saved_search_id, data))

    def delete_search(self, saved_search_id: UUID):
        with self.service.db.begin() as conn:
            if not accounts.delete_search(conn, self.account, saved_search_id):
                raise Problem(404, "NOT_FOUND")

    def submit(self, payload, mode=None, snapshot_id=None, key=None):
        if mode is None:
            mode = "local" if snapshot_id else self.settings.refresh_mode
        return self.service.submit(self.owner, payload, mode, snapshot_id, key)

    def run_saved(self, saved_search_id, **options):
        return self.submit(self.get_search(saved_search_id).request, **options)

    def details(self, run_id):
        return self.service.get(self.owner, run_id)

    def results(self, run_id, cursor=None):
        return self.service.results(self, run_id, cursor)
