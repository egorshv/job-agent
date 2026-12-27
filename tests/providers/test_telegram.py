"""Anonymous channel reads. All responses are synthetic and stay in memory."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Query, Route
from search_engine.providers import Registry
from search_engine.providers.telegram import read_telegram, valid_post
from search_engine.stand.sources import TelegramAccess
from search_engine.transport.http import Fault, Http

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
ROUTE = Route(provider_id="TG", channel="HTML", policy_revision="test")
ACCESS = TelegramAccess(channels=("job_python",))


def client(responder):
    return Http(
        "test",
        ROUTE,
        Policy.synthetic("test", (ROUTE,), NOW),
        lambda: NOW,
        lambda _: True,
        transport=httpx.MockTransport(responder),
        retries=0,
    )


def post(number, text, stamp=NOW):
    return f"""
    <div class="tgme_widget_message js-widget_message" data-post="Job_Python/{number}">
      <div class="tgme_widget_message_bubble">
        <a class="tgme_widget_message_reply">Вакансия: Wrong<br>Найм: UK</a>
        <div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>
        <div class="tgme_widget_message_link_preview">Компания: Wrong</div>
        <a class="tgme_widget_message_date"><time datetime="{stamp.isoformat()}">12:00</time></a>
      </div>
    </div>"""


def parse(html, access=ACCESS):
    with client(lambda _: httpx.Response(200, html=html)) as http:
        return read_telegram(http, None, access)


def test_six_channel_template_works_as_is_and_never_enables_v1_sources():
    root = Path(__file__).resolve().parents[2]
    access = TelegramAccess.model_validate_json((root / "ops/examples/telegram.json").read_bytes())
    assert access.channels == (
        "geekjobs",
        "python_vakansii_jobs",
        "jc_it",
        "job_python",
        "jobs_for_it",
        "pydevjob",
    )
    assert access.interval_minutes == 30 and access.max_pages == 1
    assert not any(m["provider_id"] == "TG" for m in Registry().describe())
    with pytest.raises(ValueError):
        Registry.authorized(ROUTE)
    registry = Registry.local_pilot(ROUTE)
    plans = registry.plan(
        "test",
        Query(market="RU", title_keywords=("python",)),
        "auto",
        NOW,
        Policy.synthetic("test", (ROUTE,), NOW),
    )
    assert not any(p.selected for p in plans)
    assert plans[0].reason == "SYNTHETIC_ONLY"


@pytest.mark.parametrize(
    "value",
    [
        [],
        ["@job_python", "JOB_PYTHON"],
        ["https://t.me/job_python"],
        ["t.me/s/example"],
        ["@+secret"],
        ["../secret"],
        ["channel?q=term"],
        ["job_python/5"],
        ["@MoikrugBot"],
        ["канал"],
        ["a" * 33],
        ["foo@bar"],
        ["@name\n"],
        ["channel%2fpost"],
    ],
)
def test_rejects_untrusted_channel_config(value):
    with pytest.raises(ValueError):
        TelegramAccess.model_validate_json(
            json.dumps(json.loads(ACCESS.model_dump_json()) | {"channels": value})
        )


def test_large_channel_list_waits_for_the_rolling_minute(monkeypatch):
    channels = tuple(f"channel{i}" for i in range(33))
    access = TelegramAccess(channels=channels)
    calls = []
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        assert seconds >= 0
        elapsed += seconds

    def respond(request):
        channel = request.url.path.split("/")[-1]
        calls.append((channel, elapsed))
        advance(0.1)
        return httpx.Response(200, html=post(1, "Python Developer").replace("Job_Python", channel))

    monkeypatch.setattr("search_engine.providers.telegram.monotonic", lambda: elapsed)
    monkeypatch.setattr("search_engine.providers.telegram.sleep", advance)
    with client(respond) as http:
        batch = read_telegram(http, None, access)
    assert tuple(name for name, _ in calls) == channels
    assert batch.pages == len(batch.observations) == 33
    assert calls[29][1] < 60
    assert all(calls[i][1] - calls[i - 30][1] >= 60 for i in range(30, 33))
    assert elapsed < 75


def test_telegram_limits_total_pages_per_poll():
    channels = tuple(f"channel{i}" for i in range(61))
    assert TelegramAccess(channels=channels[:60])
    assert TelegramAccess(channels=channels[:20], max_pages=3)
    with pytest.raises(ValueError):
        TelegramAccess(channels=channels)
    with pytest.raises(ValueError):
        TelegramAccess(channels=channels[:21], max_pages=3)


def test_transport_restricts_requests_and_result_links():
    with client(lambda _: pytest.fail("unexpected read")) as http:
        for url in (
            "https://t.me/robot",
            "https://t.me/s/job_python?after=1",
            "https://t.me/s/job_python?before=0",
            "https://t.me/s/job_python#fragment",
            "https://t.me.example.org/s/job_python",
            "http://t.me/s/job_python",
        ):
            with pytest.raises(Fault):
                http.get(url)
        with pytest.raises(Fault):
            http.get("https://t.me/s/job_python", token="private")
        assert not http.attempts
    credit = "https://t.me/job_python"
    assert valid_post(credit + "/5", credit)
    assert not valid_post(credit + "/5", "https://t.me/example")
    for path in ("/0", "/-1", "/5?url=a", "/5#test", "/5/1"):
        assert not valid_post(credit + path, credit)


@pytest.mark.parametrize(
    "geo,markets",
    [
        ("Найм: РФ", ("RU",)),
        ("Hiring: RU, KZ", ("RU", "INTERNATIONAL")),
        ("Офис: Москва", ("RU",)),
        ("Место работы: Казахстан", ("INTERNATIONAL",)),
        ("Локация: Санкт-Петербург, Россия", ("RU",)),
        ("Remote worldwide", ("INTERNATIONAL",)),
        ("Локация: удалённо по РФ", ("RU",)),
        ("Удалённо по России", ("RU",)),
        ("Remote", ()),
        ("Компания из РФ", ()),
        ("#Москва #удаленка", ()),
        ("Локация: кроме РФ", ()),
        ("Найм: UK<br>Найм: РФ", ()),
        ("Локация: Германия<br>Worldwide", ()),
        ("Hiring: worldwide<br>Найм: РФ", ()),
    ],
)
def test_structured_market_only(geo, markets):
    batch = parse(post(5, f"💼 <b>Вакансия:</b> Python &amp; C++ Developer<br/>{geo}"))
    (row,) = batch.observations
    assert row.job_market == markets
    assert row.job_title == "Python & C++ Developer" and row.company_name is None
    assert row.job_description is None and not row.identity_keys
    assert row.job_status == "UNKNOWN" and row.published_at == NOW


def test_skip_non_jobs_ambiguous_digests_and_old_or_future_posts():
    text = "Senior Python Developer<br>Локация: РФ"
    cases = [
        "",
        "Реклама курса Python",
        "#резюме<br>" + text,
        "Ищу работу<br>" + text,
        "Подборка вакансий<br>" + text,
        "Вакансия: QA<br>Вакансия: Developer",
        "Python Developer @private",
        "События недели<br>" + text,
        "Python Developer<br>Вакансия закрыта",
        "Вакансия: https://example.org",
    ]
    html = "".join(post(i, item) for i, item in enumerate(cases, 1))
    html += post(30, text, NOW - timedelta(hours=48)) + post(31, text, NOW + timedelta(seconds=1))
    assert "NO_RECENT_POSTS" in parse(html).warnings
    fresh = parse(html + post(32, text, NOW - timedelta(hours=47)))
    (row,) = fresh.observations
    assert row.source_key == "32" and row.valid_until == NOW + timedelta(hours=1)


def test_pagination_ignores_links_and_stops_at_last_seen():
    newer = (
        '<a class="tme_messages_more js-messages_more" href="https://evil.example" data-before="42"></a>'
        + post(42, "Python Developer")
    )
    older = post(41, "Junior Python Developer")
    paths = []

    def respond(request):
        paths.append(str(request.url))
        return httpx.Response(200, html=older if request.url.query else newer)

    assert parse(newer).truncated
    access = ACCESS.model_copy(update={"max_pages": 2})
    with client(respond) as http:
        first = read_telegram(http, None, access)
        assert first.pages == 2 and len(first.observations) == 2 and not first.truncated
    with client(respond) as http:
        second = read_telegram(http, first.cursor, access)
        assert second.pages == 1 and second.cursor == first.cursor
    assert paths == [
        "https://t.me/s/job_python",
        "https://t.me/s/job_python?before=42",
        "https://t.me/s/job_python",
    ]
    with pytest.raises(Fault, match="TELEGRAM_FORMAT"):
        parse(newer, access)


@pytest.mark.parametrize(
    "html",
    [
        "<html></html>",
        post(1, "Developer").replace("Job_Python", "other_feed"),
        post(1, "QA Developer")[:-20],
        post(2, "Developer") * 2,
        post(3, "Developer", NOW.replace(tzinfo=None)),
    ],
)
def test_invalid_preview_never_advances_cursor(html):
    with pytest.raises(Fault, match="TELEGRAM_FORMAT"):
        parse(html)


def test_tags_are_not_titles_or_location_and_inline_technology_is_preserved():
    html = post(1, "#вакансия #python #Москва<br>#Python Developer<br>Локация: Россия (удалённо)")
    html += post(2, "Remote Python Developer<br>Найм: Казахстан")
    html += post(3, "Java Developer #Python #Москва")
    rows = parse(html).observations
    assert [(r.job_title, r.job_market) for r in rows] == [
        ("Python Developer", ("RU",)),
        ("Remote Python Developer", ("INTERNATIONAL",)),
        ("Java Developer", ()),
    ]
