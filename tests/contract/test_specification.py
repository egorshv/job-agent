"""QA-01. Static v1 contracts, independent of the service and its matcher."""

import json
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jsonschema import Draft202012Validator

CONTRACTS = Path(__file__).resolve().parents[2] / "docs" / "job-search-engine" / "contracts"


def read(name):
    return json.loads((CONTRACTS / name).read_text(encoding="utf-8"))


def validator(name):
    return Draft202012Validator(read(name), format_checker=Draft202012Validator.FORMAT_CHECKER)


CASES = read("cases.json")
REQUEST = validator("search-request.schema.json")
RESULT = validator("result-page.schema.json")


@pytest.mark.parametrize("spec", [REQUEST, RESULT], ids=["search", "page"])
def test_draft_2020_12(spec):
    assert spec.schema["$schema"] == Draft202012Validator.META_SCHEMA["$id"]
    Draft202012Validator.check_schema(spec.schema)


# JSON Schema errors carry paths to the invalid property or its parent.
STRUCTURAL_ERRORS = [
    ((), "required"),
    (("title_keywords",), "minItems"),
    (("title_keywords", 0), "pattern"),
    (("title_keywords", 1), "type"),
    (("title_keywords", 0), "type"),
    ((), "additionalProperties"),
    (("exclude_keywords",), "type"),
    (("market",), "enum"),
    (("market",), "enum"),
    (("title_keywords",), "type"),
]


@pytest.mark.parametrize(
    ("payload", "expected"),
    list(zip(CASES["invalid_structure"], STRUCTURAL_ERRORS, strict=True)),
)
def test_invalid_structure(payload, expected):
    assert expected in {(tuple(e.path), e.validator) for e in REQUEST.iter_errors(payload)}


def test_control_day_references():
    # Hand-labelled results from plan.md §5. No runtime matching in this test.
    labelled = {
        "A": (["01", "02"], ["J1"]),
        "B": (["04", "05", "07", "10", "16"], ["J3", "J4", "J6", "J9", "J15"]),
        "C": (["06", "07", "13"], ["J5", "J6", "J12"]),
        "D": (["09", "10"], ["J8", "J9"]),
        "E": (["14"], ["J13"]),
        "F": (["15"], ["J14"]),
    }
    corpus = {}
    for row in CASES["corpus"]:
        record = dict(zip(CASES["corpus_columns"], row, strict=True))
        corpus[record["observation"]] = record
    assert len(corpus) == len(CASES["corpus"]) == 17
    assert sorted(run["id"] for run in CASES["runs"]) == sorted(labelled)
    for run in CASES["runs"]:
        REQUEST.validate(run["request"])
        assert (run["match"], run["jobs"]) == labelled[run["id"]]
        records = [corpus[k] for k in run["match"]]
        assert all(r["freshness"] == "FRESH" for r in records)
        assert all(run["request"]["market"] in r["markets"] for r in records)
        assert {r["job"] for r in records} == set(run["jobs"])


def test_title_vectors_include_semantic_errors_on_structurally_valid_inputs():
    assert CASES["case_columns"] == ["request", "title", "expected"]
    expected = [
        "MATCH",
        "MATCH",
        "MATCH",
        "NO_INCLUDE",
        "NO_INCLUDE",
        "MATCH",
        "MATCH",
        "EXCLUDED",
        "NO_INCLUDE",
        "NO_INCLUDE",
        "MATCH",
        "MATCH",
        "NO_INCLUDE",
        "MATCH",
        "NO_INCLUDE",
        "MATCH",
        "NO_INCLUDE",
        "MATCH",
        "UNSATISFIABLE",
        "INVALID_TERM",
        "INVALID_TERM",
    ]
    for (payload, title, outcome), label in zip(CASES["title_cases"], expected, strict=True):
        REQUEST.validate(payload)
        assert title.strip()
        assert outcome == label


def test_measurement_units():
    case = CASES["metrics_case"]
    REQUEST.validate(case["request"])
    deliveries = [dict(zip(case["delivery_columns"], d, strict=True)) for d in case["deliveries"]]
    valid = [d for d in deliveries if d["title"]]
    publications = {(d["provider"], d["source_job_id"]): d for d in valid}
    assert (len(deliveries), len(valid), len(publications)) == (10, 9, 8)
    # Three labelled publication hits, two distinct jobs, one provider-exclusive job.
    assert [publications[k]["job"] for k in [("P03", "1"), ("P14", "8"), ("P03", "2")]] == [
        "X",
        "X",
        "Y",
    ]
    assert case["expected"] == {
        "received": 10,
        "invalid": 1,
        "normalized": 9,
        "snapshot": 8,
        "STALE": 1,
        "MARKET_UNKNOWN": 1,
        "OTHER_MARKET": 1,
        "NO_INCLUDE": 1,
        "EXCLUDED": 1,
        "MATCH": 3,
        "title_hits": 4,
        "duplicates": 1,
        "unique": 2,
        "exclusive": {"P03": 1, "P14": 0},
    }


@pytest.fixture
def page():
    return read("result-page.example.json")


def test_consumer_can_read_example_and_replay_it(page):
    seen = {}
    for response in [page, json.loads(json.dumps(page))]:
        RESULT.validate(response)
        assert response["next_cursor"] is None
        for item in response["items"]:
            key = response["search_run_id"], item["job_id"], response["projection_version"]
            assert response["market"] in item["job_market"]
            sources = {s["reference"]: s for s in item["sources"]}
            witness = sources[item["match"]["matching_source_reference"]]
            assert witness["provider_id"] in response["report"]["sources"]
            assert urlsplit(witness["source_url"]).hostname == "jobs.example.org"
            assert (
                datetime.fromisoformat(witness["collected_at"])
                <= datetime.fromisoformat(response["as_of"])
                < datetime.fromisoformat(item["valid_until"])
            )
            assert seen.setdefault(key, item) == item
    assert len(seen) == page["report"]["unique_deliverable"] == 1


@pytest.mark.parametrize(
    ("path", "value", "rule"),
    [
        (("salary_min",), 42, "additionalProperties"),
        (("usage", "external_llm"), True, "const"),
        (("usage", "external_transfer"), True, "const"),
        (("sources", 0, "source_url"), "http://jobs.example.org/42", "pattern"),
        (("freshness",), "STALE", "const"),
    ],
)
def test_invalid_page(page, path, value, rule):
    target = page["items"][0]
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    expected_path = path[:-1] if rule == "additionalProperties" else path
    assert (("items", 0, *expected_path), rule) in {
        (tuple(e.path), e.validator) for e in RESULT.iter_errors(page)
    }


def test_p12_requires_both_attribution_url_and_visibility(page):
    item = page["items"][0]
    source = item["sources"][0]
    source.update(provider_id="P12", channel="REST")
    page["report"]["sources"] = ["P12"]
    source["attribution_url"] = source["source_url"]
    assert not RESULT.is_valid(page)
    item["usage"]["visible_attribution"] = True
    RESULT.validate(page)
    del source["attribution_url"]
    assert not RESULT.is_valid(page)


@pytest.mark.parametrize(
    ("field", "malformed"),
    [
        ("reference", "missing-uuid"),
        ("collected_at", "2026-02-31T12:00:00Z"),
        ("source_url", "https://not a host/42"),
    ],
)
def test_format_checkers_are_active(page, field, malformed):
    page["items"][0]["sources"][0][field] = malformed
    assert any(e.validator == "format" for e in RESULT.iter_errors(page))
