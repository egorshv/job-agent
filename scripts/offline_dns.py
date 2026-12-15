"""An offline DNS record for the upstream Levels test whose fetcher is already mocked."""

import socket

import pytest


@pytest.fixture(autouse=True)
def fixture_dns(request, monkeypatch):
    if request.path.name != "test_levels_jobs.py":
        return
    lookup = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        # Feed a public IP literal through the real URL validator. pytest-socket still
        # denies all non-loopback connections, including to this example.com address.
        if host == "www.levels.fyi":
            host = "93.184.216.34"
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
