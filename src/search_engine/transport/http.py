"""Single-origin, bounded read-only HTTP. URLs, payloads and credentials never enter faults."""

import json
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from ipaddress import ip_address
from urllib.request import getproxies, proxy_bypass

import httpx

from search_engine.ports import Clock, Policy, Route

_ORIGINS = {
    ("P14", "XML"): "remote-job.ru",
    ("P03", "EMAIL"): "gmail.googleapis.com",
    ("P12", "REST"): "himalayas.app",
}


class Fault(Exception):
    def __init__(self, code: str, status: int | None = None):
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True)
class Reply:
    status: int
    content: bytes = field(repr=False)
    etag: str | None = field(default=None, repr=False)

    def json(self) -> dict:
        try:
            value = json.loads(self.content)
        except (ValueError, RecursionError):
            raise Fault("INVALID_JSON") from None
        if not isinstance(value, dict):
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
    ):
        self.owner, self.route, self.policy, self.clock = owner, route, policy, clock
        self.reserve, self.max_bytes = reserve, max_bytes
        self.host = _ORIGINS.get((route.provider_id, route.channel))
        if not self.host or max_bytes < 1:
            raise Fault("INVALID_CONFIG")
        self._direct = False
        if transport is None:
            if getattr(policy, "synthetic_only", False):
                raise Fault("SYNTHETIC_ONLY")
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

    def authorize(self, fields: frozenset[str] = frozenset()):
        for operation in ("fetch", "process", "store", "search"):
            decision = self.policy.check(
                self.owner, self.route, operation, self.clock(), fields=fields
            )
            if not decision.allowed:
                raise Fault("POLICY_BLOCKED")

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
        headers = {"Host": self.host, "Accept-Encoding": "identity"}
        if token is not None:
            if not token or not token.isascii() or not token.isprintable() or " " in token:
                raise Fault("INVALID_CREDENTIAL")
            headers["Authorization"] = "Bearer " + token
        if etag:
            if not etag.isascii() or not etag.isprintable() or len(etag) > 512:
                raise Fault("INVALID_ETAG")
            headers["If-None-Match"] = etag
        self.authorize()
        if not self.reserve(units):
            raise Fault("BUDGET_EXHAUSTED")
        try:
            if self._direct:
                target = target.copy_with(host=_resolve(self.host))
            request = httpx.Request(
                "GET",
                target,
                headers=headers,
                extensions={
                    "timeout": httpx.Timeout(15, connect=3).as_dict(),
                    "sni_hostname": self.host,
                },
            )
            self.authorize()
            response = self._transport.handle_request(request)
            try:
                self.authorize()
                return self._read(response, accepted)
            finally:
                response.close()
        except (httpx.HTTPError, OSError):
            raise Fault("NETWORK_ERROR") from None

    def _read(self, response: httpx.Response, accepted: tuple[int, ...]) -> Reply:
        status = response.status_code
        if 300 <= status < 400 and status != 304:
            raise Fault("REDIRECT_BLOCKED", status)
        if status not in accepted:
            raise Fault("HTTP_ERROR", status)
        if status != 200:
            return Reply(status, b"")
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise Fault("ENCODING_BLOCKED")
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        expected = (
            ("application/xml", "text/xml")
            if self.route.channel == "XML"
            else ("application/json",)
        )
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
            if len(raw) + len(chunk) > self.max_bytes:
                raise Fault("BODY_LIMIT")
            raw.extend(chunk)
        if length is not None and int(length) != len(raw):
            raise Fault("TRUNCATED")
        return Reply(status, bytes(raw), response.headers.get("etag"))
