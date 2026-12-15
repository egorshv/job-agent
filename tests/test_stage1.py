import hashlib
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import HEADERS
from fastapi.testclient import TestClient
from lab import JOBS, serve_lab


def wait_for_run(client, response):
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    for _ in range(200):
        info = client.get(f"/api/monitor/run/{run_id}").raise_for_status().json()
        if info["status"] != "running":
            assert info["status"] == "completed", info
            return
        time.sleep(0.05)
    pytest.fail("JobNavigator did not finish the local run")


def test_t02_upstream_two_by_two(database, pdfs, monkeypatch):
    """Exercise unmodified JobNavigator endpoints and background workers."""
    from backend.accounts.context import use_account
    from backend.accounts.settings import put_setting
    from backend.main import app
    from backend.models.db import Account, CoverLetter, Job, Resume, SessionLocal
    from backend.seed import is_sample_resume

    monkeypatch.setattr("backend.analyzer.llm_cost.refresh_openrouter_prices", AsyncMock())
    with serve_lab() as (lab, base), TestClient(app, headers=HEADERS) as api:
        assert api.get("/health").json()["status"] == "ok"
        with SessionLocal() as db:
            owner = db.query(Account).filter_by(role="owner").one().id
            put_setting(db, "llm_provider", "ollama")
            put_setting(db, "llm_model", "synthetic")
            put_setting(db, "ollama_base_url", base)
            db.commit()
        ids = {}
        for label, pdf in pdfs.items():
            result = api.post("/api/resumes/import-pdf", files={"file": (f"{label}.pdf", pdf)})
            assert result.status_code == 201, result.text
            ids[label] = result.json()["id"]

        with use_account(owner), SessionLocal() as db:
            sample = next(r for r in db.query(Resume) if is_sample_resume(r))
            jobs = [
                Job(**item, source="fixture", external_id=f"test-{i}")
                for i, item in enumerate(httpx.get(base + "/jobs").json())
            ]
            db.add_all(jobs)
            db.commit()
            for item, row, expected in zip(JOBS, jobs, ["Backend", "Applied AI"], strict=True):
                job_id = str(row.id)
                wait_for_run(
                    api,
                    api.post(
                        f"/api/analyze/{job_id}?depth=light", json={"cv_ids": list(ids.values())}
                    ),
                )
                db.refresh(row)
                expected_scores = (96, 32) if expected == "Backend" else (43, 94)
                assert row.cv_scores == dict(zip(ids.values(), expected_scores, strict=True))
                assert row.best_cv == ids[expected]
                wait_for_run(
                    api,
                    api.post(
                        "/api/cover-letters/generate",
                        json={"job_id": job_id, "resume_id": row.best_cv},
                    ),
                )
                letter = db.query(CoverLetter).filter_by(job_id=row.id).one()
                assert str(letter.resume_id) == ids[expected]
                assert letter.json_data["recipient"]["company"] == item["company"]
                skill = "FastAPI" if expected == "Backend" else "LLM tools"
                assert skill in letter.json_data["body_paragraphs"][0]
            assert len(lab.prompts) == 6
            sample_markers = [
                sample.name,
                sample.json_data["header"]["name"],
                sample.json_data["summary"],
            ]
            assert all(marker not in p for p in lab.prompts for marker in sample_markers)
            assert all("FastAPI" in p and "LLM tools" in p for p in lab.prompts[2::2])
            assert "LLM tools" not in lab.prompts[3] and "FastAPI" not in lab.prompts[5]
            assert not lab.forms and not lab.mail

    # Boot the restricted entry point against the same initialized upstream database.
    from job_agent.main import app as agent_app

    with TestClient(agent_app, headers=HEADERS) as api:
        assert api.get("/api/agent/resumes").json() == []  # no original bytes on legacy rows
        with use_account(owner), SessionLocal() as db:
            assert db.query(CoverLetter).count() == 2
            assert db.query(Job).filter(Job.best_cv.in_(list(ids.values()))).count() == 2


def upload(client, pdf, role="backend"):
    return client.post(
        "/api/agent/resumes",
        data={"language": "en", "role": role},
        files={"file": ("same.pdf", pdf, "application/pdf")},
    )


def test_originals_and_revocation(client, pdfs):
    for role, content in pdfs.items():
        result = upload(client, content, role)
        assert result.status_code == 201, result.text
        row = result.json()
        assert row["sha256"] == hashlib.sha256(content).hexdigest()
        assert row["status"] == "pending"
        path = "/api/agent/resumes/" + row["id"]
        assert client.get(path + "/original").content == content
        assert client.post(path + "/approve").json()["status"] == "approved"
        assert client.post(path + "/revoke").json()["status"] == "revoked"
        assert client.post(path + "/approve").status_code == 409
    assert len(client.get("/api/agent/resumes").json()) == 2


