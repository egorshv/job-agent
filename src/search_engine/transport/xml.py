"""Bounded XML event stream. No schema inference or publication side effects."""

from collections.abc import Iterator
from io import BytesIO
from xml.etree.ElementTree import Element, ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse

from .http import Fault


def events(content: bytes, *, max_depth=64, max_nodes=100_000) -> Iterator[tuple[str, Element]]:
    depth = count = 0
    try:
        for event, node in iterparse(
            BytesIO(content),
            events=("start", "end"),
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        ):
            if event == "start":
                count += 1
                depth += 1
                if depth > max_depth or count > max_nodes:
                    raise Fault("XML_LIMIT")
                if node.tag.startswith("{http://www.w3.org/2001/XInclude}"):
                    raise Fault("XINCLUDE_BLOCKED")
            else:
                depth -= 1
            yield event, node
            if event == "end":
                node.clear()
    except (DefusedXmlException, ParseError, LookupError, ValueError):
        raise Fault("INVALID_XML") from None
