"""Private API. The caller supplies the service and its trusted identities."""


def create_app(service):
    from .http import build

    return build(service)
