"""Pure search over one authorized, immutable corpus."""

from search_engine.domain.title import normalize

from .matching import evaluate


class Engine:
    normalize = staticmethod(normalize)
    evaluate = staticmethod(evaluate)
