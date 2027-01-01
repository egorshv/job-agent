"""Run an authorized Live search through the local stand, never a provider directly."""

import asyncio
from collections.abc import Callable
from uuid import UUID

import httpx


class LiveError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def _request(client, authorize, method, path, **kwargs):
    authorize()
    response = await client.request(method, path, **kwargs)
    if response.status_code in (401, 403, 409, 410):
        raise LiveError("LIVE_DENIED")
    if response.status_code != (202 if method == "POST" else 200):
        raise LiveError("LIVE_UNAVAILABLE")
    data = response.json()
    if not isinstance(data, dict):
        raise LiveError("LIVE_UNAVAILABLE")
    return data


def _finished(data, run_id, sources, channel):
    actual = [data.get("source")] if len(sources) == 1 else data.get("sources")
    if data.get("mode") != "live" or data.get("id") != run_id or actual != sources:
        raise LiveError("LIVE_UNAVAILABLE")
    if sources == ["P13"] and data.get("channel") != channel:
        raise LiveError("LIVE_DENIED")
    status = data.get("status")
    if status == "BLOCKED":
        raise LiveError("LIVE_DENIED")
    if status in ("FAILED", "CANCELLED"):
        raise LiveError("LIVE_FAILED")
    if status in ("QUEUED", "PLANNING", "WAITING", "MATCHING", "FINALIZING"):
        return False
    if status not in ("COMPLETED", "PARTIAL") or not isinstance(data.get("items"), list):
        raise LiveError("LIVE_UNAVAILABLE")
    return True


async def _run(client, payload, authorize, channel):
    sources = list(payload["sources"])
    body = dict(payload, public_read="P12" in sources, private_read=bool(set(sources) - {"P12"}))
    if "P13" in sources:
        if channel not in ("HTML", "EMAIL"):
            raise LiveError("LIVE_DENIED")
        settings = await _request(client, authorize, "GET", "/api/settings")
        profile = settings["live"]["P13"]
        if (
            not isinstance(profile, dict)
            or profile.get("issue")
            or profile.get("channel") != channel
        ):
            raise LiveError("LIVE_DENIED")

    queued = await _request(client, authorize, "POST", "/api/live/runs", json=body)
    run_id = queued.get("id")
    if (
        queued.get("status") != "QUEUED"
        or not isinstance(run_id, str)
        or str(UUID(run_id)) != run_id
    ):
        raise LiveError("LIVE_UNAVAILABLE")

    # Rebuild the route from the UUID and the authorized selection. Never follow a returned path.
    path = f"/api/live/runs/{run_id}"
    while True:
        data = await _request(client, authorize, "GET", path, params={"source": sources})
        if _finished(data, run_id, sources, channel):
            break
        await asyncio.sleep(0.35)

    # The combined view omits the Remocate channel. Check it against the same run.
    if (
        len(sources) > 1
        and "P13" in sources
        and any("P13" in item["sources"] for item in data["items"])
    ):
        part = await _request(client, authorize, "GET", path, params={"source": "P13"})
        if not _finished(part, run_id, ["P13"], channel):
            raise LiveError("LIVE_UNAVAILABLE")
    return data


async def search_live(
    payload: dict, *, port: int, authorize: Callable[[], None], channel: str | None = None
) -> dict:
    """Submit once. Recheck access before every request and before releasing the response."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise LiveError("LIVE_UNAVAILABLE")
    try:
        async with (
            asyncio.timeout(50),
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}",
                headers={"X-Search-Stand": "1"},
                trust_env=False,
                follow_redirects=False,
                timeout=8,
            ) as client,
        ):
            data = await _run(client, payload, authorize, channel)
        authorize()
        return data
    except (TimeoutError, httpx.TimeoutException):
        raise LiveError("LIVE_TIMEOUT") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, KeyError, RecursionError):
        raise LiveError("LIVE_UNAVAILABLE") from None
