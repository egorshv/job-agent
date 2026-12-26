import json
from pathlib import Path

import pytest

from search_engine.domain.title import match_title, normalize, normalize_title
from search_engine.ports import InvalidQuery

CASES = json.loads(
    (Path(__file__).parents[2] / "docs/job-search-engine/contracts/cases.json").read_text()
)


@pytest.mark.parametrize(("payload", "title", "expected"), CASES["title_cases"])
def test_title_specification(payload, title, expected):
    if expected in {"UNSATISFIABLE", "INVALID_TERM"}:
        with pytest.raises(InvalidQuery, match=expected):
            normalize(payload)
        return
    query = normalize(payload)
    result = match_title(query, title)
    assert result.reason == expected
    assert match_title(query, result.normalized) == result


@pytest.mark.parametrize("payload", CASES["invalid_structure"])
def test_invalid_structure(payload):
    with pytest.raises(InvalidQuery):
        normalize(payload)


@pytest.mark.parametrize(
    ("text", "normalized"),
    [
        ("  .NET / 3.12.0. (Node.Js)…C#_C++", ".net 3.12.0 node.js c# c++"),
        ("É e\u0301 智能\u3000开发", "é é 智能 开发"),
        ("Straße .12 .ＶＢ", "strasse 12 .vb"),
        ("C++17 / C#Developer", "c++ 17 c# developer"),
        ("qa\vML\x85dev", "qa ml dev"),
        ("C ГO язы́к", "c гo язы́к"),
        ("Лид\u2011разработчик", "лид разработчик"),
    ],
)
def test_canonical_representation(text, normalized):
    assert normalize_title(text) == normalized
    assert normalize_title(normalized) == normalized


@pytest.mark.parametrize(
    "bad", ["", "---", "  ", "wor\x00d", "wo\x1frd", "ai\u2066", "\ud800", "++"]
)
def test_each_term_must_be_valid(bad):
    with pytest.raises(InvalidQuery) as error:
        normalize({"market": "RU", "title_keywords": ["OK"], "exclude_keywords": ["qa", bad]})
    assert error.value.code == "INVALID_TERM"
    assert error.value.path == "exclude_keywords.1"


def test_explain_all_terms_and_preserve_order():
    payload = {
        "market": "RU",
        "title_keywords": ["Backend", "x", "ＢＡＣＫＥＮＤ", "Qa Backend"],
        "exclude_keywords": ["QA", "intern", "qa"],
    }
    query = normalize(payload)
    assert query.title_keywords == ("backend", "x", "qa backend")
    assert query.title_indices == ((0, 2), (1,), (3,))
    assert query.exclude_indices == ((0, 2), (1,))
    assert query.warnings == ("SHADOWED_TERM",)
    result = match_title(query, "QA backend INTERN")
    assert result.reason == "EXCLUDED"
    assert result.included == ("backend", "qa backend")
    assert result.excluded == ("qa", "intern")
    assert match_title(query, "QA").reason == "NO_INCLUDE"
    assert match_title(query, "X engineer").reason == "MATCH"


def test_order_independent_membership_and_directional_conflict():
    payload = {
        "market": "RU",
        "title_keywords": ["AI", "ML"],
        "exclude_keywords": ["AI intern", "ML QA"],
    }
    titles = ["AI engineer", "AI intern", "AI/ML", "ml QA", "Senior ML", "Rails"]

    def accepted():
        query = normalize(payload)
        return {name for name in titles if match_title(query, name).reason == "MATCH"}

    expected = accepted()
    payload["title_keywords"].reverse()
    payload["exclude_keywords"].reverse()
    assert accepted() == expected == {"AI engineer", "AI/ML", "Senior ML"}
