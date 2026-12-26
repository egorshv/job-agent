"""No claim about the provider's schema. The document grammar is test-only."""

from datetime import UTC, datetime

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.providers.remote_job import download
from search_engine.transport.http import Fault, Http
from search_engine.transport.xml import events

NOW = datetime(2026, 12, 26, tzinfo=UTC)
ROUTE = Route(provider_id="P14", channel="XML", policy_revision="test")
URL = "https://remote-job.ru/sample?private=fixture"


def decode(stream):
    return tuple(node.text for event, node in stream if event == "end" and node.tag == "item")


def client(handler, reserve=lambda _: True, policy=None, **kwargs):
    return Http(
        "fixture",
        ROUTE,
        policy or Policy.synthetic("fixture", [ROUTE], NOW),
        lambda: NOW,
        reserve,
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def xml(content, **headers):
    return httpx.Response(
        200, content=content, headers={"Content-Type": "application/xml", **headers}
    )


def test_update_is_staged_and_broken_file_does_not_advance_cursor():
    replies = iter(
        [
            xml(b"<sample><item>1</item></sample>", etag='"v1"'),
            xml(b"<sample><item>2</item>", etag='"v2"'),
            httpx.Response(304),
        ]
    )
    received = []

    def handler(request):
        assert request.method == "GET" and str(request.url) == URL
        received.append(request.headers.get("If-None-Match"))
        return next(replies)

    with client(handler) as reader:
        generation = download(reader, URL, decode)
        with pytest.raises(Fault, match="INVALID_XML"):
            generation = download(reader, URL, decode, etag=generation.etag)
        assert generation.data == ("1",) and generation.etag == '"v1"'
        assert download(reader, URL, decode, etag=generation.etag) is None
    assert received == [None, '"v1"', '"v1"']


@pytest.mark.parametrize(
    "payload",
    [
        b"<!DOCTYPE a><a/>",
        b'<!DOCTYPE a [<!ENTITY file SYSTEM "file:///ignored">]><a>&file;</a>',
        b'<a xmlns:x="http://www.w3.org/2001/XInclude"><x:include href="https://invalid.example"/></a>',
        b"<a>" * 65 + b"</a>" * 65,
        b"<a/><b/>",
    ],
)
def test_untrusted_xml_rejected(payload):
    with pytest.raises(Fault):
        tuple(events(payload))


@pytest.mark.parametrize(
    "url",
    [
        "http://remote-job.ru/sample",
        "https://remote-job.ru.attacker.example/",
        "https://name@remote-job.ru/sample",
        "https://127.0.0.1/",
        "https://remote-job.ru:444/",
    ],
)
def test_host_pinned_before_io(url):
    with (
        client(lambda _: pytest.fail("unexpected network call")) as reader,
        pytest.raises(Fault, match="HOST_BLOCKED"),
    ):
        download(reader, url, decode)


def test_no_io_if_blocked_or_budget_denied():
    def blocked(_):
        pytest.fail("unexpected network call")

    with client(blocked, blocked, Policy()) as reader, pytest.raises(Fault, match="POLICY_BLOCKED"):
        download(reader, URL, decode)
    with client(blocked, lambda _: False) as reader, pytest.raises(Fault, match="BUDGET_EXHAUSTED"):
        download(reader, URL, decode)


def test_revocation_between_reservation_and_fetch():
    policy = Policy.synthetic("fixture", [ROUTE], NOW)

    def reserve(_):
        policy.revoke("fixture", ROUTE, "fetch")
        return True

    with (
        client(lambda _: pytest.fail("unexpected network call"), reserve, policy) as reader,
        pytest.raises(Fault, match="POLICY_BLOCKED"),
    ):
        download(reader, URL, decode)


def test_no_redirect_or_buffer_overflow():
    for response, reason in (
        (httpx.Response(302, headers={"location": "https://other.invalid/"}), "REDIRECT_BLOCKED"),
        (xml(b"<a/>"), "BODY_LIMIT"),
        (
            httpx.Response(200, stream=httpx.ByteStream(b""), headers={"Content-Encoding": "gzip"}),
            "ENCODING_BLOCKED",
        ),
    ):
        with client(lambda _, reply=response: reply, max_bytes=3) as reader:
            with pytest.raises(Fault, match=reason) as exc:
                download(reader, URL, decode)
            assert "private" not in str(exc.value)
