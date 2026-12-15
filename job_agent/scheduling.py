"""Register only Job Agent jobs on the shared JobNavigator scheduler."""

import asyncio
import logging

from backend.accounts.context import as_owner, run_in_clean_context, scheduled_job
from backend.models.db import utcnow
from backend.scheduler import scheduler

from .collection import scheduled_collection
from .digest import dispatch

logger = logging.getLogger(__name__)


@scheduled_job
@as_owner
async def collect_tick(settings):
    await asyncio.to_thread(scheduled_collection, settings)


@scheduled_job
@as_owner
async def digest_tick(settings):
    await asyncio.to_thread(dispatch, settings, utcnow())


def start(settings):
    def register():
        # Poll the durable schedule every minute, including after a restart.
        for job, identifier in [(collect_tick, "agent_collect"), (digest_tick, "agent_digest")]:
            scheduler.add_job(
                job,
                "cron",
                minute="*",
                second=0,
                id=identifier,
                args=[settings],
                next_run_time=utcnow(),
                replace_existing=True,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=60,
            )
        scheduler.start()

    run_in_clean_context(register)
