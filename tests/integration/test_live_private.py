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
    data = {}
    if pid != "TG":
        data.update(
            basis="operator-authorized-test",
            approved_until=(now() + timedelta(hours=5)).isoformat(),
        )
    if pid == "P14":
        data.update(
            feed_url="https://remote-job.ru/feed.xml?key=private-value",
            interval_hours=6,
            verified_full_snapshot=True,
        )
    elif pid == "TG":
        data.update(channels=["@Job_Python", "geekjobs"])
    elif pid == "P13" and changes.get("channel", "HTML") == "HTML":
        data.update(channel="HTML", category="development", max_pages=2)
    elif pid in {"P03", "P13"}:
        data.update(
            mailbox="owner@example.org",
            sender="news@hh.ru",
            subscription_revision="v1",
            verified_mail_filter=True,
            verified_ru_hiring_scope=True,
        )
        if pid == "P13":
            data.pop("verified_ru_hiring_scope")
            data.update(sender="news@remocate.app")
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
def pilot(engine, pid, responder, monkeypatch, *, clock=None):
    if clock:
        monkeypatch.setattr(sources, "now", clock)
        monkeypatch.setattr("search_engine.stand.runtime.now", clock)
    service = live_service(engine, provider=pid, transport=httpx.MockTransport(responder))
    if clock:
        service.clock = clock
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


@pytest.mark.parametrize("pid", ["P14", "P03", "P04", "P13", "TG"])
def test_requires_local_opt_in(access, pid):
    with ui({}) as client:
        settings = client.get("/api/settings").json()["live"]
        assert set(settings) == {"P12", "P14", "P03", "P04", "P13", "TG"}
        assert settings[pid]["issue"] == "CONFIG_REQUIRED"
        path = "/api/live/runs"
        assert client.post(path, json=body(pid) | {"public_read": True}).status_code == 422
        assert client.post(path, json=body(pid)).json()["code"] == "CONFIG_REQUIRED"
        changes = {
            "P14": {"feed_url": "https://remote-job.ru.example.com/feed"},
            "TG": {"channels": ["job_python/1"]},
            "P13": {"category": "../jobs"},
            "P03": {"verified_mail_filter": False},
            "P04": {"max_pages": 6},
        }[pid]
        configure(access, pid, **changes)
        assert client.post(path, json=body(pid)).json()["code"] == "CONFIG_INVALID"
        configure(access, pid)
        assert client.post(path, json=body(pid)).json()["code"] == "RESTART_REQUIRED"


