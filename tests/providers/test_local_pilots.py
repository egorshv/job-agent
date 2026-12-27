"""Offline contracts for the local XML, notification and OAuth formats."""

import base64
import hashlib
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import pytest

from search_engine.providers.local_jobs import _created, _digest, valid_link


def test_digest_formats_and_direct_links():
    links = _digest(
        "text/plain",
        "Python Engineer\nhttps://hh.ru/vacancy/123?secret=123\n"
        "Lead Developer — https://msk.hh.ru/vacancy/234",
    )
    assert links == {"123": "Python Engineer", "234": "Lead Developer"}
    assert _digest(
        "text/html",
        '<a href="https://hh.ru/vacancy/123"><strong>Engineer</strong></a>'
        '<a href="https://hh.ru/vacancy/234">Developer</a>',
    ) == {"123": "Engineer", "234": "Developer"}
    for url in (
        "https://evil.hh.ru.example.org/vacancy/123",
        "https://hh.ru@evil.example/vacancy/123",
        "https://hh.ru/redirect?url=/vacancy/123",
    ):
        with pytest.raises(ValueError):
            _digest("text/html", f'<a href="{url}">Engineer</a>')
    assert _created("2026-04-11 11:41:00 GMT+3") == datetime(2026, 4, 11, 8, 41, tzinfo=UTC)
    assert not valid_link("P14", "https://remote-job.ru/vacancy/show/123/%2e%2e")
    assert not valid_link("P03", "https://hh.ru/vacancy/123?private=value")


def test_local_oauth(tmp_path, monkeypatch):
    from threading import Thread

    path = Path(__file__).resolve().parents[2] / "ops/gmail_token.py"
    spec = importlib.util.spec_from_file_location("gmail_token", path)
    oauth = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(oauth)
    client = tmp_path / "client.json"
    client.write_text(
        json.dumps({"installed": {"client_id": "example", "client_secret": "example"}})
    )
    settings = {
        "mailbox": "owner@example.org",
        "sender": "news@hh.ru",
        "basis": "local",
        "approved_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "verified_mail_filter": True,
        "verified_ru_hiring_scope": True,
    }
    (tmp_path / "hh.json").write_text(json.dumps(settings))
    query = {}

    def browser(url):
        assert urlsplit(url).netloc == "accounts.google.com"
        query.update(parse_qs(urlsplit(url).query))
        assert query["scope"] == [oauth.SCOPE]
        assert query["code_challenge_method"] == ["S256"]
        assert query["access_type"] == ["online"]
        callback = query["redirect_uri"][0] + "?code=placeholder&state=" + query["state"][0]
        assert callback.startswith("http://127.0.0.1:")
        Thread(target=lambda: urlopen(callback, timeout=5).close(), daemon=True).start()
        return True

    class Exchange:
        def open(self, request, timeout):
            assert request.full_url == "https://oauth2.googleapis.com/token"
            verifier = parse_qs(request.data)[b"code_verifier"][0]
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).decode().rstrip("=")
            )
            assert query["code_challenge"] == [challenge]
            return BytesIO(
                json.dumps(
                    {"scope": oauth.SCOPE, "access_token": "temporary", "refresh_token": "ignore"}
                ).encode()
            )

    monkeypatch.setattr(oauth.webbrowser, "open", browser)
    monkeypatch.setattr(oauth, "build_opener", lambda *_: Exchange())
    oauth.run(client, tmp_path)
    target = tmp_path / "gmail.token"
    assert target.read_text() == "temporary" and target.stat().st_mode & 0o077 == 0
    (tmp_path / "hh.json").write_text(json.dumps(settings | {"verified_mail_filter": False}))
    with pytest.raises(ValueError):
        oauth.run(client, tmp_path)
    (tmp_path / "remocate.json").write_text(json.dumps(settings | {"channel": "HTML"}))
    with pytest.raises(ValueError):
        oauth.run(client, tmp_path, "remocate")
    settings.pop("verified_ru_hiring_scope")
    settings.update(channel="EMAIL", sender="alerts@remocate.app", subscription_revision="v1")
    (tmp_path / "remocate.json").write_text(json.dumps(settings))
    oauth.run(client, tmp_path, "remocate")
    assert target.read_text() == "temporary"
