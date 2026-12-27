"""P12 search subscription, gated by the PostgreSQL scheduler."""

from datetime import timedelta

from search_engine.bootstrap.scheduled import ScheduledRead
from search_engine.providers.himalayas import Himalayas


class LiveSearch(ScheduledRead):
    def __init__(self, db, permits, clock, token=None, *, transport=None, interactive=False):
        def read(http, phrases, fetch_scope):
            return Himalayas(
                http,
                token=token,
                max_pages=permits.pages,
                verify_status=True,
                worldwide=interactive and fetch_scope != "all_markets",
                max_checks=12 if interactive else None,
                include_locations=all("location_requirements" in g.fields for g in permits.grants),
            ).search(phrases)

        # Interactive status checks expire before the provider's four-hour search cache.
        super().__init__(
            db,
            permits,
            clock,
            read=read,
            transport=transport,
            interactive=interactive,
            interval=timedelta(minutes=14) if interactive else timedelta(hours=4),
        )