@pytest.mark.parametrize("pid", ["P14", "P03", "P04", "P13"])
def test_feed_and_mail_still_require_current_approval(access, pid):
    with ui({}) as client:
        path = "/api/live/runs"
        configure(access, pid, basis="")
        assert client.post(path, json=body(pid)).json()["code"] == "CONFIG_INVALID"
        configure(access, pid, approved_until=now().isoformat())
        assert client.post(path, json=body(pid)).json()["code"] == "ACCESS_EXPIRED"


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
        assert "unknown_market_items" not in data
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
    def __init__(self, domain="hh.ru", label="jobs/hh"):
        self.domain = domain
        self.label = label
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
            payload = {"labels": [{"name": self.label, "id": "L"}]}
        elif path == "messages":
            assert params["labelIds"] == "L" and params["q"].startswith(
                f"from:news@{self.domain} after:"
            )
            payload = {"messages": [{"id": "mail-id"}]}
        elif path == "history":
            self.history.append(params["startHistoryId"])
            payload = {"historyId": "20"}
        else:
            assert path == "messages/mail-id"
            headers = [
                {"name": "From", "value": f"Sender <news@{self.domain}>"},
                {
                    "name": "Authentication-Results",
                    "value": f"mx.google.com; dmarc={self.auth} (p=REJECT) header.from={self.domain}",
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


def post(channel, number, text, stamp):
    return f"""
    <div class="tgme_widget_message js-widget_message" data-post="{channel}/{number}">
      <div class="tgme_widget_message_bubble">
        <div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>
        <a class="tgme_widget_message_date" href="https://example.org/private-value">
          <time datetime="{stamp.isoformat()}">12:00</time>
        </a>
      </div>
    </div>"""


def test_telegram_public_channels_through_worker(engine, access, monkeypatch):
    configure(access, "TG")
    stamp = now() - timedelta(hours=1)
    title = "Python разработчик"
    calls = []

    def respond(request):
        assert request.method == "GET" and request.url.host == "t.me"
        assert not request.url.query and not {"authorization", "cookie"} & request.headers.keys()
        calls.append(request.url.path)
        channel = request.url.path.rsplit("/", 1)[1]
        text = (
            f"#вакансия<br/><b>{title}</b><br>Компания: Альфа<br>Локация: Россия"
            '<br>Контакт @private-value <a href="https://example.org">подробнее</a>'
        )
        html = post(channel, 42, text, stamp)
        if channel == "geekjobs":
            html += post(channel, 43, "Python Developer<br>Remote", stamp)
            html += post(channel, 44, "Python Engineer<br>Hiring: Worldwide", stamp)
            html += post(channel, 45, "Java Developer<br>Стек: Python<br>Найм: РФ", stamp)
        return httpx.Response(200, html=html)

    with pilot(engine, "TG", respond, monkeypatch) as search:
        assert calls == []
        first = check.check(True, "TG")
        assert first["ok"] and first["unique"] == 2 and first["verified_now"] == 2, first
        assert first["unknown_market_matches"] == 1
        assert calls == ["/s/job_python", "/s/geekjobs"]
        cached = search()
        assert cached["stats"]["attempts"] == 0 and cached["stats"]["verified_now"] == 0
        assert cached["stats"]["reasons"]["MARKET_UNKNOWN"] == 1
        assert cached["stats"]["reasons"]["NO_INCLUDE"] == 1
        (unknown,) = cached["unknown_market_items"]
        assert unknown["url"] == "https://t.me/geekjobs/43"
        assert unknown["matched"] == ["python"] and unknown["status"] == "LISTED"
        items = cached["items"]
        assert {item["url"] for item in items} == {
            "https://t.me/job_python/42",
            "https://t.me/geekjobs/42",
        }
        assert all(item["company"] == "Альфа" and item["title"] == title for item in items)
        assert len({item["job_id"] for item in items}) == 2
        path = check.api("live/runs", body("TG") | {"market": "INTERNATIONAL"})["path"]
        international = check.api(path)
        assert [item["title"] for item in international["items"]] == ["Python Engineer"]
        assert international["unknown_market_items"] == [unknown]
        assert len(calls) == 2
        due(engine)
        replay = search()
        assert replay["items"] == items and replay["stats"]["verified_now"] == 0
        assert replay["unknown_market_items"] == [unknown]
        title = "Senior Python разработчик"
        due(engine)
        edit = search()
        assert edit["stats"]["verified_now"] == 2
        assert {item["job_id"] for item in edit["items"]} == {i["job_id"] for i in items}
        assert all(item["title"] == title for item in edit["items"])
        assert {item["valid_until"] for item in edit["items"]} == {i["valid_until"] for i in items}
        with engine.connect() as conn:
            saved = str(conn.scalars(sa.select(t.observation.c.body)).all())
            assert "private-value" not in saved and "example.org" not in saved


def test_telegram_unknown_market_respects_titles_exclusions_and_expiry(engine, access):
    configure(access, "TG", channels=["job_python"])
    stamp = now() - timedelta(hours=47)
    html = "".join(
        post("job_python", i, text, stamp)
        for i, text in enumerate(
            [
                "Python Developer",
                "Junior Python Developer",
                "Java Developer<br>Стек: Python",
                "Python Engineer<br>Hiring: Worldwide",
            ],
            start=1,
        )
    )
    service = live_service(
        engine,
        provider="TG",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, html=html)),
    )
    with ui({"live_tg": service}) as client:
        query = body("TG") | {"exclude_keywords": ["junior"]}
        path = "/api/" + client.post("/api/live/runs", json=query).json()["path"]
        assert service.work_once()
        data = client.get(path).json()
        assert data["items"] == [] and data["stats"]["unique"] == data["stats"]["MATCH"] == 0
        assert data["stats"]["reasons"]["MARKET_UNKNOWN"] == 3
        (unknown,) = data["unknown_market_items"]
        assert unknown["title"] == "Python Developer"
        assert unknown["attribution"] == "https://t.me/job_python"
        assert datetime.fromisoformat(unknown["valid_until"]) == stamp + timedelta(hours=48)
        service.clock = lambda: stamp + timedelta(hours=48)
        assert client.get(path).status_code == 410


