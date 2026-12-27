"""Local, interactive OAuth for a dedicated mailbox. Standard library, Python 3.11+."""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import webbrowser
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def authorize(client_id, verifier):
    state = secrets.token_urlsafe(32)
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # The callback URL contains a short-lived code.
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            if (
                self.headers.get("Host") != address
                or parsed.path != "/"
                or query.get("state") != [state]
                or len(query.get("code", [])) != 1
            ):
                self.send_error(400, "Invalid callback")
                if query.get("state") == [state]:
                    result["code"] = ""
                return
            result["code"] = query["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write("Вернитесь в терминал. Эту вкладку можно закрыть.".encode())

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        address = f"127.0.0.1:{server.server_port}"
        redirect = f"http://{address}/"
        params = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect,
            "scope": SCOPE,
            "state": state,
            "access_type": "online",
            "prompt": "select_account consent",
            "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("="),
        }
        if not webbrowser.open("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)):
            raise ValueError
        deadline = time.monotonic() + 180
        server.timeout = 1
        while not result and time.monotonic() < deadline:
            server.handle_request()
        if not result.get("code"):
            raise ValueError
        return redirect, result["code"]


def obtain(client):
    verifier = secrets.token_urlsafe(64)
    redirect, code = authorize(client["client_id"], verifier)
    form = {
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect,
        "code_verifier": verifier,
    }
    request = Request("https://oauth2.googleapis.com/token", data=urlencode(form).encode())
    with build_opener(NoRedirect).open(request, timeout=15) as response:
        data = json.load(response)
    if data.get("scope") != SCOPE or not re.fullmatch(r"[!-~]{1,8192}", data["access_token"]):
        raise ValueError
    return data["access_token"]


def run(client_path, folder, source="hh"):
    if source not in {"hh", "remocate"}:
        raise ValueError
    settings = json.loads((folder / (source + ".json")).read_bytes())
    if (
        (source == "hh" and settings["verified_ru_hiring_scope"] is not True)
        or (
            source == "remocate"
            and (
                settings.get("channel") != "EMAIL"
                or not re.fullmatch(
                    r"[a-zA-Z0-9._+-]+@(?:[a-z0-9-]+\.)*remocate\.app", settings["sender"]
                )
                or not settings["subscription_revision"]
            )
        )
        or settings["verified_mail_filter"] is not True
        or not settings["basis"].strip()
        or settings["basis"].strip() == "synthetic-v1"
        or datetime.fromisoformat(settings["approved_until"]) <= datetime.now(UTC)
        or not settings["sender"]
        or not settings["mailbox"]
    ):
        raise ValueError
    client = json.loads(client_path.read_bytes())["installed"]
    value = obtain(client)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
        temp.write(value.encode("ascii"))
    os.replace(temp.name, folder / "gmail.token")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("hh", "remocate"), default="hh")
    parser.add_argument(
        "client", type=Path, help="Google Desktop app client JSON outside this repository"
    )
    args = parser.parse_args()
    try:
        run(args.client, Path(os.getenv("SEARCH_ACCESS_DIR", ".search-access")), args.source)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, webbrowser.Error):
        raise SystemExit(
            f"Токен не получен. Проверьте {args.source}.json, OAuth-клиент и разрешение gmail.readonly."
        ) from None
    print("Токен записан в gmail.token. При истечении срока повторите команду.")
