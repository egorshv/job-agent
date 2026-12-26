"""Gmail read-only transport. No attachment access, HTML rendering, or URL fetching."""

import base64
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from email.message import EmailMessage

from .http import Fault, Http

_BASE = "https://gmail.googleapis.com/gmail/v1/users/me/"


def _items(obj, key):
    rows = obj.get(key, [])
    if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
        raise Fault("MAIL_SCHEMA")
    return rows


def _identifier(obj, key="id"):
    value = obj.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        raise Fault("MAIL_SCHEMA")
    return value


def _header(part, name):
    values = [h.get("value") for h in _items(part, "headers") if str(h.get("name")).lower() == name]
    return values[0] if len(values) == 1 and isinstance(values[0], str) else ""


def _allowed(message, label, sender):
    labels = message.get("labelIds")
    if (
        not isinstance(labels, list)
        or label not in labels
        or {"SPAM", "TRASH"}.intersection(labels)
    ):
        return False
    try:
        headers = EmailMessage()
        headers["From"] = _header(message["payload"], "from")
        source = headers["From"]
        return (
            not source.defects
            and len(source.addresses) == 1
            and source.addresses[0].addr_spec.casefold() == sender.casefold()
        )
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        return False


def _body(part, depth=0):
    if depth > 16:
        raise Fault("MIME_DEPTH")
    if part.get("filename") or _header(part, "content-disposition").lower().startswith(
        "attachment"
    ):
        return
    mime = part.get("mimeType")
    if mime in ("multipart/alternative", "multipart/mixed", "multipart/related"):
        for child in _items(part, "parts"):
            yield from _body(child, depth + 1)
    elif mime in ("text/plain", "text/html"):
        body = part.get("body")
        if not isinstance(body, dict) or body.get("attachmentId"):
            return
        data = body.get("data")
        if isinstance(data, str) and data:
            try:
                yield (
                    mime,
                    base64.b64decode(
                        data + "=" * (-len(data) % 4), altchars=b"-_", validate=True
                    ).decode(),
                )
            except ValueError:
                raise Fault("MIME_ENCODING") from None


@dataclass(frozen=True)
class MailBatch[T]:
    history_id: str = field(repr=False)
    deliveries: tuple[tuple[str, T], ...] = field(repr=False)
    recovered: bool = False


class Gmail:
    def __init__(
        self,
        http: Http,
        *,
        token: str,
        label: str,
        sender: str,
        profile_units: int,
        label_units: int,
        max_pages: int = 10,
    ):
        if (http.route.provider_id, http.route.channel) != ("P03", "EMAIL"):
            raise Fault("WRONG_ROUTE")
        if (
            not token
            or not sender
            or label != "jobs/hh"
            or min(profile_units, label_units, max_pages) < 1
        ):
            raise Fault("INVALID_CONFIG")
        self.http, self._token, self.label, self.sender = http, token, label, sender
        self.profile_units, self.label_units, self.max_pages = profile_units, label_units, max_pages

    def _read(self, path, units, **params):
        return self.http.get(_BASE + path, params=params, units=units, token=self._token).json()

    def _pages(self, path, units, **params):
        seen = set()
        for _ in range(self.max_pages):
            page = self._read(path, units, **params)
            yield page
            if "nextPageToken" not in page:
                return
            token = page["nextPageToken"]
            if not isinstance(token, str) or not token or token in seen:
                raise Fault("CURSOR_CYCLE")
            seen.add(token)
            params["pageToken"] = token
        raise Fault("PAGE_LIMIT")

    def _changes(self, start, label, ids):
        for page in self._pages("history", 2, startHistoryId=start, labelId=label):
            for record in _items(page, "history"):
                for key in ("messagesAdded", "labelsAdded"):
                    for change in _items(record, key):
                        message = change.get("message")
                        if not isinstance(message, dict):
                            raise Fault("MAIL_SCHEMA")
                        # messagesAdded may contain an ID only. History was scoped to
                        # this label, but metadata must still pass before full retrieval.
                        if key == "messagesAdded" or label in change.get("labelIds", []):
                            ids.add(_identifier(message))
            # A label removal or message deletion is never evidence of job closure.
        return _identifier(page, "historyId")

    def sync[T](
        self,
        decode: Callable[[str, str], T],
        *,
        history_id: str | None = None,
        seen: Iterable[str] = (),
    ) -> MailBatch[T]:
        labels = self._read("labels", self.label_units, fields="labels(id,name)")
        match = [row for row in _items(labels, "labels") if row.get("name") == self.label]
        if len(match) != 1:
            raise Fault("LABEL_UNAVAILABLE")
        label = _identifier(match[0])
        ids = set()
        recovered = False
        if history_id:
            try:
                cursor = self._changes(history_id, label, ids)
            except Fault as exc:
                if exc.status != 404:
                    raise
                history_id = None
                ids.clear()
                recovered = True
        if not history_id:
            start = _identifier(
                self._read("profile", self.profile_units, fields="historyId"), "historyId"
            )
            for page in self._pages(
                "messages", 5, labelIds=label, fields="messages(id),nextPageToken"
            ):
                ids.update(_identifier(row) for row in _items(page, "messages"))
            cursor = self._changes(start, label, ids)
        deliveries = []
        for msg_id in sorted(ids.difference(seen)):
            path = "messages/" + msg_id
            try:
                meta = self._read(path, 20, format="metadata", metadataHeaders="From")
                if _identifier(meta) != msg_id or not _allowed(meta, label, self.sender):
                    continue
                full = self._read(path, 60, format="full")
            except Fault as exc:
                if exc.status == 404:
                    continue
                raise
            if _identifier(full) != msg_id or not _allowed(full, label, self.sender):
                continue
            body = dict(_body(full["payload"]))
            mime = "text/html" if "text/html" in body else "text/plain"
            if mime not in body:
                raise Fault("TEMPLATE_DRIFT")
            self.http.authorize()
            try:
                result = decode(mime, body[mime])
            except (ValueError, KeyError, TypeError):
                raise Fault("TEMPLATE_DRIFT") from None
            deliveries.append((msg_id, result))
        self.http.authorize()
        return MailBatch(cursor, tuple(deliveries), recovered)