def test_telegram_channel_failure_isolated_and_rate_limit_stops(engine, access, monkeypatch):
    configure(access, "TG", channels=["geekjobs", "job_python", "pydevjob"])
    calls = []
    throttled = False

    def respond(request):
        calls.append(request.url.path)
        if throttled:
            return httpx.Response(429)
        if request.url.path == "/s/geekjobs":
            return httpx.Response(200, html="<h1>Channel unavailable</h1>")
        if request.url.path == "/s/job_python":
            return httpx.Response(
                200, html=post("JOB_PYTHON", 9, "Python Developer<br>Найм: РФ", now())
            )
        return httpx.Response(429)

    with pilot(engine, "TG", respond, monkeypatch) as search:
        data = search()
        assert data["status"] == "PARTIAL" and len(data["items"]) == 1
        assert {"TELEGRAM_FORMAT", "RATE_LIMITED"} <= set(data["warnings"])
        assert data["items"][0]["url"] == "https://t.me/job_python/9"
        assert len(calls) == 3
        due(engine)
        calls.clear()
        throttled = True
        failed = search()
        assert len(calls) == 1 and "RATE_LIMITED" in failed["warnings"]
        assert failed["items"] == data["items"] and failed["stats"]["verified_now"] == 0


def test_telegram_config_change_blocks_queue_and_read(engine, access):
    path = configure(access, "TG")
    service = live_service(
        engine, provider="TG", transport=httpx.MockTransport(lambda _: pytest.fail())
    )
    with ui({"live_tg": service}) as client:
        accepted = client.post("/api/live/runs", json=body("TG"))
        assert accepted.status_code == 202
        result = "/api/" + accepted.json()["path"]
        configure(access, "TG", channels=["another_feed"])
        assert client.get(result).json()["code"] == "RESTART_REQUIRED"
        assert service.work_once()
        path.unlink()
        assert client.get(result).json()["code"] == "CONFIG_REQUIRED"


def test_telegram_access_withdrawn_mid_poll_discards_batch(engine, access, monkeypatch):
    path = configure(access, "TG")
    calls = []

    def respond(request):
        calls.append(request.url.path)
        path.unlink()
        return httpx.Response(
            200, html=post("job_python", 7, "Python Developer<br>Найм: РФ", now())
        )

    with pilot(engine, "TG", respond, monkeypatch):
        check.api("live/runs", body("TG"))
        assert calls == ["/s/job_python"]
        with engine.connect() as conn:
            assert not conn.scalar(sa.select(t.observation.c.observation_id))
            assert not conn.scalar(sa.select(t.checkpoint.c.cursor))


GEEKJOB_CARD = """
    <article class="vacancy">
      <h2><a href="/vacancy/64f0abc01234567890abcdef">Python Developer</a></h2>
      <span class="company">Acme</span>
      <span class="hiring-country">RU</span>
      <time itemprop="datePosted" datetime="2026-01-05T12:00:00+03:00"></time>
      <p>private-value</p>
    </article>"""
GEEKJOB_NEXT = '<a rel="next" href="?page=2">Далее</a>'


