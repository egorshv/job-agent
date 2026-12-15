"""Disposable PostgreSQL. Never accept a caller-supplied DATABASE_URL."""

import os
import secrets
import shutil
import subprocess
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from sqlalchemy import create_engine

pytest_plugins = ["mail_lab"]

# Set these before importing any upstream module, including during collection.
os.environ.update(
    DATABASE_URL="postgresql:///unused?host=/no-job-agent-database",
    PYTHON_DOTENV_DISABLED="1",
    JN_SCHEDULER_DISABLED="1",
    JN_RUNNER_MANAGEMENT="0",
    INITIAL_API_KEY=secrets.token_hex(32),
    MT_STRICT="1",
)
HEADERS = {"X-API-Key": os.environ["INITIAL_API_KEY"]}


@pytest.fixture(scope="session")
def postgres():
    # pgserver bundles the PostgreSQL 16 tools. Only a private Unix socket listens.
    bin_path = Path(find_spec("pgserver").origin).parent / "pginstall" / "bin"
    with TemporaryDirectory(prefix="job-agent-", dir="/tmp") as home:
        env = {
            "PATH": f"{bin_path}:{os.environ['PATH']}",
            "PGHOST": home,
            "HOME": home,
            "PGDATA": f"{home}/data",
            "LC_ALL": "C",
        }

        def pg(*args):
            return subprocess.check_output(args, env=env, text=True).strip()

        pg("initdb", "-E", "UTF8", "--no-locale", "--auth-local=trust", "--auth-host=reject")
        pg("pg_ctl", "-w", "-l", f"{home}/server.log", "-o", f"-h '' -k {home}", "start")
        try:
            yield pg, home
        finally:
            pg("pg_ctl", "-w", "-m", "fast", "stop")


@pytest.fixture
def database(postgres, monkeypatch):
    from backend.accounts import auth, context
    from backend.models import db

    pg, home = postgres
    name = "test_" + secrets.token_hex(5)
    pg("createdb", name)
    url = f"postgresql:///{name}?host={home}"
    engine = create_engine(url)
    original = db.engine
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(db, "engine", engine)
    auth.invalidate_accounts_cache()
    context.forget_owner_cache()
    db.SessionLocal.configure(bind=engine)
    try:
        yield name
    finally:
        db.SessionLocal.configure(bind=original)
        engine.dispose()


@pytest.fixture
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.getenv("CHROMIUM_PATH") or shutil.which("chromium"),
            args=[
                "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
            ],
        )
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture(scope="session")
def pdfs():
    # Generate two genuine text PDFs from synthetic data, without any external assets.
    from io import BytesIO

    from reportlab.pdfgen.canvas import Canvas

    def pdf(text):
        buf = BytesIO()
        page = Canvas(buf, invariant=True)
        page.drawString(40, 760, text)
        page.save()
        return buf.getvalue()

    return {
        "Backend": pdf(
            "Backend developer. Built Python APIs with FastAPI and PostgreSQL. Improved latency."
        ),
        "Applied AI": pdf(
            "Applied AI engineer. Built LLM tools and automated model evaluation pipelines."
        ),
    }


@pytest.fixture
def client(database, monkeypatch):
    from fastapi.testclient import TestClient

    from job_agent.main import app

    monkeypatch.setenv("JOB_AGENT_MODE", "demo")
    with TestClient(app, headers=HEADERS) as test_client:
        yield test_client
