import json
from email.message import EmailMessage

import pytest


def notice(text, html=None):
    msg = EmailMessage()
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    msg.add_attachment(
        b"https://hh.ru/vacancy/900", maintype="text", subtype="plain", filename="ignored.txt"
    )
    return msg.as_bytes()


def feed(description="Build APIs with FastAPI"):
    return json.dumps(
        {
            "jobs": [
                {
                    "title": "Remote Python",
                    "companyName": "Example",
                    "applicationLink": "https://himalayas.app/companies/example/jobs/python",
                    "description": f"<p>{description}</p>",
                }
            ]
        }
    ).encode()


def send(client, source, data):
    return client.post("/api/agent/imports/" + source, files={"file": ("input", data)})


def test_t05_saved_pages_and_provenance(client):
    hh = notice(
        "https://hh.ru/vacancy/123?utm_source=foo",
        '<img src="https://tracker.invalid/">'
        '<a href="https://hh.ru/vacancy/123?secret=private">Python-разработчик</a>'
        '<a href="https://spb.hh.ru/vacancy/456">Инженер</a>'
        '<a href="https://hh.ru.example.invalid/vacancy/999">Ignore</a>',
    )
    habr = notice("Python разработчик https://career.habr.com/vacancies/345")
    for source, data, seen in [
        ("hh_notifications", hh, 2),
        ("habr_notifications", habr, 1),
        ("himalayas", feed(), 1),
    ]:
        result = send(client, source, data).raise_for_status().json()
        assert result["inserted"] == result["items_seen"] == seen
        assert result["source"] == source
        assert client.get("/api/agent/runs/" + result["id"]).json() == result
    rows = client.get("/api/agent/jobs?market=ru").json()
    assert {r["external_id"] for r in rows} == {"123", "456", "345"}
    assert "Python-разработчик" in [r["title"] for r in rows]
    assert not any("?" in r["url"] for r in rows)
    assert len(client.get("/api/agent/jobs?source=himalayas").json()) == 1


def test_t06_replay_then_change(client):
    for payload, counts in [(feed(), (1, 0, 0)), (feed(), (0, 0, 1)), (feed("Changed"), (0, 1, 0))]:
        run = send(client, "himalayas", payload).raise_for_status().json()
        assert (run["inserted"], run["updated"], run["unchanged"]) == counts
    rows = client.get("/api/agent/jobs").json()
    assert len(rows) == 1
    item = client.get("/api/agent/jobs/" + rows[0]["id"]).json()
    assert item["version"] == 2
    assert item["description"] == "Changed"
    assert item["allowed_to_submit"] is False


def test_t07_partial_page_rolls_back(client, monkeypatch):
    from job_agent import imports

    original = imports.persist_item
    data = notice("https://hh.ru/vacancy/111\nhttps://hh.ru/vacancy/222")
    with monkeypatch.context() as patch:

        def crash(*args):
            original(*args)
            raise RuntimeError("simulated process failure")

        patch.setattr(imports, "persist_item", crash)
        with pytest.raises(RuntimeError, match="simulated"):
            send(client, "hh_notifications", data)
    assert client.get("/api/agent/jobs").json() == []
    assert send(client, "hh_notifications", data).json()["inserted"] == 2


def test_t08_parser_changed_vs_empty(client):
    for source, content in [
        ("hh_notifications", notice("New format")),
        ("habr_notifications", notice("https://hh.ru/vacancy/123")),
        ("himalayas", b'{"data": []}'),
        ("himalayas", b'{"jobs": [null]}'),
    ]:
        response = send(client, source, content)
        assert response.status_code == 422
        assert response.json()["detail"] == "PARSER_CHANGED"
    assert send(client, "himalayas", b'{"jobs": []}').json()["items_seen"] == 0


def test_t09_disabled_source_and_profile_snapshot(client):
    first = send(client, "himalayas", feed()).json()
    profile = client.get("/api/agent/profile").json()
    profile["sources"]["himalayas"]["enabled"] = False
    profile["queries"] = {"ru": ["Инженер"], "en": ["Engineer"]}
    saved = client.put("/api/agent/profile", json=profile).raise_for_status().json()
    assert send(client, "himalayas", feed()).status_code == 409
    next_run = send(client, "hh_notifications", notice("https://hh.ru/vacancy/333")).json()
    assert next_run["profile_version"] == saved["version"]
    assert client.get("/api/agent/runs/" + first["id"]).json()["profile_version"] < saved["version"]


def test_concurrent_imports_share_one_listing(client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2)

    def import_once():
        barrier.wait(timeout=5)
        return send(client, "himalayas", feed()).raise_for_status().json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(import_once) for _ in range(2)]
        results = [f.result(timeout=15) for f in futures]
    assert sorted(run["inserted"] for run in results) == [0, 1]
    assert {run["profile_version"] for run in results} == {1}
    assert len(client.get("/api/agent/jobs").json()) == 1
