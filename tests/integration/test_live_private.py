"""Local opt-in flows through HTTP, worker, PostgreSQL and fake provider responses."""

import base64
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from search_engine.stand import check, create_app, sources
from search_engine.stand.runtime import live_service
from search_engine.storage import tables as t

pytestmark = pytest.mark.postgres


def now():
    return datetime.now(UTC)


def configure(tmp_path, pid, **changes):
    data = {
        "basis": "operator-authorized-test",
        "approved_until": (now() + timedelta(hours=5)).isoformat(),
    }
    if pid == "P14":
        data.update(
            feed_url="https://remote-job.ru/feed.xml?key=private-value",
            interval_hours=6,
            verified_full_snapshot=True,
        )
    else:
        data.update(
            mailbox="owner@example.org",
            sender="news@hh.ru",
            subscription_revision="v1",
            verified_mail_filter=True,
            verified_ru_hiring_scope=True,
        )
        (tmp_path / "gmail.token").write_text("private-value")
    path = tmp_path / (sources.LIVE[pid].key + ".json")
    path.write_text(json.dumps(data | changes))
    return path


@contextmanager
def ui(services):
    @contextmanager
    def runtime():
        yield services, []

    with TestClient(
        create_app(runtime), base_url="http://localhost", headers={"X-Search-Stand": "1"}
    ) as client:
        yield client


@pytest.fixture
def access(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "ACCESS", tmp_path)
    return tmp_path


def body(pid):
    return {"market": "RU", "title_keywords": ["Python"], "private_read": True, "sources": [pid]}


@contextmanager
def pilot(engine, pid, responder, monkeypatch):
    service = live_service(engine, provider=pid, transport=httpx.MockTransport(responder))
    with ui({sources.service_key(pid): service}) as client:

        def api(path, body=None):
            if body is not None:
                response = client.post("/api/" + path, json=body)
                assert response.status_code == 202, response.text
                assert service.work_once()
            else:
                response = client.get("/api/" + path)
                assert response.status_code == 200, response.text
            for private in (
                "private-value",
                "owner@example.org",
                "operator-authorized-test",
                "mail-id",
            ):
                assert private not in response.text
            return response.json()

        def search():
            return api(api("live/runs", body(pid))["path"])

        monkeypatch.setattr(check, "api", api)
        assert api("settings")["live"][pid]["issue"] is None
        yield search


@pytest.mark.parametrize("pid", ["P14", "P03"])
def test_requires_local_opt_in(access, pid):
    with ui({}) as client:
        settings = client.get("/api/settings").json()["live"]
        assert set(settings) == {"P12", "P14", "P03"}
        assert settings[pid]["issue"] == "CONFIG_REQUIRED"
        path = "/api/live/runs"
        assert client.post(path, json=body(pid) | {"public_read": True}).status_code == 422
        assert client.post(path, json=body(pid)).json()["code"] == "CONFIG_REQUIRED"
        changes = (
            {"feed_url": "https://remote-job.ru.example.com/feed"}
            if pid == "P14"
            else {"verified_mail_filter": False}
        )
        configure(access, pid, **changes)
        assert client.post(path, json=body(pid)).json()["code"] == "CONFIG_INVALID"
        configure(access, pid, approved_until=now().isoformat())
        assert client.post(path, json=body(pid)).json()["code"] == "ACCESS_EXPIRED"
        configure(access, pid)
        assert client.post(path, json=body(pid)).json()["code"] == "RESTART_REQUIRED"


def feed(rows, stamp=None, etag='"v1"'):
    stamp = stamp or (now() - timedelta(minutes=2)).isoformat()
    xml = f'<source creation-time="{stamp}"><vacancies>{rows}</vacancies></source>'
    return httpx.Response(
        200, content=xml.encode(), headers={"content-type": "text/xml", "etag": etag}
    )


def job(key, place="Россия, Москва"):
    return f"""<vacancy><job-name>Python developer</job-name><company><name>Company</name></company>
    <url>https://remote-job.ru/vacancy/show/{key}/dev?key=private-value</url>
    <description>private-value</description><address><location>{place}</location></address></vacancy>"""


def due(engine):
    with engine.begin() as conn:
        conn.execute(
            t.schedule.update().values(
                next_at=now() - timedelta(seconds=1), last_success=now() - timedelta(days=1)
            )
        )
        conn.execute(t.quota_debit.delete())


