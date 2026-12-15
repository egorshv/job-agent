"""Owner's first version. No real HTTP, IMAP or SMTP credentials."""

from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage

import pytest
from test_imports import send

DAY = date(2026, 12, 16)
CUTOFF = datetime(2026, 12, 16, 6, tzinfo=UTC)


def notice():
    msg = EmailMessage()
    msg["From"] = "noreply@hh.ru"
    msg["Subject"] = "Вакансии по подписке: Python"
    msg.set_content(
        """<table><tr><td><a href="https://hh.ru/vacancy/11?email_hash=secret">Python Developer</a></td></tr>
    <tr><td><p>от <span>70,000</span> ₽ per month</p></td></tr>
    <tr><td><p>Компания, Москва</p></td></tr>
    <tr><td><a href="https://hh.ru/vacancy/11">Посмотреть вакансию</a></td></tr></table>""",
        subtype="html",
    )
    return msg.as_bytes()


def test_live_notice_shape():
    from job_agent.sources import parse_page

    (item,) = parse_page("hh_notifications", notice())
    assert item.title == "Python Developer" and item.company == "Компания"
    assert "70,000" in item.attributes["salary"]
    assert "secret" not in repr(item)


@pytest.mark.parametrize(
    "title,description,attributes,expected",
    [
        ("Backend с FastAPI", "удалённо по всей России", {}, "MATCH"),
        ("Python", "Remote in a global team", {}, "REVIEW"),
        ("Разработчик Python", "Формат работы: гибрид", {}, "SKIP"),
        ("Python", "", {"remote": True, "countries": ["Anywhere in the World"]}, "MATCH"),
        ("Junior Python developer", "удалённо из России", {}, "MATCH"),
        ("Разработчик Django", "Можно работать удаленно из РФ", {}, "MATCH"),
        (
            "Senior Python engineer",
            "",
            {"remote": True, "countries": ["Worldwide"], "salary": "$800"},
            "MATCH",
        ),
        ("Python", "Hybrid only", {}, "SKIP"),
        ("Python", "Remote, US only", {}, "SKIP"),
        ("Python", "Remote worldwide except Russia", {}, "SKIP"),
        ("Python", "", {"remote": True, "countries": ["Germany", "Spain"]}, "SKIP"),
        ("Java engineer", "Some knowledge of Python useful", {"remote": True}, "SKIP"),
        ("Sales manager", "У нас работают Python разработчики", {}, "SKIP"),
        ("Python engineer", "Москва", {}, "REVIEW"),
        ("Software engineer", "Our stack includes Python. Remote.", {}, "REVIEW"),
    ],
)
def test_target(title, description, attributes, expected):
    from job_agent.config import Criteria
    from job_agent.filtering import evaluate

    decision, _ = evaluate(Criteria(), title, None, description, attributes)
    assert decision == expected


def test_times():
    from job_agent.digest import last_due, window

    assert window(DAY) == (CUTOFF - timedelta(days=1), CUTOFF)
    assert last_due(CUTOFF) == DAY
    assert last_due(CUTOFF - timedelta(seconds=1)) == DAY - timedelta(days=1)


def test_criteria_and_api(client):
    assert send(client, "hh_notifications", notice()).status_code == 201
    (row,) = client.get("/api/agent/jobs?decision=REVIEW").json()
    assert "REMOTE_UNCONFIRMED" in row["reasons"]
    profile = client.get("/api/agent/profile").json()
    assert profile["roles"] == ["python"] and profile["salary"]["minimum"] == 0
    assert profile["report"]["local_time"] == "09:00"
    profile["submission"]["blocked_employers"] = ["компания"]
    client.put("/api/agent/profile", json=profile).raise_for_status()
    assert client.get("/api/agent/jobs/" + row["id"]).json()["decision"] == "SKIP"
    assert client.get("/api/agent/jobs?decision=REVIEW").json() == []
    assert client.post("/api/agent/runs").status_code == 409


@pytest.fixture
def online(database, monkeypatch):
    from conftest import HEADERS
    from fastapi.testclient import TestClient

    from job_agent.main import app

    monkeypatch.setenv("JOB_AGENT_MODE", "dry_run")
    with TestClient(app, headers=HEADERS) as client:
        yield client