def test_geekjob_catalog_cli_local_filters_and_refresh(engine, access, monkeypatch):
    at = datetime(2026, 1, 5, 12, tzinfo=UTC)
    expiry = at + timedelta(hours=18)
    configure(access, "P04", max_pages=2, approved_until=expiry.isoformat())
    first = (
        GEEKJOB_CARD
        + """
        <article class="vacancy">
          <h2><a href="/vacancy/64f0abc01234567890abcde1">Python Lead</a></h2>
          <span itemprop="applicantLocationRequirements">
            <meta itemprop="addressCountry" content="RU">
          </span>
        </article>"""
        + GEEKJOB_NEXT
    )
    second = (
        GEEKJOB_CARD
        + """
        <article class="vacancy">
          <h2><a href="https://geekjob.ru/vacancy/64f0abc01234567890abcde2">Python Analyst</a></h2>
          <span class="hiring-country">DE</span>
          <time itemprop="datePosted" datetime="2026-01-04T09:00:00Z"></time>
        </article>
        <article class="vacancy">
          <h2><a href="/vacancy/64f0abc01234567890abcde3">Java Developer</a></h2>
          <span class="company">Python</span>
        </article>"""
    )
    changed = first.replace("Python Developer", "Python Architect")
    pages = iter([first, second, changed, "<p>Login</p>"])
    calls = []

    def respond(request):
        assert request.method == "GET" and request.url.host == "geekjob.ru"
        assert not {"authorization", "cookie"} & request.headers.keys()
        calls.append(request.url.raw_path)
        return httpx.Response(200, html=next(pages))

    with pilot(engine, "P04", respond, monkeypatch, clock=lambda: at) as search:
        settings = check.api("settings")["live"]["P04"]
        assert settings["config_file"] == "geekjob.json" and settings["selectable_market"]
        assert not calls
        result = check.check(True, check.BY_NAME["geekjob"], ["Python"])
        assert result["ok"] and result["source"] == "geekjob"
        assert result["received"] == 5 and result["unique"] == result["verified_now"] == 3
        assert result["no_keyword"] == 1
        assert calls == [b"/vacancies", b"/vacancies?page=2"]

        at += timedelta(hours=11)
        ru = search()
        assert ru["stats"]["attempts"] == ru["stats"]["verified_now"] == 0
        (item,) = ru["items"]
        assert item["company"] == "Acme" and item["status"] == "LISTED"
        assert item["url"] == "https://geekjob.ru/vacancy/64f0abc01234567890abcdef"
        assert item["attribution"] == "https://geekjob.ru" and item["markets"] == ["RU"]
        assert datetime.fromisoformat(item["valid_until"]) == expiry
        assert item["date_kind"] == "published"
        assert datetime.fromisoformat(item["date"]) == datetime(2026, 1, 5, 9, tzinfo=UTC)
        (unknown,) = ru["unknown_market_items"]
        assert unknown["title"] == "Python Lead" and unknown["markets"] == []
        assert unknown["date"] is None
        query = body("P04") | {"market": "INTERNATIONAL"}
        international = check.api(check.api("live/runs", query)["path"])
        assert [i["title"] for i in international["items"]] == ["Python Analyst"]
        assert international["unknown_market_items"] == [unknown]
        query = body("P04") | {"market": "ALL", "published_within_hours": 24}
        day = check.api(check.api("live/runs", query)["path"])
        assert day["items"] == [item] and len(calls) == 2
        assert day["stats"]["reasons"]["DATE_UNKNOWN"] == 2
        assert day["stats"]["reasons"]["OUTSIDE_PERIOD"] == 1

        at += timedelta(hours=1)
        failed = search()
        assert "GEEKJOB_FORMAT" in failed["warnings"] and len(calls) == 4
        assert failed["items"] == [item] and failed["stats"]["verified_now"] == 0
        with engine.connect() as conn:
            assert conn.scalar(sa.select(t.checkpoint.c.revision)) == 1
            assert "private-value" not in str(conn.scalars(sa.select(t.observation.c.body)).all())


@pytest.mark.parametrize("failure", ["withdrawn", "offsite"])
def test_geekjob_discard_unsafe_poll(engine, access, monkeypatch, failure):
    config = configure(access, "P04", max_pages=2)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if failure == "withdrawn":
            config.unlink()
            link = GEEKJOB_NEXT
        else:
            link = '<a rel="next" href="https://example.org/vacancies?page=2">Далее</a>'
        return httpx.Response(200, html=GEEKJOB_CARD + link)

    with pilot(engine, "P04", respond, monkeypatch) as search:
        if failure == "withdrawn":
            check.api("live/runs", body("P04"))
        else:
            result = search()
            assert result["status"] == "FAILED" and "GEEKJOB_PAGINATION" in result["warnings"]
        assert calls == ["/vacancies"]
        with engine.connect() as conn:
            assert not conn.scalar(sa.select(t.observation.c.observation_id))
            assert not conn.scalar(sa.select(t.checkpoint.c.cursor))


def test_geekjob_changed_access_blocks_queued_read(engine, access):
    expiry = (now() + timedelta(hours=5)).isoformat()
    configure(access, "P04", approved_until=expiry)
    service = live_service(
        engine, provider="P04", transport=httpx.MockTransport(lambda _: pytest.fail())
    )
    with ui({"live_p04": service}) as client:
        path = "/api/" + client.post("/api/live/runs", json=body("P04")).json()["path"]
        configure(access, "P04", max_pages=2, approved_until=expiry)
        assert service.work_once()
        assert client.get(path).json()["code"] == "RESTART_REQUIRED"


