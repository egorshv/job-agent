"""Pure, conservative classification of a vacancy for an editable profile."""

import re

from .config import Criteria


def normalize(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").replace("_", " ").split())


def terms(text: str, words: list[str]) -> bool:
    return any(
        re.search(r"(?<!\w)" + re.escape(normalize(word)) + r"(?!\w)", text) for word in words
    )


PYTHON = r"\b(?:python\d*|питон|django|fastapi|flask|aiohttp|celery)\b"
DEVELOPER = r"develop|engineer|разработ|программист|backend|бэкенд|full.?stack|инженер|автоматизац"
NON_DEV = (
    r"sales manager|рекрутер|recruiter|преподавател|продажам|copywriter|account manager|"
    r"\b(?:teacher|tutor|instructor|technical writer|data analyst)\b|аналитик данных|наставник"
)
OFFICE = r"\bhybrid\b|\bon[- ]?site\b|office only|no remote|гибрид|только (?:в |из )?офис|без удален|не удален"
REMOTE = r"\bremote\b|удален|дистанцион|work from home"
WORLD = {
    "worldwide",
    "world wide",
    "world",
    "anywhere",
    "anywhere in the world",
    "global",
    "remote worldwide",
    "весь мир",
    "по всему миру",
}
GLOBAL_REMOTE = (
    r"\b(?:remote|work|hiring|based|located) (?:from |in )?(?:anywhere|worldwide|globally)\b"
    r"|\b(?:anywhere in the world|worldwide remote|удаленно по всему миру|из любой точки мира)\b"
)
RUSSIA = {"ru", "рф", "россия", "российская федерация", "russia", "russian federation"}
RU_EXCLUDED = r"(?:except|excluding|outside|exclude|not (?:in|from|available in)|кроме|исключая|за пределами|не из|вне)\s+(?:the )?(?:russia|ru\b|росси|рф)|(?:россия|рф|russia) (?:excluded|исключена)"
OTHER_ONLY = r"\b(?:us|usa|u\.s\.|united states|canada|uk|united kingdom|eu|european union|australia|germany|india|north america|latam)[ -]+only\b|(?:must (?:be (?:based|located)|reside|live) in|только из) (?:the )?(?:us\b|usa|united states|canada|uk\b|eu\b|germany|евросоюз|сша|казахстан|беларус)"
REGIONS = {"europe", "asia", "emea", "apac", "cis", "европа", "снг", "eastern europe"}


def evaluate(
    criteria: Criteria, title: str, company: str | None, description: str | None, attributes: dict
):
    title = normalize(title)
    body = normalize(description or "")
    text = f"{title} {body}"
    if company and normalize(company) in {
        normalize(e) for e in criteria.submission.blocked_employers
    }:
        return "SKIP", ["BLOCKED_EMPLOYER"]
    if terms(title, criteria.excluded_roles) or re.search(NON_DEV, title):
        return "SKIP", ["EXCLUDED_ROLE"]
    roles = [normalize(r) for r in criteria.roles]
    python_role = any("python" in r for r in roles)
    python_job = python_role and (
        re.search(PYTHON, title)
        or (
            re.search(DEVELOPER, title)
            and re.search(PYTHON, body)
            and not re.search(r"\b(?:java|php|golang|ruby|android|ios|frontend)\b", title)
        )
    )
    if not python_job and not terms(title, [r for r in roles if "python" not in r]):
        return "SKIP", ["ROLE_MISMATCH"]
    queries = [q for group in criteria.queries.values() for q in group]
    if queries and not terms(text, queries):
        return "SKIP", ["QUERY_MISMATCH"]
    if any(not terms(text, [skill]) for skill in criteria.required_skills):
        return "SKIP", ["MISSING_SKILL"]
    review = []
    location = normalize(attributes.get("location", ""))
    evidence = f"{title} {location} {body}"
    remote = attributes.get("remote")
    if criteria.remote_only:
        if (
            remote is False
            or re.search(OFFICE, f"{title} {location}")
            or re.search(
                r"hybrid (?:only|role|position|work model)|on[- ]?site (?:only|role|position)|"
                r"office only|no remote|remote (?:work )?is not (?:possible|available)|"
                r"только в офисе|без удален|гибридный формат|формат работы[ :–-]+(?:гибрид|офис)|"
                r"удален(?:ная работа|ка) (?:невозможна|не предусмотрена)",
                body,
            )
        ):
            return "SKIP", ["NOT_REMOTE"]
        if remote is not True and not re.search(REMOTE, evidence):
            review.append("REMOTE_UNCONFIRMED")

    countries = {normalize(c) for c in attributes.get("countries", [])}
    target = criteria.work_from_country.casefold()
    allowed = RUSSIA if target == "ru" else {target}
    if target == "ru" and (re.search(RU_EXCLUDED, evidence) or re.search(OTHER_ONLY, evidence)):
        return "SKIP", ["COUNTRY_EXCLUDED"]
    if countries and not countries & (allowed | WORLD | REGIONS):
        return "SKIP", ["COUNTRY_EXCLUDED"]
    confirmed = (
        countries & (allowed | WORLD)
        or location in (allowed | WORLD)
        or re.search(GLOBAL_REMOTE, evidence)
    )
    if target == "ru":
        confirmed = confirmed or re.search(
            r"\b(?:из|по|в|within|from|in) (?:всей )?(?:росси[ия]|рф|russia)\b"
            r"|\b(?:рф|russia) only\b|(?:удаленно|remote)[ ,(./-]+(?:россия|рф|russia)\b",
            evidence,
        )
    if not confirmed:
        review.append("COUNTRY_UNCONFIRMED")

    salary = criteria.salary
    if salary.minimum:
        low, high = attributes.get("salary_min"), attributes.get("salary_max")
        if low is None and high is None:
            review.append("SALARY_UNDISCLOSED")
        elif (
            attributes.get("currency") != salary.currency
            or attributes.get("basis") != salary.basis
            or attributes.get("period") not in ("year", "month")
        ):
            review.append("SALARY_INCOMPARABLE")
        else:
            threshold = salary.minimum * (12 if salary.period == "month" else 1)
            factor = 12 if attributes["period"] == "month" else 1
            if high is not None and high * factor < threshold:
                return "SKIP", ["SALARY_LOW"]
            if low is None or low * factor < threshold:
                review.append("SALARY_OVERLAP")
    return ("REVIEW", review) if review else ("MATCH", [])