def test_run_and_retry(online, monkeypatch):
    import json

    from job_agent import providers

    calls = []

    def remote(url, *, params=None, headers=None):
        calls.append(url)
        if "himalayas" in url:
            raise providers.SourceError("RATE_LIMITED")
        if headers.get("If-None-Match") == "r1":
            return b"", {}
        return (
            b"""<rss><channel><item><title>Example: Junior Python</title>
        <link>https://weworkremotely.com/remote-jobs/example</link>
        <region>Worldwide</region></item></channel></rss>""",
            {"etag": "r1"},
        )

    monkeypatch.setattr(providers, "download", remote)
    header = {"Idempotency-Key": "unique-page"}
    run_id = online.post("/api/agent/runs", headers=header).raise_for_status().json()["id"]
    assert online.post("/api/agent/runs", headers=header).json()["id"] == run_id
    assert len(calls) == 2
    run = online.get("/api/agent/runs/" + run_id).raise_for_status().json()
    assert run["status"] == "partial"
    assert run["sources"]["rss:wwr"]["inserted"] == 1
    assert run["sources"]["himalayas"]["status"] == "RATE_LIMITED"
    assert run["sources"]["hh_notifications"]["status"] == "NOT_CONFIGURED"
    assert online.get("/api/agent/jobs?decision=MATCH").json()[0]["company"] == "Example"
    online.post("/api/agent/runs").raise_for_status()
    health = online.get("/api/agent/sources").json()
    assert health["rss:wwr"]["stats"]["items_seen"] == 0
    assert "cursor" not in json.dumps(health)


def test_himalayas_pages_and_restart(monkeypatch):
    import json

    from job_agent import providers

    calls = []

    def remote(url, params):
        calls.append(params["page"])
        return json.dumps(
            {
                "jobs": [
                    dict(
                        companyName="Jobs",
                        title="Python",
                        locationRestrictions=["Russia"],
                        applicationLink=f"https://himalayas.app/jobs/{params['page']}-{i}",
                    )
                    for i in range(20 if params["page"] == 1 else 1)
                ]
            }
        ).encode(), {}

    monkeypatch.setattr(providers, "download", remote)
    monkeypatch.setattr(providers.time, "sleep", lambda _: None)
    first = providers.himalayas({})
    assert len(first.items) == 21
    providers.himalayas(first.cursor)
    assert calls == [1, 2, 1]


def test_rollback_keeps_cursor(online, monkeypatch):
    from backend.accounts.context import owner_context
    from backend.models.db import SessionLocal

    from job_agent import collection, providers
    from job_agent.models import SourceState

    def read(source, *args):
        return providers.Page([], {"point": 11})

    monkeypatch.setattr(providers, "fetch", read)
    online.post("/api/agent/runs").raise_for_status()
    monkeypatch.setattr(providers, "fetch", lambda *args: providers.Page([], {"point": 12}))

    def crash(*args):
        raise RuntimeError("injected after download")

    monkeypatch.setattr(collection, "store_items", crash)
    online.post("/api/agent/runs").raise_for_status()
    with owner_context(), SessionLocal() as db:
        row = db.query(SourceState).filter_by(source="himalayas").one()
        assert row.cursor == {"point": 11}
        assert row.status == "IMPORT_ERROR"