def test_geekjob_and_telegram_have_independent_access(engine, second_engine, access):
    config = configure(access, "P04")
    configure(access, "TG", channels=["geekjobs"])
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if request.url.host == "geekjob.ru":
            return httpx.Response(200, html=GEEKJOB_CARD + GEEKJOB_NEXT)
        return httpx.Response(200, html=post("geekjobs", 42, "Python Developer", now()))

    catalog = live_service(engine, provider="P04", transport=httpx.MockTransport(respond))
    telegram = live_service(second_engine, provider="TG", transport=httpx.MockTransport(respond))
    with ui({"live_p04": catalog, "live_tg": telegram}) as client:
        query = body("P04") | {"sources": ["TG", "P04"], "market": "ALL"}
        path = "/api/" + client.post("/api/live/runs", json=query).json()["path"]
        assert catalog.work_once() and telegram.work_once()
        data = client.get(path).json()
        assert calls == ["https://geekjob.ru/vacancies", "https://t.me/s/geekjobs"]
        assert "GEEKJOB_PAGE_LIMIT" in data["details"]["P04"]["warnings"]
        assert data["stats"]["unique"] == 2
        assert {i["sources"][0] for i in data["items"]} == {"P04", "TG"}
        config.unlink()
        revoked = client.get(path).json()
        assert revoked["status"] == "PARTIAL" and revoked["stats"]["unique"] == 1
        assert [i["sources"] for i in revoked["items"]] == [["TG"]]
        assert client.post("/api/live/runs", json=query).json()["code"] == "CONFIG_REQUIRED"
        assert not telegram.work_once() and not catalog.work_once()


def test_remocate_catalog_pages_cache_and_markets(engine, access, monkeypatch):
    configure(access, "P13")
    calls = []
    common = """<a href="/jobs/python-engineer?utm_campaign=private-value">
        <h2>Python Engineer</h2><p>Acme</p><span>Remote</span><span>🌎 World</span></a>"""
    first = (
        common
        + """
        <a href="/jobs/dev"><h2>Python Developer</h2><p>Example</p><span>Remote</span></a>
        <a href="/jobs/other"><h2>Java Developer</h2><p>Python</p><span>Remote</span></a>
        <a href="/job-categories/development?page=2" rel="next">Next</a>"""
    )
    second = (
        common
        + """
        <article><h2><a href="/jobs/relocate">Python Developer</a></h2>
        <p>Orbit</p><span>Relocation Poland</span></article>
        <a href="/jobs/ru"><h2>Python Engineer</h2><span>Relocation Russia</span></a>
        <a href="?page=3">Next</a>"""
    )

    def respond(request):
        assert request.method == "GET" and request.url.host == "www.remocate.app"
        assert not {"cookie", "authorization"} & request.headers.keys()
        calls.append(request.url.raw_path)
        return httpx.Response(200, html=first if len(calls) == 1 else second)

    with pilot(engine, "P13", respond, monkeypatch) as search:
        assert not calls
        result = check.check(True, "P13", ["Python"])
        assert result["ok"] and result["channel"] == "HTML"
        assert result["received"] == 6 and result["verified_now"] == 2
        assert result["unknown_market_matches"] == 1
        assert {"REMOCATE_PAGE_LIMIT", "TRUNCATED"} <= set(result["warnings"])
        assert calls == [b"/job-categories/development", b"/job-categories/development?page=2"]
        cached = search()
        assert cached["stats"]["attempts"] == 0
        assert cached["items"][0]["job_location"] == "Russia"
        assert cached["unknown_market_items"][0]["job_location"] is None
        path = check.api("live/runs", body("P13") | {"market": "INTERNATIONAL"})["path"]
        items = {i["company"]: i for i in check.api(path)["items"]}
        assert items["Acme"]["url"] == "https://www.remocate.app/jobs/python-engineer"
        assert items["Acme"]["work_format"] == "REMOTE"
        assert items["Orbit"]["relocation_required"] is True
        assert items["Orbit"]["job_location"] == "Poland"
        assert items["Orbit"]["work_format"] is None and len(calls) == 2
        assert items["Orbit"]["date"] is None
        query = body("P13") | {"market": "ALL", "published_within_hours": 168}
        filtered = check.api(check.api("live/runs", query)["path"])
        assert not filtered["items"] and filtered["stats"]["reasons"]["DATE_UNKNOWN"] == 5
        assert len(calls) == 2
        with engine.connect() as conn:
            assert json.loads(conn.scalar(sa.select(t.checkpoint.c.cursor))) == {
                "pages": [1, 2],
                "max_pages": 2,
                "more": True,
            }
            assert "private-value" not in str(conn.scalars(sa.select(t.observation.c.body)).all())


