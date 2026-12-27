"""title-v1. One tokenizer for query validation and publication matching."""

import unicodedata as ud
from dataclasses import dataclass
from typing import Literal

from search_engine.ports import InvalidQuery, Query
from search_engine.ports.schema import REQUEST

VERSION = "title-v1"
UNICODE_VERSION = ud.unidata_version


def normalize_title(value: str, path: str = "job_title") -> str:
    """Canonical representation has single spaces between complete tokens."""
    folded = ud.normalize("NFKC", ud.normalize("NFKC", value).casefold())
    tokens = []
    word = []
    suffix = False
    for i, char in enumerate(folded):
        category = ud.category(char)
        if category in {"Cc", "Cf", "Cs"} and char not in "\t\n\v\f\r\x85":
            raise InvalidQuery("INVALID_TERM", path)
        if suffix and char not in "+#":
            tokens.append("".join(word))
            word.clear()
            suffix = False

        if char.isalnum() or (word and category.startswith("M")):
            word.append(char)
        elif word and char in "+#":
            word.append(char)
            suffix = True
        elif (
            char == "."
            and (not i or folded[i - 1] != ".")  # NFKC expands an ellipsis to three dots
            and i + 1 < len(folded)
            and (folded[i + 1].isalpha() or (word and folded[i + 1].isalnum()))
        ):
            word.append(char)
        elif word:
            tokens.append("".join(word))
            word.clear()
    if word:
        tokens.append("".join(word))
    if not tokens:
        raise InvalidQuery("INVALID_TERM", path)
    return " ".join(tokens)


def _terms(payload: dict, field: str):
    positions: dict[str, list[int]] = {}
    for i, value in enumerate(payload.get(field, [])):
        term = normalize_title(value, f"{field}.{i}")
        positions.setdefault(term, []).append(i)
    return tuple(positions), tuple(map(tuple, positions.values()))


def _hits(normalized: str, terms: tuple[str, ...]) -> tuple[str, ...]:
    # Surround each phrase and the complete text with the canonical token separator.
    padded = f" {normalized} "
    return tuple(term for term in terms if f" {term} " in padded)


def normalize(payload: dict) -> Query:
    """Validate before constructing a run. Error paths never echo field values."""
    error = next(REQUEST.iter_errors(payload), None)
    if error is not None:
        path = ".".join(map(str, error.absolute_path))
        if error.validator == "required":
            path = next(name for name in error.validator_value if name not in payload)
        # An unknown field name could contain confidential text. Report only the root.
        code = (
            "INVALID_TERM" if error.validator in {"pattern", "minLength"} else "INVALID_STRUCTURE"
        )
        raise InvalidQuery(code, path)
    return normalize_terms(payload)


def normalize_terms(payload: dict) -> Query:
    """Shared by the v1 and local stand adapters after their own structural checks."""
    include, title_indices = _terms(payload, "title_keywords")
    exclude, exclude_indices = _terms(payload, "exclude_keywords")
    shadowed = sum(bool(_hits(term, exclude)) for term in include)
    if shadowed == len(include):
        raise InvalidQuery("UNSATISFIABLE", "title_keywords")
    return Query(
        market=payload["market"],
        published_within_hours=payload.get("published_within_hours"),
        title_keywords=include,
        title_indices=title_indices,
        exclude_keywords=exclude,
        exclude_indices=exclude_indices,
        warnings=("SHADOWED_TERM",) if shadowed else (),
    )


@dataclass(frozen=True, slots=True)
class TitleMatch:
    normalized: str
    included: tuple[str, ...]
    excluded: tuple[str, ...]

    @property
    def reason(self) -> Literal["NO_INCLUDE", "EXCLUDED", "MATCH"]:
        if not self.included:
            return "NO_INCLUDE"
        return "EXCLUDED" if self.excluded else "MATCH"


def match_title(query: Query, title: str) -> TitleMatch:
    text = normalize_title(title)
    return TitleMatch(text, _hits(text, query.title_keywords), _hits(text, query.exclude_keywords))