def test_mail_read_and_daily_delivery(online, monkeypatch, tls):
    from concurrent.futures import ThreadPoolExecutor
    from email import policy
    from email.parser import BytesParser

    from backend.accounts.context import owner_context
    from backend.models.db import SessionLocal
    from mail_lab import IMAP, SMTP, server

    from job_agent import digest, providers
    from job_agent.config import Connections
    from job_agent.main import app
    from job_agent.models import Listing, SearchProfile

    def remote(url, **kwargs):
        if "himalayas" in url:
            return (
                b'{"jobs":[{"title":"Python <b>junior</b>","companyName":"Test","locationRestrictions":["Russia"],"applicationLink":"https://himalayas.app/jobs/12"}]}',
                {},
            )
        return (
            b"<rss><channel><item><title>Python</title><link>https://hh.ru/vacancy/11?utm_source=rss</link></item></channel></rss>",
            {},
        )

    monkeypatch.setattr(providers, "download", remote)
    owner = "owner@example.invalid"
    with (
        server(IMAP, tls, notice=notice(), searches=[], fetched=0) as imap,
        server(SMTP, tls, messages=[], recipients=[], drop=False) as smtp,
    ):
        settings = Connections(
            owner=owner,
            imap_host="127.0.0.1",
            imap_port=imap.port,
            imap_user=owner,
            imap_password="test",
            smtp_host="127.0.0.1",
            smtp_port=smtp.port,
            smtp_user=owner,
            smtp_password="test",
            feeds={"wwr": "https://feed.invalid/rss"},
        )
        from job_agent.activate import check_accounts

        check_accounts(settings)
        assert not smtp.messages and not imap.fetched
        monkeypatch.setattr(app.state, "connections", settings)
        profile = online.get("/api/agent/profile").json()
        profile["report"]["delivery_enabled"] = True
        online.put("/api/agent/profile", json=profile).raise_for_status()
        for _ in range(2):
            online.post("/api/agent/runs").raise_for_status()
        states = online.get("/api/agent/sources").json()
        assert all(s["status"] == "OK" for s in states.values()), states
        assert imap.fetched == 1
        assert any(b"UID 43:*" in search for search in imap.searches)
        with owner_context(), SessionLocal() as db:
            db.query(SearchProfile).one().created_at = CUTOFF - timedelta(hours=1)
            for listing in db.query(Listing):
                listing.first_seen = CUTOFF - timedelta(seconds=1)
            db.commit()
            assert digest.dispatch(settings, CUTOFF - timedelta(seconds=1)) is None

        def tick(_):
            with owner_context():
                return digest.dispatch(settings, CUTOFF)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(tick, [0, 1]))
        assert results.count("ACCEPTED") == 1
        assert len(smtp.messages) == 1 and len(smtp.recipients) == 1
        assert b"owner@example.invalid" in smtp.recipients[0]
        mail = BytesParser(policy=policy.default).parsebytes(smtp.messages[0])
        assert mail["To"] == owner and mail["Cc"] is None and not list(mail.iter_attachments())
        body = mail.get_body(("html",)).get_content()
        assert "&lt;b&gt;" in body and "<b>junior" not in body
        assert "email_hash" not in body
        report = online.get("/api/agent/reports/" + DAY.isoformat()).json()
        assert report["status"] == "ACCEPTED"
        assert report["duplicates"] == 1
        assert len(report["jobs"]) == 2
        smtp.drop = True
        with owner_context():
            later = CUTOFF + timedelta(days=1, hours=2)
            assert digest.dispatch(settings, later) == "UNKNOWN"
            assert digest.dispatch(settings, later) is None
        assert len(smtp.messages) == 2
        empty = BytesParser(policy=policy.default).parsebytes(smtp.messages[1])
        assert "Новых подходящих вакансий" in empty.get_body(("plain",)).get_content()
        assert online.get("/api/agent/reports/" + DAY.isoformat()).json() == report


def test_failed_smtp_has_bounded_retries(online, monkeypatch):
    from backend.accounts.context import owner_context
    from backend.models.db import SessionLocal

    from job_agent import digest
    from job_agent.config import Connections
    from job_agent.main import app
    from job_agent.models import SearchProfile

    settings = Connections(
        owner="user@example.invalid", smtp_user="user@example.invalid", smtp_password="test"
    )
    monkeypatch.setattr(app.state, "connections", settings)
    profile = online.get("/api/agent/profile").json()
    profile["report"]["delivery_enabled"] = True
    online.put("/api/agent/profile", json=profile).raise_for_status()
    sent = []

    def reject(settings, mail):
        sent.append(mail["Message-ID"])
        return "FAILED"

    monkeypatch.setattr(digest, "deliver", reject)
    with owner_context(), SessionLocal() as db:
        db.query(SearchProfile).one().created_at = CUTOFF - timedelta(minutes=5)
        db.commit()
        for minutes in (0, 1, 15, 29, 30, 50):
            digest.dispatch(settings, CUTOFF + timedelta(minutes=minutes))
    assert len(sent) == 3 and len(set(sent)) == 1
    report = online.get("/api/agent/reports/" + DAY.isoformat()).json()
    assert report["status"] == "FAILED" and report["attempts"] == 3


