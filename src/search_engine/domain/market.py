"""market-v1. Mappers must establish field semantics before creating evidence."""

from typing import Literal, Self

from pydantic import Field, model_validator

from search_engine.ports import Market, Record

VERSION = "market-v1"

# The versioned dictionary is a snapshot of assigned ISO 3166-1 alpha-2 codes.
# Country spelling and provider-specific aliases are the adapter's responsibility.
ISO2 = frozenset(
    [
        "AD",
        "AE",
        "AF",
        "AG",
        "AI",
        "AL",
        "AM",
        "AO",
        "AQ",
        "AR",
        "AS",
        "AT",
        "AU",
        "AW",
        "AX",
        "AZ",
        "BA",
        "BB",
        "BD",
        "BE",
        "BF",
        "BG",
        "BH",
        "BI",
        "BJ",
        "BL",
        "BM",
        "BN",
        "BO",
        "BQ",
        "BR",
        "BS",
        "BT",
        "BV",
        "BW",
        "BY",
        "BZ",
        "CA",
        "CC",
        "CD",
        "CF",
        "CG",
        "CH",
        "CI",
        "CK",
        "CL",
        "CM",
        "CN",
        "CO",
        "CR",
        "CU",
        "CV",
        "CW",
        "CX",
        "CY",
        "CZ",
        "DE",
        "DJ",
        "DK",
        "DM",
        "DO",
        "DZ",
        "EC",
        "EE",
        "EG",
        "EH",
        "ER",
        "ES",
        "ET",
        "FI",
        "FJ",
        "FK",
        "FM",
        "FO",
        "FR",
        "GA",
        "GB",
        "GD",
        "GE",
        "GF",
        "GG",
        "GH",
        "GI",
        "GL",
        "GM",
        "GN",
        "GP",
        "GQ",
        "GR",
        "GS",
        "GT",
        "GU",
        "GW",
        "GY",
        "HK",
        "HM",
        "HN",
        "HR",
        "HT",
        "HU",
        "ID",
        "IE",
        "IL",
        "IM",
        "IN",
        "IO",
        "IQ",
        "IR",
        "IS",
        "IT",
        "JE",
        "JM",
        "JO",
        "JP",
        "KE",
        "KG",
        "KH",
        "KI",
        "KM",
        "KN",
        "KP",
        "KR",
        "KW",
        "KY",
        "KZ",
        "LA",
        "LB",
        "LC",
        "LI",
        "LK",
        "LR",
        "LS",
        "LT",
        "LU",
        "LV",
        "LY",
        "MA",
        "MC",
        "MD",
        "ME",
        "MF",
        "MG",
        "MH",
        "MK",
        "ML",
        "MM",
        "MN",
        "MO",
        "MP",
        "MQ",
        "MR",
        "MS",
        "MT",
        "MU",
        "MV",
        "MW",
        "MX",
        "MY",
        "MZ",
        "NA",
        "NC",
        "NE",
        "NF",
        "NG",
        "NI",
        "NL",
        "NO",
        "NP",
        "NR",
        "NU",
        "NZ",
        "OM",
        "PA",
        "PE",
        "PF",
        "PG",
        "PH",
        "PK",
        "PL",
        "PM",
        "PN",
        "PR",
        "PS",
        "PT",
        "PW",
        "PY",
        "QA",
        "RE",
        "RO",
        "RS",
        "RU",
        "RW",
        "SA",
        "SB",
        "SC",
        "SD",
        "SE",
        "SG",
        "SH",
        "SI",
        "SJ",
        "SK",
        "SL",
        "SM",
        "SN",
        "SO",
        "SR",
        "SS",
        "ST",
        "SV",
        "SX",
        "SY",
        "SZ",
        "TC",
        "TD",
        "TF",
        "TG",
        "TH",
        "TJ",
        "TK",
        "TL",
        "TM",
        "TN",
        "TO",
        "TR",
        "TT",
        "TV",
        "TW",
        "TZ",
        "UA",
        "UG",
        "UM",
        "US",
        "UY",
        "UZ",
        "VA",
        "VC",
        "VE",
        "VG",
        "VI",
        "VN",
        "VU",
        "WF",
        "WS",
        "YE",
        "YT",
        "ZA",
        "ZM",
        "ZW",
    ]
)


class GeoEvidence(Record):
    # Each country set describes alternatives in one field. Independent,
    # incompatible declarations must not be unioned into a larger market.
    kind: Literal["HIRING", "WORKSITE", "RESIDENCE", "WORLDWIDE", "CONFLICT"]
    field: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9._]{0,95}$")
    countries: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_territories(self) -> Self:
        if bool(self.countries) != (self.kind in {"HIRING", "WORKSITE", "RESIDENCE"}):
            raise ValueError("Missing or unexpected countries")
        if not ISO2.issuperset(self.countries):
            raise ValueError("Unknown country code")
        return self


class MarketDecision(Record):
    markets: tuple[Market, ...]
    reason: str
    eligible_scope: Literal["WORLDWIDE", "LIST"] | None = None
    eligible_countries: tuple[str, ...] = ()


def classify(evidence: tuple[GeoEvidence, ...]) -> MarketDecision:
    facts: dict[str, list[GeoEvidence]] = {}
    for item in evidence:
        facts.setdefault(item.kind, []).append(item)
    worldwide = "WORLDWIDE" in facts
    residences = {c for item in facts.get("RESIDENCE", ()) for c in item.countries}

    def result(markets: tuple[Market, ...], reason: str, origin=()) -> MarketDecision:
        fields = sorted({item.field for item in origin})
        return MarketDecision(
            markets=markets,
            reason=":".join((VERSION, reason, *fields)),
            eligible_scope="LIST" if residences else "WORLDWIDE" if worldwide else None,
            eligible_countries=tuple(sorted(residences)),
        )

    if "CONFLICT" in facts:
        return result((), "CONFLICT", facts["CONFLICT"])
    for kind in ("HIRING", "WORKSITE"):
        if kind in facts:
            countries = {frozenset(item.countries) for item in facts[kind]}
            if len(countries) != 1:
                return result((), "CONFLICT", facts[kind])
            choices = countries.pop()
            markets: list[Market] = []
            if "RU" in choices:
                markets.append("RU")
            if choices - {"RU"}:
                markets.append("INTERNATIONAL")
            return result(tuple(markets), kind, facts[kind])
    if worldwide:
        if residences:
            return result((), "CONFLICT", evidence)
        return result(("INTERNATIONAL",), "WORLDWIDE", facts["WORLDWIDE"])
    return result((), "NO_EVIDENCE", evidence)