def test_remote_job_full_refresh_and_304(engine, access, monkeypatch):
    configure(access, "P14")
    responses = iter(
        [
            feed(job(1) + job(2, "Удалённо")),
            httpx.Response(304),
            feed(job(3), etag='"v2"'),
            feed(""),
        ]
    )
    tags = []

    def respond(request):
        assert request.url.host == "remote-job.ru" and request.url.params["key"] == "private-value"
        tags.append(request.headers.get("if-none-match"))
        return next(responses)

    with pilot(engine, "P14", respond, monkeypatch) as search:
        result = check.check(True, "P14")
        assert result["ok"] and result["unique"] == 1, result
        data = search()
        assert data["stats"]["attempts"] == 0 and data["stats"]["verified_now"] == 0
        assert data["stats"]["reasons"]["MARKET_UNKNOWN"] == 1
        assert data["items"][0]["url"] == "https://remote-job.ru/vacancy/show/1/dev"
        due(engine)
        cached = search()
        assert "NOT_MODIFIED" in cached["warnings"] and cached["stats"]["verified_now"] == 0
        due(engine)
        replaced = search()
        assert [i["url"] for i in replaced["items"]] == ["https://remote-job.ru/vacancy/show/3/dev"]
        due(engine)
        failed = search()
        assert "FEED_INCOMPLETE" in failed["warnings"]
        assert failed["items"] == replaced["items"]
        assert tags == [None, '"v1"', '"v1"', '"v2"']
        with engine.connect() as conn:
            assert json.loads(conn.scalar(sa.select(t.checkpoint.c.cursor)))[1] == '"v2"'


@pytest.mark.parametrize("case", ["stale", "duplicate", "malformed", "host"])
def test_invalid_feed_never_published(engine, access, monkeypatch, case):
    configure(access, "P14")
    reply = {
        "stale": feed(job(1), (now() - timedelta(hours=13)).isoformat()),
        "duplicate": feed(job(1) * 2),
        "malformed": feed(job(1) + "<vacancy>"),
        "host": feed(job(1).replace("remote-job.ru", "example.org")),
    }[case]
    with pilot(engine, "P14", lambda _: reply, monkeypatch) as search:
        result = search()
        assert result["status"] == "FAILED", result
        with engine.connect() as conn:
            assert not conn.scalar(sa.select(t.checkpoint.c.cursor))
            assert not conn.scalar(sa.select(t.observation.c.observation_id))


class Mail:
    def __init__(self):
        self.history = []
        self.calls = []
        self.address = "owner@example.org"
        self.auth = "pass"
        self.received = now() - timedelta(minutes=3)
        self.html = '<a href="https://spb.hh.ru/vacancy/456?click=private-value"><b>Python</b> developer</a>'
        self.html += '<img src="https://example.org/private-value"><a href="https://hh.ru/vacancy/456">Откликнуться</a>'

    def __call__(self, request):
        assert request.url.host == "gmail.googleapis.com"
        assert request.headers["authorization"] == "Bearer private-value"
        path = request.url.path.split("/me/")[1]
        params = request.url.params
        self.calls.append((path, params.get("format")))
        if path == "profile":
            payload = {"emailAddress": self.address, "historyId": "10"}
        elif path == "labels":
            payload = {"labels": [{"name": "jobs/hh", "id": "L"}]}
        elif path == "messages":
            assert params["labelIds"] == "L" and params["q"].startswith("from:news@hh.ru after:")
            payload = {"messages": [{"id": "mail-id"}]}
        elif path == "history":
            self.history.append(params["startHistoryId"])
            payload = {"historyId": "20"}
        else:
            assert path == "messages/mail-id"
            headers = [
                {"name": "From", "value": "HH <news@hh.ru>"},
                {
                    "name": "Authentication-Results",
                    "value": f"mx.google.com; dmarc={self.auth} (p=REJECT) header.from=hh.ru",
                },
            ]
            part = {"headers": headers}
            if params["format"] == "full":
                part.update(
                    mimeType="text/html",
                    body={"data": base64.urlsafe_b64encode(self.html.encode()).decode()},
                )
            else:
                assert params.get_list("metadataHeaders") == ["From", "Authentication-Results"]
            payload = {
                "id": "mail-id",
                "internalDate": str(int(self.received.timestamp() * 1000)),
                "labelIds": ["L"],
                "payload": part,
            }
        return httpx.Response(200, json=payload)


