"""One immutable, owner-only summary per Moscow issue date."""

import hashlib
import smtplib
import ssl
from datetime import UTC, date, datetime, time, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from html import escape
from zoneinfo import ZoneInfo

from backend.accounts.auth import require_owner
from backend.models.db import SessionLocal, get_db
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from .collection import health, lock_owner
from .imports import classify, jobs
from .models import Digest, Listing, SearchProfile
from .profile import current_profile

MOSCOW = ZoneInfo("Europe/Moscow")
router = APIRouter(dependencies=[Depends(require_owner)])
SOURCES = {
    "hh_notifications": "HeadHunter",
    "habr_notifications": "Хабр Карьера",
    "rss:wwr": "We Work Remotely",
    "himalayas": "Himalayas",
}
SOURCE_STATUS = {
    "OK": "доступен",
    "PENDING": "ожидает первого сбора",
    "RUNNING": "идёт сбор",
    "NOT_CONFIGURED": "нет настроек подключения",
    "NETWORK_ERROR": "нет связи с источником",
    "RATE_LIMITED": "исчерпан лимит запросов",
    "PARSER_CHANGED": "часть данных не удалось разобрать",
    "MAIL_ACCESS_ERROR": "проверьте доступ к почте",
    "FOLDER_NOT_FOUND": "папка не найдена",
    "DISABLED": "отключён",
}
REASONS = {
    "REMOTE_UNCONFIRMED": "уточнить удалённый формат",
    "COUNTRY_UNCONFIRMED": "уточнить работу из РФ",
    "SALARY_UNDISCLOSED": "зарплата не указана",
    "SALARY_INCOMPARABLE": "условия оплаты несопоставимы",
    "SALARY_OVERLAP": "вилка пересекает порог",
}


def window(day):
    end = datetime.combine(day, time(9), MOSCOW).astimezone(UTC)
    return end - timedelta(days=1), end


def last_due(now):
    local = now.astimezone(MOSCOW)
    return local.date() if local.hour >= 9 else local.date() - timedelta(days=1)


def build(db, day, settings):
    start, end = window(day)
    version, criteria = current_profile(db)
    rows = (
        jobs(db)
        .filter(Listing.first_seen >= start, Listing.first_seen < end)
        .order_by(Listing.first_seen, Listing.id)
        .all()
    )
    earlier = set()
    if rows:
        earlier = {
            item[0]
            for item in db.query(Listing.job_id).filter(
                Listing.first_seen < start, Listing.job_id.in_({j.id for j, _ in rows})
            )
        }
    seen = {}
    duplicate_count = 0
    priority = {"MATCH": 2, "REVIEW": 1, "SKIP": 0}
    for job, listing in rows:
        if job.id in earlier:
            duplicate_count += 1
            continue
        row = classify(job, listing, criteria)
        if job.id in seen:
            duplicate_count += 1
            if priority[row.decision] <= priority[seen[job.id].decision]:
                continue
        seen[job.id] = row

    # Cross-posts with different links require the same substantive description.
    # A similar title by itself never merges different teams.
    signatures = set()
    for (previous,) in db.query(Digest.snapshot).filter(
        Digest.local_date < day, Digest.local_date >= day - timedelta(days=30)
    ):
        signatures.update(item.get("fingerprint") for item in previous["jobs"])
    descriptions = {job.id: job.description or "" for job, _ in rows}
    included = []
    skipped = 0
    for row in sorted(seen.values(), key=lambda x: priority[x.decision], reverse=True):
        if row.decision == "SKIP":
            skipped += 1
            continue
        content = " ".join(descriptions[row.id].casefold().split())
        signature = None
        if row.company and len(content) >= 100:
            signature = hashlib.sha256(
                f"{row.company.casefold()}|{row.title.casefold()}|{content}".encode()
            ).hexdigest()
            if signature in signatures:
                duplicate_count += 1
                continue
            signatures.add(signature)
        included.append(
            {
                "id": str(row.id),
                "title": row.title[:240],
                "company": (row.company or "")[:160],
                "url": row.url,
                "decision": row.decision,
                "reasons": row.reasons,
                "market": row.market,
                "source": row.source,
                "fingerprint": signature,
                "salary": row.attributes.get("salary", "")[:140],
                "location": row.attributes.get("location", "")[:180],
            }
        )
    return {
        "date": day.isoformat(),
        "from": start.isoformat(),
        "to": end.isoformat(),
        "profile_version": version,
        "jobs": included,
        "seen": len(rows),
        "duplicates": duplicate_count,
        "skipped": skipped,
        "sources": health(db, criteria, settings),
    }


