"""Only the synthetic loopback receiver can be used by the demo clients."""

import httpx


class DemoTransport(httpx.HTTPTransport):
    def __init__(self, base_url: str):
        origin = httpx.URL(base_url)
        if (
            origin.scheme != "http"
            or origin.host != "127.0.0.1"
            or not origin.port
            or origin.userinfo
        ):
            raise ValueError("Expected an explicit loopback lab port")
        self.port = origin.port
        super().__init__(trust_env=False, retries=0)

    def allowed(self, url: httpx.URL):
        return (
            url.scheme == "http"
            and url.host == "127.0.0.1"
            and url.port == self.port
            and not url.userinfo
        )

    def handle_request(self, request):
        if not self.allowed(request.url):
            raise PermissionError("Request outside the demo lab")
        return super().handle_request(request)

    def guard_route(self, route):
        if not self.allowed(httpx.URL(route.request.url)):
            return route.abort("blockedbyclient")
        return route.continue_()