def test_server_scheduler_on_restart(database, monkeypatch):
    """On startup, the server alone recovers a missed digest and reads due sources."""
    import time

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from backend.accounts.context import owner_context
    from backend.models.db import SessionLocal, utcnow
    from conftest import HEADERS
    from fastapi.testclient import TestClient

    from job_agent import digest, main, providers, scheduling
    from job_agent.models import Listing, SearchProfile

    monkeypatch.setenv("JOB_AGENT_MODE", "dry_run")
    monkeypatch.setenv("JOB_AGENT_OWNER_EMAIL", "user@example.invalid")
    monkeypatch.setenv("JOB_AGENT_GMAIL_APP_PASSWORD", "test")
    now = utcnow()
    day = digest.last_due(now)
    _, end = digest.window(day)
    with TestClient(main.app, headers=HEADERS) as client:
        profile = client.get("/api/agent/profile").json()
        profile["report"]["delivery_enabled"] = True
        client.put("/api/agent/profile", json=profile).raise_for_status()
        send(client, "hh_notifications", notice()).raise_for_status()
        with owner_context(), SessionLocal() as db:
            db.query(SearchProfile).one().created_at = end - timedelta(hours=2)
            db.query(Listing).one().first_seen = end - timedelta(minutes=1)
            db.commit()
    outbox = []

    def accept(settings, mail):
        outbox.append(mail)
        return "ACCEPTED"

    monkeypatch.setattr(providers, "fetch", lambda *args: providers.Page([], {"ok": 1}))
    monkeypatch.setattr(digest, "deliver", accept)
    monkeypatch.setenv("JN_SCHEDULER_DISABLED", "0")
    for _ in range(2):
        scheduler = AsyncIOScheduler()
        monkeypatch.setattr(main, "scheduler", scheduler)
        monkeypatch.setattr(scheduling, "scheduler", scheduler)
        with TestClient(main.app, headers=HEADERS) as client:
            assert client.get("/health").json()["scheduler_running"]
            assert {j.id for j in scheduler.get_jobs()} == {"agent_collect", "agent_digest"}
            for _ in range(100):
                states = client.get("/api/agent/sources").raise_for_status().json()
                report = (
                    client.get("/api/agent/reports/" + day.isoformat()).raise_for_status().json()
                )
                if (
                    all(s["status"] == "OK" for s in states.values())
                    and report["status"] == "ACCEPTED"
                ):
                    break
                time.sleep(0.05)
            assert len(states) == 4 and all(s["status"] == "OK" for s in states.values())
            assert report["status"] == "ACCEPTED" and len(report["jobs"]) == 1
    assert len(outbox) == 1


def test_migrate_001_keeps_previous_versions(online):
    from backend.accounts.context import owner_context
    from backend.models.db import SessionLocal
    from sqlalchemy import text

    from job_agent.migrations import migrate
    from job_agent.models import SearchProfile

    profile = online.get("/api/agent/profile").json()
    profile.pop("mode")
    profile.pop("version")
    profile["report"]["local_time"] = "00:05"
    profile["submission"]["blocked_employers"] = ["Example"]
    with owner_context(), SessionLocal() as db:
        db.add(SearchProfile(version=1, criteria=profile))
        db.execute(text("UPDATE app_meta SET value='001' WHERE key='job_agent_schema'"))
        db.execute(text("ALTER TABLE agent_listings DROP COLUMN attributes"))
        db.commit()
    migrate()
    migrate()
    current = online.get("/api/agent/profile").raise_for_status().json()
    assert current["version"] == 2 and current["report"]["local_time"] == "09:00"
    assert current["submission"]["blocked_employers"] == ["Example"]
    with owner_context(), SessionLocal() as db:
        assert db.query(SearchProfile).filter_by(version=1).one().criteria == profile


