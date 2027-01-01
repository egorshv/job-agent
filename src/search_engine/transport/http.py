"""Single-origin, bounded read-only HTTP. URLs, payloads and credentials never enter faults."""

import json
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from ipaddress import ip_address
from urllib.request import getproxies, proxy_bypass
from uuid import UUID, uuid4

import httpx

from search_engine.ports import Clock, Policy, Route

_ORIGINS = {
    ("ROK", "REST"): "remoteok.com",
    ("P02", "REST"): "api.hirify.me",
    ("TG", "HTML"): "t.me",
    ("P14", "XML"): "remote-job.ru",
    ("P03", "EMAIL"): "gmail.googleapis.com",
    ("P04", "HTML"): "geekjob.ru",
    ("P13", "EMAIL"): "gmail.googleapis.com",
    ("P13", "HTML"): "www.remocate.app",
    ("P12", "REST"): "himalayas.app",
    ("P16", "REST"): "boards-api.greenhouse.io",
    ("P17", "REST"): "api.lever.co",
    ("P18", "REST"): "api.ashbyhq.com",
}

_SLUG = rb"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}"
_BOARD_PATHS = {
    "P16": rb"/v1/boards/" + _SLUG + rb"/jobs",
    "P17": rb"/v0/postings/" + _SLUG + rb"\?mode=json&skip=(?:0|100|200)&limit=100",
    "P18": rb"/posting-api/job-board/" + _SLUG,
}


class Fault(Exception):
    def __init__(self, code: str, status: int | None = None, retry_after: float | None = None):
        self.retry_after = retry_after
        self.code = code
        self.status = status
        super().__init__(code)


_TRANSIENT = {"NETWORK_ERROR", "TIMEOUT", "TRUNCATED", "UNAVAILABLE"}


