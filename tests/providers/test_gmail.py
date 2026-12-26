import base64
from datetime import UTC, datetime

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.transport.http import Fault, Http
from search_engine.transport.mail import Gmail

NOW = datetime(2026, 12, 26, tzinfo=UTC)
ROUTE = Route(provider_id="P03", channel="EMAIL", policy_revision="test")
SENDER = "alerts@example.invalid"
LABEL = {"labels": [{"name": "jobs/hh", "id": "Label_test"}]}
LABELS = ["Label_test", "Label_other"]


def message(key, sender=SENDER, labels=LABELS):
    def part(mime, contents):
        return {"mimeType": mime, "body": {"data": base64.urlsafe_b64encode(contents).decode()}}

    return {
        "id": key,
        "labelIds": labels,
        "payload": {
            "headers": [{"name": "From", "value": sender}],
            "mimeType": "multipart/alternative",
            "parts": [
                part("text/plain", b"not selected"),
                part("text/html", b"one;two"),
                {"filename": "never.html", **part("text/html", b"unexpected attachment")},
            ],
        },
    }


def simulate(responses, *, decode=None, **params):
    calls = []
    units = []

    def mock(request):
        assert request.url.host == "gmail.googleapis.com"
        assert request.method == "GET"
        assert request.headers["authorization"] == "Bearer fake-token"
        calls.append(request.url)
        item = responses.pop(0)
        return httpx.Response(item) if isinstance(item, int) else httpx.Response(200, json=item)

    with Http(
        "test",
        ROUTE,
        Policy.synthetic("test", [ROUTE], NOW),
        lambda: NOW,
        lambda u: units.append(u) is None,
        transport=httpx.MockTransport(mock),
    ) as client:
        mail = Gmail(
            client,
            token="fake-token",
            sender=SENDER,
            label="jobs/hh",
            profile_units=4,
            label_units=3,
        )
        result = mail.sync(decode or (lambda mime, text: tuple(text.split(";"))), **params)
    assert not responses
    return result, calls, units


def test_history_recovery_late_labels_and_metadata_before_content():
    pages = [
        LABEL,
        404,
        {"historyId": "5"},
        {"messages": [{"id": "A"}, {"id": "B"}], "nextPageToken": "next"},
        {"messages": [{"id": "D"}]},
        {
            "history": [
                {
                    "labelsAdded": [{"message": {"id": "C"}, "labelIds": LABELS}],
                    "messagesAdded": [{"message": {"id": "A", "labelIds": LABELS}}],
                }
            ],
            "historyId": "20",
        },
        message("A"),
        message("A"),
        message("B", sender="ignore@example.invalid"),
        message("C"),
        message("C", labels=["Label_other"]),
    ]
    result, calls, units = simulate(pages, history_id="old", seen={"D"})
    assert result.history_id == "20" and result.recovered
    assert result.deliveries == (("A", ("one", "two")),)
    assert calls[3].params.get_list("labelIds") == ["Label_test"]
    assert calls[4].params["pageToken"] == "next"
    assert calls[5].params["startHistoryId"] == "5"
    assert units == [3, 2, 4, 5, 5, 2, 20, 60, 20, 20, 60]
    assert "one" not in repr(result)


def test_link_only_and_template_drift_never_read_external_urls():
    def responses():
        return [
            LABEL,
            {
                "history": [{"labelsAdded": [{"message": {"id": "A"}, "labelIds": LABELS}]}],
                "historyId": "new",
            },
            message("A"),
            message("A"),
        ]

    result, calls, _ = simulate(responses(), history_id="old", decode=lambda *_: "LINK_ONLY")
    assert result.deliveries == (("A", "LINK_ONLY"),)
    assert len(calls) == 4

    def drift(_, contents):
        raise ValueError(contents)

    with pytest.raises(Fault, match="TEMPLATE_DRIFT") as err:
        simulate(responses(), history_id="old", decode=drift)
    assert "one" not in str(err.value)


def test_missing_label_and_loop_hold_checkpoint():
    with pytest.raises(Fault, match="LABEL_UNAVAILABLE"):
        simulate([{"labels": []}])
    with pytest.raises(Fault, match="CURSOR_CYCLE"):
        simulate([LABEL, {"nextPageToken": "X"}, {"nextPageToken": "X"}], history_id="old")
