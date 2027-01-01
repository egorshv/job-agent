"""QA-03. Exercise the real HTTP, queue, worker, registry, domain and PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.providers import Registry
from search_engine.storage import tables as t
from search_engine.storage.ingest import route_id

pytestmark = pytest.mark.postgres


def parallel(func, pair):
    start = Barrier(2, timeout=10)

    def call(key):
        start.wait()
        return func(key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(call, pair))


def verify(day, name, location):
    expected = day.runs[name]
    run = day.status(location)
    assert run["status"] == "COMPLETED"
    assert run["request"] == expected["request"]
    assert run["mode"] == "local"
    assert run["snapshot_id"] == day.snapshot
    report = run["report"]
    assert report["snapshot"] == sum(report["reasons"].values()) == 17
    assert report["unique"] == len(expected["jobs"])
    assert report["MATCH"] == len(expected["match"])
    assert report["STALE"] == report["MARKET_UNKNOWN"] == 1
    assert report["ingests"] == [] and report["attempts"] == report["received"] == 0
    key = {"owner": day.owner, "search_run_id": UUID(run["search_run_id"])}
    with day.engine.connect() as conn:
        evidence = conn.execute(sa.select(t.match_evidence).filter_by(**key)).all()
        jobs = conn.execute(sa.select(t.search_result).filter_by(**key)).all()
    assert {e.observation_id for e in evidence} == {o.observation_id for o in day.rows.values()}
    observed = {e.observation_id for e in evidence if e.reason == "MATCH"}
    assert observed == {day.rows[k].observation_id for k in expected["match"]}
    assert {j.job_id for j in jobs} == {day.job_id(k) for k in expected["jobs"]}
    assert {UUID(ref) for job in jobs for ref in job.references} == observed
    assert all(str(job.representative) in job.references for job in jobs)
    if name == "A":
        assert len(jobs) == 1 and len(jobs[0].references) == 2 and jobs[0].title_conflict
    return {j.job_id for j in jobs}


def test_orders_and_concurrent_runs(corpus):
    day = corpus

    def submit(key):
        return day.submit(day.runs[key]["request"], **{"X-Corpus-Snapshot": day.snapshot})

    paths = parallel(submit, "AB")
    assert len(set(paths)) == 2
    assert parallel(lambda _: day.service.work_once(), "AB") == [True, True]
    outcomes = {name: verify(day, name, path) for name, path in zip("AB", paths, strict=True)}
    for name in "FEDC" + "CDEFBA":
        path = submit(name)
        assert path not in paths
        paths.append(path)
        assert day.service.work_once()
        result = verify(day, name, path)
        assert outcomes.setdefault(name, result) == result
    assert outcomes["B"] & outcomes["C"] == {day.job_id("J6")}
    assert outcomes["B"] & outcomes["D"] == {day.job_id("J9")}
    assert not day.service.work_once()
    assert not day.service.ingestion.calls


def test_descriptions_and_changed_corpus(corpus):
    day = corpus
    original = day.snapshot
    day.now += timedelta(minutes=2)
    updated = {}
    for key, row in day.rows.items():
        updated[key] = row.model_copy(
            update={
                "observation_id": uuid4(),
                "job_description": "QA Intern Junior Python Developer. Зарплата от 100000 до 200000.",
                "collected_at": day.now,
            }
        )
    assert sum(f.updated for f in day.load(updated.values())) == 17
    changed = day.capture()
    assert original != changed
    payload = day.runs["A"]["request"]
    for snapshot, rows in [(original, day.rows), (changed, updated)]:
        day.rows, day.snapshot = rows, snapshot
        path = day.submit(payload, **{"X-Corpus-Snapshot": snapshot})
        assert day.service.work_once()
        verify(day, "A", path)
    # Change the title of only one of two witnesses. The other witness still matches.
    day.now += timedelta(minutes=1)
    title_change = day.rows["02"].model_copy(
        update={
            "observation_id": uuid4(),
            "job_title": "QA Python Developer",
            "collected_at": day.now,
        }
    )
    assert day.load([title_change])[0].updated == 1
    current = day.submit(payload, **{"X-Refresh-Mode": "local"})
    assert day.service.work_once()
    report = day.status(current)["report"]
    assert report["MATCH"] == report["unique"] == 1
    assert report["snapshot_id"] not in {original, changed}
    pinned = day.submit(payload, **{"X-Corpus-Snapshot": changed})
    assert day.service.work_once()
    verify(day, "A", pinned)
    assert not day.service.ingestion.calls


def test_errors_before_side_effects_and_concurrent_replay(corpus):
    day = corpus
    for invalid in day.cases["invalid_structure"]:
        assert day.client.post(day.path, json=invalid).status_code == 422
    for payload, _, reason in day.cases["title_cases"]:
        if reason in {"INVALID_TERM", "UNSATISFIABLE"}:
            response = day.client.post(day.path, json=payload)
            assert response.status_code == 422
            assert response.json()["code"] == reason
            assert response.json()["path"]
    query = day.runs["A"]["request"]
    assert day.client.post(day.path, json=query | {"salary_min": 100000}).status_code == 422
    with day.engine.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.task)) == 0
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.search_run)) == 0
    headers = {"Idempotency-Key": "concurrent", "X-Corpus-Snapshot": day.snapshot}
    paths = parallel(lambda _: day.submit(query, **headers), (0, 1))
    assert paths[0] == paths[1]
    assert day.service.work_once() and not day.service.work_once()
    assert day.submit(query, **headers) == paths[0]
    assert (
        day.client.post(day.path, json=day.runs["B"]["request"], headers=headers).status_code == 409
    )
    assert not day.service.work_once()
    verify(day, "A", paths[0])
    day.now += timedelta(days=7)
    day.renew_token()
    assert day.client.get(paths[0]).status_code == 410
    assert (
        day.client.post(
            day.path, json=query, headers={"X-Corpus-Snapshot": day.snapshot}
        ).status_code
        == 410
    )
    assert not day.service.work_once() and not day.service.ingestion.calls


def test_two_channels_of_one_provider_have_independent_facts(day):
    pair = (
        day.routes["P12"],
        Route(provider_id="P12", channel="RSS", policy_revision="synthetic-v1"),
    )
    day.service.registry = Registry.synthetic(pair)
    day.service.policy = Policy.synthetic(day.owner, pair, day.now)
    url = day.submit(day.runs["B"]["request"], **{"X-Refresh-Mode": "fresh"})
    assert day.service.work_once()
    run = day.status(url)
    assert run["status"] == "COMPLETED"
    assert run["report"]["providers"]["success"] == 1
    assert len(run["report"]["ingests"]) == 2
    with day.engine.connect() as conn:
        routes = conn.scalars(sa.select(t.ingest_run.c.route_id)).all()
    assert sorted(routes) == sorted(map(route_id, pair))