def _delay(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    if value.isascii() and value.isdecimal() and len(value) <= 12:
        return float(value)
    try:
        return max(0, (parsedate_to_datetime(value) - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


class Cursors:
    """An opaque cursor may occur only once in a traversal."""

    def __init__(self):
        self._used: set[str] = set()

    def advance(self, value: str) -> str:
        if not isinstance(value, str) or not value or len(value) > 8192:
            raise Fault("INVALID_CURSOR")
        if value in self._used:
            raise Fault("CURSOR_CYCLE")
        self._used.add(value)
        return value


class Failover:
    """Per approved pair and account. Both operations must use the gated transport."""

    def __init__(self, approved: Callable[[], bool]):
        self.approved = approved
        self.on_reserve = False
        self.events: list[str] = []

    def run[T](
        self, primary: Callable[[], T], reserve: Callable[[], T], *, reconciled: bool = False
    ) -> T:
        if not self.on_reserve or reconciled:
            try:
                result = primary()
            except Fault as error:
                if error.code not in _TRANSIENT or error.retry_after or not self.approved():
                    raise
                self.events.append("FALLBACK:" + error.code)
                self.on_reserve = True
            else:
                if self.on_reserve:
                    self.events.append("PRIMARY_RECOVERED")
                    self.on_reserve = False
                return result
        if not self.approved():
            raise Fault("RESERVE_BLOCKED")
        return reserve()


@dataclass(frozen=True)
class Reply:
    status: int
    content: bytes = field(repr=False)
    etag: str | None = field(default=None, repr=False)

    def _decode(self):
        try:
            return json.loads(self.content)
        except (ValueError, RecursionError):
            raise Fault("INVALID_JSON") from None

    def json(self) -> dict:
        value = self._decode()
        if not isinstance(value, dict):
            raise Fault("INVALID_JSON")
        return value

    def json_array(self) -> list:
        value = self._decode()
        if not isinstance(value, list):
            raise Fault("INVALID_JSON")
        return value


def _resolve(host: str) -> str:
    addresses = [
        ip_address(r[4][0]) for r in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise Fault("HOST_BLOCKED")
    return str(addresses[0])


class Http:
    """Use one instance per route/account. A trusted HTTPS proxy resolves origins itself."""

    def __init__(
        self,
        owner: str,
        route: Route,
        policy: Policy,
        clock: Clock,
        reserve: Callable[[int], bool],
        *,
        transport: httpx.MockTransport | None = None,
        max_bytes: int = 8 * 1024 * 1024,
        sleep: Callable[[float], None] = time.sleep,
        deadline: float = 20.0,
        retries: int = 2,
        total_seconds: float | None = None,
    ):
        self.owner, self.route, self.policy, self.clock = owner, route, policy, clock
        self._stop = time.monotonic() + total_seconds if total_seconds is not None else None
        self.reserve, self.max_bytes = reserve, max_bytes
        self._sleep, self.deadline, self.retries = sleep, deadline, retries
        self.attempts: list[UUID] = []
        self.host = _ORIGINS.get((route.provider_id, route.channel))
        if not self.host or max_bytes < 1 or deadline <= 0 or not 0 <= retries <= 2:
            raise Fault("INVALID_CONFIG")
        self._direct = False
        if getattr(policy, "synthetic_only", False) and not isinstance(
            transport, httpx.MockTransport
        ):
            raise Fault("SYNTHETIC_ONLY")
        if transport is None:
            proxies = getproxies()
            proxy = None if proxy_bypass(self.host) else proxies.get("https") or proxies.get("all")
            self._direct = proxy is None
            transport = httpx.HTTPTransport(
                proxy=proxy,
                verify=ssl.create_default_context(),
                retries=0,
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            )
        self._transport = transport

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._transport.close()

    def authorize(self, fields: frozenset[str] = frozenset()) -> datetime | None:
        deadlines = []
        for operation in ("fetch", "process", "store", "search"):
            decision = self.policy.check(
                self.owner, self.route, operation, self.clock(), fields=fields
            )
            if not decision.allowed:
                raise Fault("POLICY_BLOCKED")
            if decision.valid_until:
                deadlines.append(decision.valid_until)
        return min(deadlines, default=None)

    def get(
        self,
        url: str,
        *,
        token: str | None = None,
        units: int = 1,
        accepted: tuple[int, ...] = (200,),
        etag: str | None = None,
        params: dict | None = None,
    ) -> Reply:
        try:
            target = httpx.URL(url, params=params) if params is not None else httpx.URL(url)
        except (ValueError, httpx.InvalidURL):
            raise Fault("INVALID_URL") from None
        if (
            target.scheme != "https"
            or target.host != self.host
            or target.port is not None
            or target.userinfo
            or target.fragment
        ):
            raise Fault("HOST_BLOCKED")
        if units < 1:
            raise Fault("INVALID_BUDGET")
        board_path = _BOARD_PATHS.get(self.route.provider_id)
        if board_path and (
            token is not None or etag is not None or not re.fullmatch(board_path, target.raw_path)
        ):
            raise Fault("INVALID_URL")
        if self.host == "geekjob.ru" and (
            token is not None or not re.fullmatch(rb"/vacancies(?:\?page=[2-5])?", target.raw_path)
        ):
            raise Fault("INVALID_URL")
        if self.host == "api.hirify.me" and (
            not token
            or target.path
            not in {"/api/agent/me", "/api/agent/filters/guide", "/api/agent/vacancies"}
            or (target.path == "/api/agent/vacancies" and not target.params.get("sources"))
        ):
            raise Fault("INVALID_URL")
        if self.host == "www.remocate.app" and (
            token is not None
            or not re.fullmatch(
                rb"/job-categories/[a-z0-9][a-z0-9-]{0,63}(?:\?page=[1-9][0-9]{0,3})?",
                target.raw_path,
            )
        ):
            raise Fault("INVALID_URL")
        if self.host == "t.me" and (
            token is not None
            or not re.fullmatch(
                rb"/s/[a-z][a-z0-9_]{4,31}(?:\?before=[1-9][0-9]{0,18})?", target.raw_path
            )
        ):
            raise Fault("INVALID_URL")
        headers = {"Host": self.host, "Accept-Encoding": "identity"}
        if self.host == "remoteok.com":
            if token is not None or target.raw_path != b"/api" or etag is not None:
                raise Fault("INVALID_URL")
            headers["User-Agent"] = "job-search-engine/0.1 (local job search)"
            headers["Accept"] = "application/json"
        if token is not None:
            if not token or not token.isascii() or not token.isprintable() or " " in token:
                raise Fault("INVALID_CREDENTIAL")
            headers["Authorization"] = "Bearer " + token
        if etag:
            if not etag.isascii() or not etag.isprintable() or len(etag) > 512:
                raise Fault("INVALID_ETAG")
            headers["If-None-Match"] = etag
        stop = time.monotonic() + self.deadline
        if self._stop is not None:
            stop = min(stop, self._stop)
        # Board requests require a fresh operator approval check before each GET.
        retries = 0 if board_path else self.retries
        for attempt in range(retries + 1):
            try:
                return self._attempt(target, headers, units, accepted, stop)
            except Fault as exc:
                if self.host == "api.hirify.me" and exc.status == 429:
                    raise
                if attempt == retries or exc.code not in _TRANSIENT | {"RATE_LIMITED"}:
                    raise
                wait = exc.retry_after if exc.retry_after is not None else 0.5 * 2**attempt
                if time.monotonic() + wait >= stop:
                    raise
                self._sleep(wait)
        raise AssertionError("missing retry outcome")

    def _attempt(self, target, headers, units, accepted, stop):
        self.authorize()
        if time.monotonic() >= stop:
            raise Fault("TIMEOUT")
        if not self.reserve(units):
            raise Fault("BUDGET_EXHAUSTED")
        try:
            if self._direct:
                target = target.copy_with(host=_resolve(self.host))
            remaining = stop - time.monotonic()
            if remaining <= 0:
                raise Fault("TIMEOUT")
            request = httpx.Request(
                "GET",
                target,
                headers=headers,
                extensions={
                    "timeout": httpx.Timeout(
                        min(15, remaining), connect=min(3, remaining)
                    ).as_dict(),
                    "sni_hostname": self.host,
                },
            )
            self.authorize()
            self.attempts.append(uuid4())
            response = self._transport.handle_request(request)
            try:
                # Board failures carry a denial or backoff in the status and headers.
                # Preserve these across session expiry without consuming the body.
                if self.route.provider_id not in _BOARD_PATHS or response.status_code == 200:
                    self.authorize()
                result = self._read(response, accepted, stop)
                self.authorize()
                return result
            finally:
                response.close()
        except httpx.TimeoutException:
            raise Fault("TIMEOUT") from None
        except httpx.RemoteProtocolError:
            raise Fault("TRUNCATED") from None
        except (httpx.HTTPError, OSError):
            raise Fault("NETWORK_ERROR") from None

    def _read(self, response: httpx.Response, accepted: tuple[int, ...], stop: float) -> Reply:
        status = response.status_code
        if 300 <= status < 400 and status != 304:
            raise Fault("REDIRECT_BLOCKED", status)
        after = _delay(response.headers.get("retry-after"), self.clock())
        if status == 429:
            if self.host == "api.hirify.me" and after is None:
                try:
                    error = Reply(status, self._body(response, stop)).json()["error"]
                    seconds = error.get("retry_after")
                    if type(seconds) is int and seconds > 0:
                        after = seconds
                    else:
                        reset = datetime.fromisoformat(error["quota"]["reset_at"])
                        after = max(0, (reset - self.clock()).total_seconds())
                except (AttributeError, KeyError, TypeError, ValueError, Fault):
                    pass
            raise Fault("RATE_LIMITED", status, after)
        if status == 403 and self.route.channel == "EMAIL":
            # Gmail distinguishes account throttling from an insufficient scope.
            try:
                data = Reply(status, self._body(response, stop)).json()
                reasons = {e["reason"] for e in data["error"]["errors"]}
            except (KeyError, TypeError, Fault):
                reasons = set()
            if reasons and reasons <= {"userRateLimitExceeded", "rateLimitExceeded"}:
                raise Fault("RATE_LIMITED", status, after)
        if status in (401, 403):
            raise Fault("ACCESS_DENIED", status)
        if 500 <= status < 600:
            raise Fault("UNAVAILABLE", status, after)
        if status not in accepted:
            raise Fault("HTTP_ERROR", status)
        if status != 200:
            return Reply(status, b"")
        return Reply(status, self._body(response, stop), response.headers.get("etag"))

    def _body(self, response: httpx.Response, stop: float) -> bytes:
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise Fault("ENCODING_BLOCKED")
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        expected = {
            "XML": ("application/xml", "text/xml"),
            "HTML": ("text/html",),
        }.get(self.route.channel, ("application/json",))
        if mime not in expected:
            raise Fault("INVALID_CONTENT_TYPE")
        raw = bytearray()
        length = response.headers.get("content-length")
        if length is not None:
            if not length.isascii() or not length.isdigit() or len(length) > 15:
                raise Fault("INVALID_LENGTH")
            if int(length) > self.max_bytes:
                raise Fault("BODY_LIMIT")
        for chunk in response.stream:
            if time.monotonic() >= stop:
                raise Fault("TIMEOUT")
            if len(raw) + len(chunk) > self.max_bytes:
                raise Fault("BODY_LIMIT")
            raw.extend(chunk)
        if length is not None and int(length) != len(raw):
            raise Fault("TRUNCATED")
        return bytes(raw)
