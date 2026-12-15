"""Interactive setup calls this command inside the API container. No test email is sent."""

import argparse
import imaplib
import os
import smtplib
import ssl
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from .config import Connections


def check_accounts(settings):
    if not settings.can_read or not settings.can_send:
        raise SystemExit("Укажите адрес владельца и пароль приложения в .env.")
    tls = ssl.create_default_context()
    try:
        with imaplib.IMAP4_SSL(
            settings.imap_host, settings.imap_port, ssl_context=tls, timeout=20
        ) as box:
            box.login(settings.imap_user, settings.imap_password)
            if box.select("INBOX", readonly=True)[0] != "OK":
                raise SystemExit("Нет доступа на чтение INBOX.")
    except (imaplib.IMAP4.error, OSError) as exc:
        raise SystemExit(
            f"IMAP недоступен ({type(exc).__name__}). Проверьте сеть и пароль приложения."
        ) from None
    try:
        if settings.smtp_security == "ssl":
            smtp = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=20, context=tls)
        else:
            smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
        with smtp:
            if settings.smtp_security == "starttls":
                smtp.starttls(context=tls)
            smtp.login(settings.smtp_user, settings.smtp_password)
    except (smtplib.SMTPException, OSError) as exc:
        raise SystemExit(
            f"SMTP недоступен ({type(exc).__name__}). Проверьте сеть и пароль приложения."
        ) from None


def show_status(api, health, profile):
    active = health["scheduler_running"]
    delivery = profile["report"]["delivery_enabled"] and active and Connections.load().can_send
    print("Планировщик", "запущен" if active else "остановлен")
    print("Почта в 09:00 МСК", "включена" if delivery else "отключена")
    for name, source in api.get("/api/agent/sources").raise_for_status().json().items():
        print(
            name,
            source["status"],
            "получено",
            source["stats"].get("items_seen", 0),
            "последний успешный сбор",
            source["last_success"] or "—",
        )
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    issue = now.date() if now.hour >= 9 else now.date() - timedelta(days=1)
    report = api.get(f"/api/agent/reports/{issue}").raise_for_status().json()
    print("Последний срок выпуска", issue, report["status"], "вакансий", len(report["jobs"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["enable", "disable", "check", "collect", "status"])
    action = parser.parse_args().action
    with httpx.Client(
        base_url="http://127.0.0.1:8000",
        trust_env=False,
        headers={"X-API-Key": os.environ["INITIAL_API_KEY"]},
    ) as api:
        health = api.get("/health").raise_for_status().json()
        path = "/api/agent/profile"
        if action == "collect":
            print(api.post("/api/agent/runs").raise_for_status().json())
            return
        if action in ("check", "enable"):
            if health["mode"] != "dry_run" or not health["scheduler_running"]:
                raise SystemExit("Требуется работающий планировщик в режиме dry_run.")
            check_accounts(Connections.load())
            print("Вход в IMAP и SMTP проверен. Тестовых писем не отправлено.")
        profile = api.get(path).raise_for_status().json()
        if action in ("check", "status"):
            show_status(api, health, profile)
            return
        profile["report"]["delivery_enabled"] = action == "enable"
        api.put(path, json=profile).raise_for_status()
        if action == "enable":
            print("Включена ежедневная подборка на 09:00 по Москве.")
        else:
            print("Почтовая доставка отключена.")


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        print(
            f"Не удалось обновить профиль ({type(exc).__name__}). Проверьте API и ключ установки.",
            file=sys.stderr,
        )
        sys.exit(1)
