"""Shared synthetic corpus for the workstation and the standalone MCP server."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from search_engine.ports import Observation, Route

CASES = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/job-search-engine/contracts/cases.json").read_text(
        encoding="utf-8"
    )
)
SOURCES = {"P12": "Himalayas", "P02": "Hirify", "P03": "HeadHunter", "P14": "Remote-job.ru"}
DEMO_AGES_HOURS = (6, 30, 72, 144, 192)
ROUTES = {
    p: Route(provider_id=p, channel=c, policy_revision="synthetic-v1")
    for p, c in {"P12": "REST", "P02": "REST", "P03": "EMAIL", "P14": "XML"}.items()
}
COMPANIES = (
    "Каскад",
    "Север",
    "Northstar",
    "Orbit Labs",
    "Forma AI",
    "Lumen",
    "Aspect",
    "Маяк",
    "Forma",
    "Орион",
    "Спектр",
    "Tandem",
    "Точка",
    "Vertex",
    "Layers",
    "Контур",
)


def demo_observations(at: datetime) -> list[Observation]:
    if CASES["fixture"] != "synthetic-v1":
        raise ValueError("Expected the synthetic demo corpus")
    return [
        Observation(
            route=ROUTES[provider],
            source_key=key,
            job_id=uuid5(NAMESPACE_URL, "https://example.org/jobs/" + job),
            identity_keys=(("ats:synthetic", job),),
            job_title=title,
            company_name=COMPANIES[int(job[1:]) - 1],
            job_market=tuple(markets),
            market_reason="EXPLICIT_HIRING_COUNTRY" if markets else "NO_EVIDENCE",
            published_at=at - timedelta(hours=DEMO_AGES_HOURS[index % len(DEMO_AGES_HOURS)]),
            collected_at=at,
            valid_until=at + timedelta(days=365) if fresh == "FRESH" else at,
            retain_until=at + timedelta(days=365),
        )
        for index, (key, job, provider, markets, title, fresh) in enumerate(CASES["corpus"])
    ]