def test_t01_restore_and_restart(database, postgres, pdfs, tmp_path):
    from job_agent.main import app

    pg, _ = postgres
    with TestClient(app, headers=HEADERS) as api:
        row = upload(api, pdfs["Backend"]).raise_for_status().json()
        version = api.put("/api/agent/profile", json={"roles": ["backend"]}).json()["version"]
        initial_settings = pg("psql", "-At", "-d", database, "-c", "SELECT count(*) FROM settings")
    with TestClient(app, headers=HEADERS) as api:
        assert api.get("/api/agent/profile").json()["version"] == version
        assert len(api.get("/api/agent/resumes").json()) == 1
        assert (
            pg("psql", "-At", "-d", database, "-c", "SELECT count(*) FROM settings")
            == initial_settings
        )
        assert (
            pg(
                "psql",
                "-At",
                "-d",
                database,
                "-c",
                "SELECT value FROM app_meta WHERE key='job_agent_schema'",
            )
            == "002"
        )
    backup = str(tmp_path / "agent.dump")
    pg("pg_dump", "-Fc", "-f", backup, database)
    restored = database + "_restored"
    pg("createdb", restored)
    pg("pg_restore", "--exit-on-error", "-d", restored, backup)
    for query in [
        "SELECT key, value FROM app_meta ORDER BY key",
        "SELECT count(*) FROM settings",
        "SELECT count(*) FROM accounts",
        "SELECT version, criteria FROM agent_profiles ORDER BY version",
        "SELECT id, sha256, encode(original, 'hex') FROM agent_resume_versions",
    ]:
        assert pg("psql", "-At", "-d", database, "-c", query) == pg(
            "psql", "-At", "-d", restored, "-c", query
        )
    assert (
        pg("psql", "-At", "-d", restored, "-c", "SELECT sha256 FROM agent_resume_versions")
        == row["sha256"]
    )


def test_t04_another_account(client, pdfs):
    from backend.accounts import auth
    from backend.models.db import Account, SessionLocal

    path = "/api/agent/resumes/" + upload(client, pdfs["Backend"]).json()["id"]
    with SessionLocal() as db:
        db.add(Account(name="second", role="member"))
        db.commit()
        auth.invalidate_accounts_cache()
        tokens = {
            a["role"]: {"X-Account-Token": auth.make_api_token(db, a)}
            for a in auth.load_accounts(db)
        }
    for suffix in ("", "/original"):
        assert client.get(path + suffix, headers=tokens["member"]).status_code == 404
    assert client.post(path + "/approve", headers=tokens["member"]).status_code == 403
    assert client.get(path, headers=tokens["owner"]).json()["status"] == "pending"


def test_reject_unreadable_and_unauthorized(client, pdfs):
    assert client.get("/api/agent/profile", headers={"X-API-Key": ""}).status_code == 401
    assert upload(client, b"garbage").status_code == 422
    assert upload(client, b"%PDF-1.0 unreadable").status_code == 422
    assert upload(client, b"x" * (10 * 1024 * 1024 + 1)).status_code == 413
    assert client.get("/api/agent/resumes").json() == []


def test_profile_policy_and_version(client):
    path = "/api/agent/profile"
    row = client.get(path).json()
    assert row["submission"]["enabled"] is False
    for key in ("enabled", "allow_email_apply", "allow_aggregator_submit"):
        assert client.put(path, json={"submission": {key: True}}).status_code == 422
    assert client.put(path, json={"mode": "live"}).status_code == 422
    assert client.put(path, json={"report": {"delivery_enabled": True}}).status_code == 422
    row["roles"] = ["new_role"]
    new = client.put(path, json=row).raise_for_status().json()
    assert new["version"] == row["version"] + 1
    assert client.put(path, json=row).status_code == 409
    assert client.get(path).json() == new


def test_t03_demo_network(database, browser, monkeypatch):
    from datetime import timedelta

    from playwright.sync_api import Error

    from job_agent.demo import DemoTransport
    from job_agent.main import app

    monkeypatch.setenv("JOB_AGENT_MODE", "demo")
    with serve_lab() as (lab, base), TestClient(app, headers=HEADERS) as api:
        assert api.get("/health").json()["mode"] == "demo"
        transport = DemoTransport(base)
        with httpx.Client(transport=transport, trust_env=False) as local:
            with pytest.raises(PermissionError):
                local.get("https://example.invalid/jobs")
            with pytest.raises(PermissionError):
                local.get("http://127.0.0.1:1/jobs")
            assert local.get(base + "/jobs").json() == JOBS
            assert local.post(base + "/mail", json={"subject": "demo"}).json() == {"message_id": 1}
            lab.now += timedelta(minutes=5)
            with pytest.raises(httpx.RemoteProtocolError):
                local.post(base + "/apply/drop", json={"job_id": "demo"})
            assert lab.forms == [{"received": lab.now, "job_id": "demo"}]
            assert len(lab.mail) == 1

        context = browser.new_context(service_workers="block")
        context.route("**/*", transport.guard_route)
        page = context.new_page()
        assert page.goto(base + "/jobs").json() == JOBS
        with pytest.raises(Error, match="BLOCKED_BY_CLIENT"):
            page.goto("https://example.invalid/jobs", timeout=5000)
        context.close()


def test_tamper_blocks_approval(client, pdfs, database, postgres):
    pg, _ = postgres
    row = upload(client, pdfs["Backend"]).json()
    pg("psql", "-d", database, "-c", "UPDATE agent_resume_versions SET original = 'changed'")
    path = "/api/agent/resumes/" + row["id"]
    assert client.post(path + "/approve").status_code == 409
    assert client.get(path + "/original").status_code == 409
    assert client.get(path).json()["status"] == "pending"


def test_modes_are_fail_closed(monkeypatch):
    from pydantic import ValidationError

    from job_agent.config import Runtime

    monkeypatch.delenv("JOB_AGENT_MODE", raising=False)
    assert Runtime.load().mode == "dry_run"
    monkeypatch.setenv("JOB_AGENT_MODE", "live")
    with pytest.raises(ValidationError):
        Runtime.load()