def test_hh_checkpoint_and_isolation(engine, access, monkeypatch):
    configure(access, "P03")
    responder = Mail()
    with pilot(engine, "P03", responder, monkeypatch) as search:
        result = check.check(True, "P03")
        assert result["ok"] and result["unique"] == 1, result
        assert not check.check(True, "P03")["ok"]
        due(engine)
        data = search()
        assert responder.history == ["10", "20"]
        assert data["items"][0]["url"] == "https://hh.ru/vacancy/456"
        assert data["stats"]["verified_now"] == 0 and "NO_NEW_MAIL" in data["warnings"]
        assert data["items"][0]["status"] == "LISTED"
        with engine.connect() as conn:
            saved = str(conn.scalar(sa.select(t.observation.c.body)))
            assert "private-value" not in saved and "mail-id" not in saved


@pytest.mark.parametrize(
    "case,code",
    [
        ("other", "MAILBOX_MISMATCH"),
        ("old", "MAIL_SKIPPED"),
        ("untrusted", "MAIL_SKIPPED"),
        ("template", "TEMPLATE_DRIFT"),
        ("digest", "DIGEST_LINK_ONLY"),
    ],
)
def test_hh_mail_boundaries(engine, access, monkeypatch, case, code):
    configure(access, "P03")
    responder = Mail()
    if case == "other":
        responder.address = "other@example.org"
    if case == "old":
        responder.received -= timedelta(days=3)
    if case == "untrusted":
        responder.auth = "fail"
    if case == "template":
        responder.html = '<a href="https://example.org/track">Python developer</a>'
    if case == "digest":
        responder.html = '<a href="https://hh.ru/search/vacancy?query=private-value">Digest</a>'
    with pilot(engine, "P03", responder, monkeypatch) as search:
        data = search()
        assert code in data["warnings"] and not data.get("items"), data
        if case in ("other", "old", "untrusted"):
            assert ("messages/mail-id", "full") not in responder.calls
        if case == "other":
            assert responder.calls == [("profile", None)]
        if case == "template":
            with engine.connect() as conn:
                assert not conn.scalar(sa.select(t.checkpoint.c.cursor))


def test_new_feed_stamp_keeps_identity_without_reviving_a_replay(engine, access, monkeypatch):
    configure(access, "P14")
    older = (now() - timedelta(hours=10)).isoformat()
    newer = (now() - timedelta(hours=1)).isoformat()
    responses = iter(
        [feed(job(1), older), feed(job(1), newer), feed(job(1), newer), feed(job(2), older)]
    )
    with pilot(engine, "P14", lambda _: next(responses), monkeypatch) as search:
        first = search()["items"][0]
        due(engine)
        refreshed = search()
        second = refreshed["items"][0]
        assert first["job_id"] == second["job_id"]
        assert first["valid_until"] < second["valid_until"]
        assert refreshed["stats"]["verified_now"] == 1
        due(engine)
        replay = search()
        assert replay["items"] == [second] and replay["stats"]["verified_now"] == 0
        due(engine)
        rejected = search()
        assert "FEED_TIMESTAMP" in rejected["warnings"] and rejected["items"] == [second]


def test_private_access_rechecked_at_submission_and_read(engine, access, monkeypatch):
    configure(access, "P03")
    responder = Mail()
    service = live_service(engine, provider="P03", transport=httpx.MockTransport(responder))
    with ui({"live_p03": service}) as client:
        accepted = client.post("/api/live/runs", json=body("P03"))
        assert accepted.status_code == 202
        path = "/api/" + accepted.json()["path"]
        (access / "gmail.token").write_text("")
        assert client.get(path).json()["code"] == "GMAIL_TOKEN_REQUIRED"
        assert (
            client.post("/api/live/runs", json=body("P03")).json()["code"] == "GMAIL_TOKEN_REQUIRED"
        )
        configure(access, "P03", subscription_revision="v2")
        assert client.get(path).json()["code"] == "RESTART_REQUIRED"
        assert service.work_once()
        assert not responder.calls