@pytest.mark.parametrize("failure", ["format", "withdrawn", "cycle", "offsite"])
def test_remocate_catalog_failure_discards_poll(engine, access, monkeypatch, failure):
    path = configure(access, "P13")
    calls = []
    first = '<a href="/jobs/python"><h2>Python Developer</h2></a>'

    def respond(request):
        calls.append(request.url.raw_path)
        if failure == "withdrawn":
            path.unlink()
        if len(calls) == 1:
            url = "https://example.org/?page=2" if failure == "offsite" else "?page=2"
            return httpx.Response(200, html=first + f'<a href="{url}">Next</a>')
        return httpx.Response(200, html=first if failure == "cycle" else "<p>Login</p>")

    with pilot(engine, "P13", respond, monkeypatch) as search:
        if failure == "withdrawn":
            check.api("live/runs", body("P13"))
        else:
            result = search()
            assert result["status"] == "FAILED"
            expected = "REMOCATE_FORMAT" if failure == "format" else "REMOCATE_PAGINATION"
            assert expected in result["warnings"]
        assert len(calls) == (1 if failure in {"withdrawn", "offsite"} else 2)
        with engine.connect() as conn:
            assert not conn.scalar(sa.select(t.observation.c.observation_id))
            assert not conn.scalar(sa.select(t.checkpoint.c.cursor))


def test_remocate_weekly_mail_window_checkpoint_and_isolation(engine, access, monkeypatch):
    configure(access, "P13", channel="EMAIL")
    responder = Mail("remocate.app", "jobs/remocate")
    responder.received = now() - timedelta(days=6, hours=23)
    responder.html = """
        <a href="https://www.remocate.app/jobs/dev?utm_source=private-value">
        <h2>Python Developer</h2><span>Remote Worldwide</span></a>
        <a href="https://hh.ru/vacancy/123">Python Developer</a>
        <a href="https://www.remocate.app/jobs/unknown">Python Lead</a>
        <img src="https://example.org/private-value">"""
    with pilot(engine, "P13", responder, monkeypatch) as search:
        result = check.check(True, "P13", ["Python"])
        assert result["ok"] and result["channel"] == "EMAIL" and result["window_days"] == 7
        assert result["unique"] == 1 and result["unknown_market_matches"] == 1
        due(engine)
        cached = search()
        assert responder.history == ["10", "20"]
        assert "NO_NEW_MAIL" in cached["warnings"]
        assert not cached["items"]
        (unknown,) = cached["unknown_market_items"]
        assert unknown["url"] == "https://www.remocate.app/jobs/unknown"
        stamp = datetime.fromisoformat(unknown["checked_at"])
        assert datetime.fromisoformat(unknown["valid_until"]) == stamp + timedelta(days=7)
        with engine.connect() as conn:
            saved = str(conn.scalars(sa.select(t.observation.c.body)).all())
            assert not any(key in saved for key in ("mail-id", "private-value", "hh.ru"))


def test_remocate_and_hh_filter_by_receipt_and_share_results(engine, second_engine, access):
    configure(access, "P03")
    configure(access, "P13", channel="EMAIL")
    digest = Mail("remocate.app", "jobs/remocate")
    digest.received -= timedelta(days=5)
    digest.html = '<a href="https://www.remocate.app/jobs/dev">Python Developer</a>'
    hh = live_service(engine, provider="P03", transport=httpx.MockTransport(Mail()))
    remocate = live_service(second_engine, provider="P13", transport=httpx.MockTransport(digest))
    with ui({"live_p03": hh, "live_p13": remocate}) as client:
        query = body("P03") | {"sources": ["P13", "P03"], "market": "ALL"}

        def search(hours):
            payload = query | {"published_within_hours": hours}
            path = client.post("/api/live/runs", json=payload).json()["path"]
            assert hh.work_once() and remocate.work_once()
            return client.get("/api/" + path).json()

        day = search(24)
        assert [i["sources"] for i in day["items"]] == [["P03"]]
        assert day["stats"]["reasons"]["OUTSIDE_PERIOD"] == 1
        week = search(168)
        assert [i["sources"] for i in week["items"]] == [["P03"], ["P13"]]
        assert not week["unknown_market_items"]
        assert week["items"][1]["date_kind"] == "received"
        assert week["details"]["P13"]["stats"]["window_days"] == 7
        assert week["details"]["P13"]["stats"]["attempts"] == 0


