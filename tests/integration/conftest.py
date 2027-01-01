"""Reusable black-box search fixture for G3/G4. No provider or external account."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_bytes, token_urlsafe
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi.testclient import TestClient

from search_engine.api import create_app
from search_engine.bootstrap import Service
from search_engine.bootstrap.access import Credentials, set_password
from search_engine.policy import Policy
from search_engine.ports import Observation, Route
from search_engine.providers import Registry
from search_engine.providers.synthetic import SyntheticIngestion
from search_engine.storage.ingest import seed

CASES = Path(__file__).resolve().parents[2] / "docs/job-search-engine/contracts/cases.json"


class ControlDay:
    owner = "synthetic-operator"
    now = datetime(2026, 12, 26, 8, tzinfo=UTC)
    path = "/v1/search-runs"

    def __init__(self, engine):
        self.cases = json.loads(CASES.read_text(encoding="utf-8"))
        self.runs = {case["id"]: case for case in self.cases["runs"]}
        self.routes = {
            p: Route(provider_id=p, channel=c, policy_revision="synthetic-v1")
            for p, c in [("P02", "REST"), ("P03", "EMAIL"), ("P12", "REST"), ("P14", "XML")]
        }
        channels = tuple(self.routes.values())
        self.engine = engine
        self.policy = Policy.synthetic(self.owner, channels, self.now)
        self.rows = {
            key: self.observation(key, job, p, markets, title, freshness)
            for key, job, p, markets, title, freshness in self.cases["corpus"]
        }
        self.password = token_urlsafe()
        self.account = set_password(engine, self.owner, self.password, self.now)
        self.service = Service(
            engine,
            registry=Registry.synthetic(channels),
            policy=self.policy,
            ingestion=SyntheticIngestion(),
            credentials=Credentials(token_bytes(32)),
            clock=lambda: self.now,
            page_size=2,
            cursor_secret=token_bytes(32),
        )

    def renew_token(self):
        """Get a fresh JWT after jumping across an access token lifetime."""
        token = self.service.credentials.issue(self.account, self.now)
        self.client.headers["Authorization"] = "Bearer " + token.access_token

    @staticmethod
    def job_id(label):
        return uuid5(NAMESPACE_URL, "https://example.org/jobs/" + label)

    def observation(self, key, job, provider, markets, title, freshness="FRESH"):
        link = f"https://example.org/{provider}/{key}"
        return Observation(
            route=self.routes[provider],
            source_key=key,
            job_id=self.job_id(job),
            identity_keys=(("ats:synthetic", job),),
            job_title=title,
            job_market=tuple(markets),
            market_reason="EXPLICIT_HIRING_COUNTRY" if markets else "NO_EVIDENCE",
            collected_at=self.now - timedelta(minutes=1),
            valid_until=self.now + timedelta(hours=4 if freshness == "FRESH" else 0),
            retain_until=self.now + timedelta(days=10),
            source_url=link,
            attribution_url=link if provider == "P12" else None,
            application_url=link if provider == "P12" else None,
        )

    def load(self, rows):
        return seed(self.engine, self.owner, rows, self.now, self.policy)

    def capture(self):
        snap = self.service.store.capture(
            self.owner, tuple(self.routes.values()), self.now, self.policy
        )
        return str(snap.snapshot_id)

    def submit(self, payload, **headers):
        response = self.client.post(self.path, json=payload, headers=headers)
        assert response.status_code == 202, response.text
        location = response.headers["location"]
        assert location == self.path + "/" + response.json()["search_run_id"]
        return location

    def status(self, location):
        response = self.client.get(location)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
def day(engine):
    fixture = ControlDay(engine)
    with TestClient(create_app(fixture.service)) as client:
        fixture.client = client
        fixture.renew_token()
        yield fixture


@pytest.fixture
def corpus(day):
    counts = day.load(day.rows.values())
    assert sum(f.new for f in counts) == 17
    day.snapshot = day.capture()
    return day
