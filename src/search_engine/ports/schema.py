"""Single schema source for adapters and consumers."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parent / "contracts"


def load(name):
    schema = json.loads((ROOT / f"{name}.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


REQUEST = load("search-request")
PAGE = load("result-page")