@pytest.mark.parametrize("code", ["MAIL_SKIPPED", "LABEL_UNAVAILABLE", "TEMPLATE_DRIFT"])
def test_remocate_mail_validates_label_window_and_template(engine, access, monkeypatch, code):
    configure(access, "P13", channel="EMAIL")
    responder = Mail("remocate.app", "jobs/hh" if code == "LABEL_UNAVAILABLE" else "jobs/remocate")
    if code == "MAIL_SKIPPED":
        responder.received -= timedelta(days=7)
    with pilot(engine, "P13", responder, monkeypatch) as search:
        result = search()
        assert code in result["warnings"] and not result.get("items")
        if code != "TEMPLATE_DRIFT":
            assert ("messages/mail-id", "full") not in responder.calls
        else:
            with engine.connect() as conn:
                assert not conn.scalar(sa.select(t.checkpoint.c.cursor))


def test_remocate_channel_switch_invalidates_queued_access(engine, access):
    configure(access, "P13")
    service = live_service(
        engine, provider="P13", transport=httpx.MockTransport(lambda _: pytest.fail())
    )
    with ui({"live_p13": service}) as client:
        path = "/api/" + client.post("/api/live/runs", json=body("P13")).json()["path"]
        configure(access, "P13", channel="EMAIL")
        assert service.work_once()
        assert client.get(path).json()["code"] == "RESTART_REQUIRED"
    mail = live_service(
        engine, provider="P13", transport=httpx.MockTransport(lambda _: pytest.fail())
    )
    (access / "gmail.token").unlink()
    with ui({"live_p13": mail}) as client:
        assert (
            client.post("/api/live/runs", json=body("P13")).json()["code"] == "GMAIL_TOKEN_REQUIRED"
        )


def test_remocate_token_revoked_before_message_body(engine, access, monkeypatch):
    configure(access, "P13", channel="EMAIL")
    responder = Mail("remocate.app", "jobs/remocate")

    def withdraw(request):
        reply = responder(request)
        if request.url.params.get("format") == "metadata":
            (access / "gmail.token").unlink()
        return reply

    with pilot(engine, "P13", withdraw, monkeypatch):
        check.api("live/runs", body("P13"))
        assert responder.calls[-1] == ("messages/mail-id", "metadata")
        with engine.connect() as conn:
            assert not conn.scalar(sa.select(t.checkpoint.c.cursor))
            assert not conn.scalar(sa.select(t.observation.c.observation_id))


def test_remocate_failed_refresh_keeps_previous_catalog(engine, access, monkeypatch):
    configure(access, "P13")
    pages = iter(
        [
            '<a href="/jobs/first"><h2>Python Developer</h2><span>Relocation Russia</span></a>',
            (
                '<a href="/jobs/second"><h2>Python Developer</h2><span>Relocation Russia</span></a>'
                '<a href="?page=2">Next</a>'
            ),
            "<html>Unavailable</html>",
        ]
    )
    with pilot(
        engine, "P13", lambda _: httpx.Response(200, html=next(pages)), monkeypatch
    ) as search:
        first = search()
        assert len(first["items"]) == 1
        due(engine)
        result = search()
        assert result["items"] == first["items"] and result["stats"]["verified_now"] == 0
        assert "REMOCATE_FORMAT" in result["warnings"]
        with engine.connect() as conn:
            assert conn.scalar(sa.select(t.checkpoint.c.revision)) == 1