def message(snapshot, settings, mid, now):
    mail = EmailMessage()
    mail["From"] = settings.smtp_user
    mail["To"] = settings.owner
    mail["Date"] = format_datetime(now)
    mail["Message-ID"] = mid
    day = snapshot["date"]
    matches = sum(job["decision"] == "MATCH" for job in snapshot["jobs"])
    reviews = len(snapshot["jobs"]) - matches
    mail["Subject"] = f"Job Agent · {day} · Подходят {matches}, уточнить {reviews}"
    text = [f"Вакансии за сутки до 09:00 МСК · {day}"]
    html = [
        '<html lang="ru"><body style="font:16px Arial,sans-serif;max-width:680px;color:#172033">',
        f"<h2>{escape(text[0])}</h2>",
    ]
    if not snapshot["jobs"]:
        text.append("Новых подходящих вакансий не найдено. Проверьте состояние источников ниже.")
        html.append(f"<p>{text[-1]}</p>")
    if matches:
        note = "Вакансии без географических ограничений включены. Уточните у работодателя возможность оформления из РФ."
        text.append(note)
        html.append(f"<p>{note}</p>")
    for status, title in [("MATCH", "Подходят"), ("REVIEW", "Нужно уточнить")]:
        section = [job for job in snapshot["jobs"] if job["decision"] == status]
        if not section:
            continue
        text.append(f"\n{title} ({len(section)})")
        html.append(f"<h3>{title} ({len(section)})</h3>")
        for job in section:

            def clean(value):
                return " ".join(value.split())

            heading = clean(" — ".join(filter(None, [job["title"], job["company"]])))
            details = clean(
                " · ".join(
                    filter(
                        None,
                        [
                            SOURCES.get(job["source"], job["source"]),
                            job["location"],
                            job["salary"],
                            *(REASONS.get(r, r) for r in job["reasons"]),
                        ],
                    )
                )
            )
            link = job["url"]
            text.append(f"{heading}\n{details}\n{link}")
            html.append(
                f'<p><a href="{escape(link)}">{escape(heading)}</a><br>{escape(details)}</p>'
            )
    stats = f"Получено {snapshot['seen']}, повторов {snapshot['duplicates']}, исключено {snapshot['skipped']}."
    text.extend([stats, "Источники"])
    html.append(f"<hr><p>{stats}</p><h3>Источники</h3>")
    for name, state in snapshot["sources"].items():
        success = state["last_success"]
        last = (
            datetime.fromisoformat(success).astimezone(MOSCOW).strftime("%d.%m %H:%M")
            if success
            else "нет данных"
        )
        label = SOURCES.get(name, name)
        status = SOURCE_STATUS.get(state["status"], state["status"])
        line = f"{label} — {status} · последний успешный сбор {last}"
        text.append(line)
        html.append(f"<p>{escape(line)}</p>")
    mail.set_content("\n\n".join(text))
    mail.add_alternative("".join(html) + "</body></html>", subtype="html")
    return mail


def deliver(settings, mail):
    """An exception after starting DATA may mask an accepted message."""
    tls = ssl.create_default_context()
    sending = False
    client = None
    try:
        if settings.smtp_security == "ssl":
            client = smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=20, context=tls
            )
        else:
            client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
            client.starttls(context=tls)
        client.login(settings.smtp_user, settings.smtp_password)
        sending = True
        client.send_message(mail, from_addr=settings.smtp_user, to_addrs=[settings.owner])
        return "ACCEPTED"
    except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused):
        return "FAILED"
    except (OSError, smtplib.SMTPException):
        return "UNKNOWN" if sending else "FAILED"
    finally:
        if client:
            client.close()


def dispatch(settings, now):
    """Reserve a date before SMTP. Retry only a known rejection or a pre-send failure."""
    with SessionLocal() as db, db.begin():
        lock_owner(db)
        for stale in db.query(Digest).filter(
            Digest.status == "SENDING", Digest.updated_at < now - timedelta(minutes=10)
        ):
            stale.status = "UNKNOWN"
            stale.updated_at = now
        if not settings.can_send:
            return
        enabled_since = None
        for profile in db.query(SearchProfile).order_by(SearchProfile.version.desc()):
            if not profile.criteria.get("report", {}).get("delivery_enabled"):
                break
            enabled_since = profile.created_at
        if enabled_since is None:
            return
        # Ignore periods before activation. A missed date is recovered on the next tick.
        first = last_due(enabled_since - timedelta(microseconds=1)) + timedelta(days=1)
        latest = last_due(now)
        if first > latest:
            return
        retry = (
            db.query(Digest)
            .filter(
                Digest.local_date.between(first, latest),
                Digest.status == "FAILED",
                Digest.attempts < 3,
                Digest.updated_at <= now - timedelta(minutes=15),
            )
            .order_by(Digest.local_date)
            .first()
        )
        if retry:
            day, snapshot, mid = retry.local_date, retry.snapshot, retry.message_id
            retry.attempts += 1
            retry.status = "SENDING"
            retry.updated_at = now
        else:
            dates = {d for (d,) in db.query(Digest.local_date).filter(Digest.local_date >= first)}
            day = first
            while day in dates:
                day += timedelta(days=1)
            if day > latest:
                return
            snapshot = build(db, day, settings)
            mid = make_msgid(domain=settings.owner.partition("@")[2])
            db.add(
                Digest(
                    local_date=day,
                    snapshot=snapshot,
                    status="SENDING",
                    message_id=mid,
                    created_at=now,
                    updated_at=now,
                )
            )
        mail = message(snapshot, settings, mid, now)
    outcome = deliver(settings, mail)
    with SessionLocal() as db, db.begin():
        record = db.query(Digest).filter_by(local_date=day, message_id=mid).one()
        record.status = outcome
        record.updated_at = now
    return outcome


@router.get("/reports/{day}")
def report(day: date, request: Request, db: Session = Depends(get_db)):
    row = db.query(Digest).filter_by(local_date=day).first()
    if row:
        return {
            "status": row.status,
            "attempts": row.attempts,
            "message_id": row.message_id,
            **row.snapshot,
        }
    return {"status": "PREVIEW", **build(db, day, request.app.state.connections)}
