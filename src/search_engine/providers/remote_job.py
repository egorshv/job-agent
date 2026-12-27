"""P14 download infrastructure. The caller supplies the X14-specific mapper."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

from search_engine.transport.http import Fault, Http
from search_engine.transport.xml import events


@dataclass(frozen=True)
class Generation[T]:
    data: T = field(repr=False)
    etag: str | None = field(repr=False)


def download[T](
    http: Http,
    feed_url: str,
    decode: Callable[[Iterator[tuple[str, Element]]], T],
    *,
    etag: str | None = None,
) -> Generation[T] | None:
    """Map in memory only. Commit the returned generation and validator atomically."""
    if (http.route.provider_id, http.route.channel) != ("P14", "XML"):
        raise Fault("WRONG_ROUTE")
    reply = http.get(feed_url, etag=etag, accepted=(200, 304) if etag else (200,))
    if reply.status == 304:
        return None  # unchanged file, never fresh evidence of an open vacancy
    stream = events(reply.content)
    mapped = decode(stream)
    if next(stream, None) is not None:
        raise Fault("INCOMPLETE_PARSE")
    http.authorize()
    return Generation(mapped, reply.etag)