def test_live_combines_isolated_queues_periods_and_partial_results(engine, second_engine, access):
    config = configure(access, "TG", channels=["job_python"])
    calls = []
    base = now()
    guid = "https://himalayas.app/companies/example/jobs/python"
    listing = {
        "guid": guid,
        "applicationLink": guid + "?utm_source=api",
        "companyName": "Example",
        "title": "Python Engineer",
        "pubDate": int((base - timedelta(hours=28)).timestamp()),
        "expiryDate": int((base + timedelta(hours=2)).timestamp()),
    }
    restricted = listing | {
        "guid": guid + "-restricted",
        "applicationLink": guid + "-restricted?utm_source=api",
        "locationRestrictions": ["Ireland"],
    }

    def respond(req):
        calls.append(req.url.host)
        if req.url.host == "t.me":
            html = "".join(
                post("job_python", i, title, base - timedelta(hours=age))
                for i, (title, age) in enumerate(
                    [
                        ("Python Engineer<br>Найм: РФ", 1),
                        ("Python Developer", 30),
                        ("Python Developer<br>Hiring: Worldwide", 90),
                        ("Python Engineer", 170),
                        ("Junior Python Developer", 10),
                    ],
                    1,
                )
            )
            return httpx.Response(200, html=html)
        assert req.url.host == "himalayas.app"
        if req.url.path.endswith("/search"):
            if req.url.params["q"] == "developer":
                raise httpx.ConnectError("offline")
            if req.url.params["q"] == "engineer":
                return httpx.Response(200, json={"jobs": [{}]})
            assert "worldwide" not in req.url.params
            return httpx.Response(200, json={"jobs": [listing, restricted]})
        current = restricted if req.url.path.endswith("-restricted") else listing
        return httpx.Response(200, json={"job": current})

    transport = httpx.MockTransport(respond)
    public = live_service(engine, transport=transport)
    telegram = live_service(second_engine, provider="TG", transport=transport)
    query = body("TG") | {
        "market": "ALL",
        "sources": ["P12", "TG"],
        "public_read": True,
        "exclude_keywords": ["Junior"],
    }
    with ui({"live": public, "live_tg": telegram}) as client:

        def search(hours, **extra):
            response = client.post(
                "/api/live/runs", json=query | {"published_within_hours": hours} | extra
            )
            assert response.status_code == 202, response.text
            path = "/api/" + response.json()["path"]
            assert public.work_once()
            assert client.get(path).json()["status"] == "WAITING"
            assert telegram.work_once()
            result = client.get(path).json()
            assert result["stats"]["unique"] == len(result["items"])
            return path, result

        assert not calls
        _, day = search(24)
        assert [i["markets"] for i in day["items"]] == [["RU"]]
        assert not day["location_restricted_items"]
        assert day["stats"]["attempts"] == len(calls) == 4
        _, two_days = search(48, sources=["TG", "P12"])
        assert [i["date_kind"] for i in two_days["items"]] == ["published", "updated", "published"]
        assert two_days["stats"]["attempts"] == 0
        assert two_days["stats"]["reasons"]["EXCLUDED"] == 1
        assert not two_days["unknown_market_items"]
        assert two_days["items"][1]["markets"] == []
        assert two_days["items"][1]["url"] == listing["applicationLink"]
        assert two_days["stats"]["reasons"]["LOCATION_RESTRICTED"] == 1
        assert two_days["location_restricted_items"][0]["url"] == restricted["applicationLink"]
        path, week = search(168)
        assert len(week["items"]) == 4
        assert week["items"][-1]["markets"] == ["INTERNATIONAL"]
        assert calls.count("t.me") == 2 and calls.count("himalayas.app") == 3
        assert week["location_restricted_items"] == two_days["location_restricted_items"]
        _, partial = search(168, title_keywords=["Developer"])
        assert partial["status"] == "PARTIAL"
        assert partial["providers"]["P12"] == "failed"
        assert "NETWORK_ERROR" in partial["details"]["P12"]["warnings"]
        assert len(partial["items"]) == 2
        assert all(i["sources"] == ["TG"] for i in partial["items"])
        _, invalid = search(168, title_keywords=["Engineer"])
        assert invalid["stats"]["invalid"] == 1
        assert invalid["stats"]["unique"] == invalid["stats"]["MATCH"] == 1
        assert invalid["items"][0]["sources"] == ["TG"]
        assert "SCHEMA_ERROR" in invalid["details"]["P12"]["warnings"]

        config.unlink()
        revoked = client.get(path).json()
        assert revoked["status"] == "PARTIAL"
        assert [i["sources"] for i in revoked["items"]] == [["P12"]]
        assert "CONFIG_REQUIRED" in revoked["warnings"]
        assert client.post("/api/live/runs", json=query).status_code == 409
        assert not public.work_once()


def test_feed_stamp_is_not_a_publication_date(engine, access, monkeypatch):
    configure(access, "P14")
    with pilot(engine, "P14", lambda _: feed(job(1)), monkeypatch) as search:
        assert search()["items"][0]["date"] is None
        query = body("P14") | {"published_within_hours": 168}
        result = check.api(check.api("live/runs", query)["path"])
        assert result["items"] == []
        assert result["stats"]["reasons"]["DATE_UNKNOWN"] == 1


def test_weekly_mail_backfill_uses_receipt_time(engine, access, monkeypatch):
    configure(access, "P03")
    mail = Mail()
    mail.received = now() - timedelta(days=5)
    with pilot(engine, "P03", mail, monkeypatch) as search:
        assert not search()["items"]
        query = body("P03") | {"published_within_hours": 168}
        result = check.api(check.api("live/runs", query)["path"])
        (item,) = result["items"]
        assert item["date_kind"] == "received"
        assert item["date"] == item["checked_at"]