def test_multiple_notice_cards_keep_own_location():
    from job_agent.config import Criteria
    from job_agent.filtering import evaluate
    from job_agent.sources import parse_page

    msg = EmailMessage()
    msg.set_content(
        """<article><p><a href="https://hh.ru/vacancy/23">Python Developer</a></p>
    <p>Acme, Москва</p><p>Можно удалённо из РФ</p></article>
    <article><a href="https://hh.ru/vacancy/24">Python Junior</a>
    <p>Example, Санкт-Петербург</p><p>Гибрид</p></article>""",
        subtype="html",
    )
    first, second = parse_page("hh_notifications", msg.as_bytes())
    assert first.company == "Acme" and second.company == "Example"
    assert [
        evaluate(Criteria(), item.title, item.company, "", item.attributes)[0]
        for item in (first, second)
    ] == ["MATCH", "SKIP"]


def test_moscow_boundary_and_repeat_in_another_feed(online):
    from backend.accounts.context import owner_context
    from backend.models.db import SessionLocal

    from job_agent.imports import persist_item
    from job_agent.sources import Item

    with owner_context(), SessionLocal() as db:
        for name, key, when in [
            ("rss:a", "first", CUTOFF - timedelta(days=1)),
            ("rss:b", "repeat", CUTOFF - timedelta(hours=1)),
            ("rss:a", "second", CUTOFF),
            ("rss:c", "again", CUTOFF + timedelta(minutes=1)),
        ]:
            title = "Python Junior" if key == "second" else "Python Developer"
            listing, _ = persist_item(
                db,
                name,
                Item(
                    key,
                    f"https://example.invalid/jobs/{key}",
                    title,
                    "Example",
                    "Remote from Russia. " + "Implement APIs and services. " * 7,
                ),
            )
            listing.first_seen = when
        db.commit()
    first = online.get("/api/agent/reports/" + DAY.isoformat()).raise_for_status().json()
    second = online.get("/api/agent/reports/" + (DAY + timedelta(days=1)).isoformat()).json()
    assert first["seen"] == second["seen"] == 2
    assert first["duplicates"] == 1
    assert [job["title"] for job in first["jobs"]] == ["Python Developer"]
    assert {job["title"] for job in second["jobs"]} == {"Python Junior", "Python Developer"}
    # A preview does not count as delivery. After a real issue the repeat disappears.
    from job_agent.models import Digest

    first.pop("status")
    with owner_context(), SessionLocal() as db:
        db.add(
            Digest(
                local_date=DAY,
                snapshot=first,
                status="ACCEPTED",
                message_id="<test@example.invalid>",
            )
        )
        db.commit()
    after = online.get("/api/agent/reports/" + (DAY + timedelta(days=1)).isoformat()).json()
    assert [job["title"] for job in after["jobs"]] == ["Python Junior"]
    assert after["duplicates"] == 1


def test_collect_applies_changed_profile(online, monkeypatch):
    from job_agent import providers

    seen = []

    def fetch(source, *args):
        seen.append(source)
        return providers.Page([], {})

    monkeypatch.setattr(providers, "fetch", fetch)
    online.post("/api/agent/runs").raise_for_status()
    assert len(seen) == 4
    seen.clear()
    current = online.get("/api/agent/profile").json()
    current["sources"]["habr_notifications"]["enabled"] = False
    current["markets"] = ["ru"]
    online.put("/api/agent/profile", json=current).raise_for_status()
    online.post("/api/agent/runs").raise_for_status()
    assert seen == ["hh_notifications"]
    sources = online.get("/api/agent/sources").json()
    assert sources["himalayas"]["status"] == "DISABLED"


def test_gmail_credentials_stay_on_google_hosts(monkeypatch):
    from job_agent.config import Connections

    monkeypatch.setenv("JOB_AGENT_OWNER_EMAIL", "user@example.invalid")
    monkeypatch.setenv("JOB_AGENT_GMAIL_APP_PASSWORD", "test password")
    monkeypatch.setenv("JOB_AGENT_IMAP_HOST", "mail.example.invalid")
    monkeypatch.setenv("JOB_AGENT_SMTP_HOST", "mail.example.invalid")
    monkeypatch.delenv("JOB_AGENT_SMTP_PASSWORD", raising=False)
    monkeypatch.delenv("JOB_AGENT_IMAP_PASSWORD", raising=False)
    settings = Connections.load()
    assert not settings.can_send and not settings.can_read
