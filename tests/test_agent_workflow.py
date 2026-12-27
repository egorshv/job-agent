"""Exercise the repository check in a disposable Git index with synthetic files."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "scripts").mkdir()
    script = Path("scripts/check_repo.py")
    shutil.copyfile(Path(__file__).resolve().parents[1] / script, tmp_path / script)
    guides = [
        "src/search_engine/AGENTS.md",
        "tests/AGENTS.md",
        "migrations/AGENTS.md",
        "ops/AGENTS.md",
        "config/providers/AGENTS.md",
        ".github/ISSUE_TEMPLATE/agent-task.md",
        ".github/pull_request_template.md",
    ]
    for name in [*guides, ".search-access/.gitignore", ".env.example", "ops/examples/hh.json"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("example\n")
    (tmp_path / "AGENTS.md").write_text("".join(f"[guide]({name})\n" for name in guides))
    subprocess.run(["git", "add", "-f", "."], cwd=tmp_path, check=True)
    return tmp_path


def check(repo):
    return subprocess.run(
        [sys.executable, "scripts/check_repo.py"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_private_paths_outside_default_access_dir(repo):
    names = [
        "hh.json",
        "remocate.json",
        "telegram.json",
        "remote-job.json",
        "gmail.token",
        "db_owner_url",
        "db_api_url",
        "db_worker_url",
        "backup_key",
        "db_password",
    ]
    folder = repo / "local"
    folder.mkdir()
    for name in names:
        (folder / name).write_text("DO_NOT_PRINT")
    assert check(repo).returncode == 0
    subprocess.run(["git", "add", "-f", "local"], cwd=repo, check=True)
    result = check(repo)
    assert result.returncode == 1
    assert all(name in result.stderr for name in names)
    assert "DO_NOT_PRINT" not in result.stderr + result.stdout


def test_required_templates_and_root_links(repo):
    (repo / ".github/pull_request_template.md").write_text("  \n")
    (repo / "AGENTS.md").write_text("No references\n")
    result = check(repo)
    assert result.returncode == 1
    assert "pull_request_template.md" in result.stderr and "ops/AGENTS.md" in result.stderr


def test_local_edits_do_not_hide_a_broken_commit(repo):
    guide = repo / "AGENTS.md"
    working = guide.read_text()
    guide.write_text("  \n")
    subprocess.run(["git", "add", "AGENTS.md"], cwd=repo, check=True)
    guide.write_text(working)
    result = check(repo)
    assert result.returncode == 1
    assert "Git index: AGENTS.md: empty" in result.stderr


def test_markdown_examples_and_duplicate_headings(repo):
    guide = repo / "tests/AGENTS.md"
    guide.write_text("# A\n# A\n[second](#a-1)\n`[code](ignored.md)`\n~~~sh\n# Example\n~~~\n")
    assert check(repo).returncode == 0
    guide.write_text('~~~sh\n# Example\n~~~\n[bad](#example)\n[broken](missing.md "title")\n')
    result = check(repo)
    assert result.returncode == 1
    assert "#example" in result.stderr and "missing.md" in result.stderr
