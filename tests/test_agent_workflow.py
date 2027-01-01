"""Exercise the repository check in a disposable Git index with synthetic files."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ORCHESTRATION_GUIDES = (
    "docs/job-search-engine/orchestration.md",
    "docs/job-search-engine/agents/reviewer.md",
    "docs/job-search-engine/adr/0019-orchestration.md",
)
ROLES = ("core", "db", "int", "qa", "reviewer")
CONFIG = ".codex/config.toml"
LIMIT = "[agents]\nmax_concurrent_threads_per_session = 3\n"
QA = ".codex/agents/qa.toml"


def role_config(name, description="Example", instructions="Read AGENTS.md"):
    return (
        f"name = {name!r}\n"
        f"description = {description!r}\n"
        f"developer_instructions = {instructions!r}\n"
    )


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
        *ORCHESTRATION_GUIDES,
    ]
    for name in [*guides, ".search-access/.gitignore", ".env.example", "ops/examples/hh.json"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("example\n")
    (tmp_path / "AGENTS.md").write_text("".join(f"[guide]({name})\n" for name in guides))
    (tmp_path / ".codex/agents").mkdir(parents=True)
    (tmp_path / CONFIG).write_text(LIMIT)
    for role in ROLES:
        (tmp_path / f".codex/agents/{role}.toml").write_text(role_config(role))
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


def assert_rejected(repo, path):
    result = check(repo)
    assert result.returncode == 1
    assert path in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("guide", ORCHESTRATION_GUIDES)
def test_root_must_link_to_orchestration_guides(repo, guide):
    root = repo / "AGENTS.md"
    root.write_text(root.read_text().replace(f"[guide]({guide})", guide))
    assert_rejected(repo, guide)


@pytest.mark.parametrize("staged", [False, True], ids=["checkout", "index"])
@pytest.mark.parametrize(
    "path", [*ORCHESTRATION_GUIDES, CONFIG, *(f".codex/agents/{role}.toml" for role in ROLES)]
)
def test_orchestration_files_required(repo, path, staged):
    if staged:
        subprocess.run(["git", "update-index", "--force-remove", "--", path], cwd=repo, check=True)
        assert (repo / path).is_file()
    else:
        (repo / path).unlink()
    assert_rejected(repo, path)


@pytest.mark.parametrize("staged", [False, True], ids=["checkout", "index"])
@pytest.mark.parametrize(
    ("path", "invalid"),
    [
        pytest.param(CONFIG, "[agents\n", id="malformed-config"),
        pytest.param(CONFIG, "[agents]\n", id="missing-limit"),
        pytest.param(CONFIG, LIMIT.replace("3", "2"), id="lower-limit"),
        pytest.param(CONFIG, LIMIT.replace("3", "4"), id="higher-limit"),
        pytest.param(CONFIG, LIMIT.replace("3", "3.0"), id="float-limit"),
        pytest.param(CONFIG, "extra = 1\n" + LIMIT, id="extra-root-key"),
        pytest.param(CONFIG, LIMIT + "extra = 1\n", id="extra-agents-key"),
        pytest.param(QA, "name = [", id="malformed-role"),
        pytest.param(QA, role_config("reviewer"), id="wrong-role-name"),
        pytest.param(QA, role_config("qa", description=" "), id="blank-description"),
        pytest.param(QA, role_config("qa", description=42), id="numeric-description"),
        pytest.param(QA, 'name = "qa"\ndescription = "Example"\n', id="missing-instructions"),
        pytest.param(QA, role_config("qa", instructions=" "), id="blank-instructions"),
        pytest.param(QA, role_config("qa", instructions=42), id="numeric-instructions"),
        pytest.param(QA, role_config("qa") + "extra = 1\n", id="extra-role-key"),
    ],
)
def test_invalid_orchestration_config(repo, path, invalid, staged):
    config = repo / path
    valid = config.read_text()
    config.write_text(invalid)
    if staged:
        subprocess.run(["git", "add", "--", path], cwd=repo, check=True)
        config.write_text(valid)
    assert_rejected(repo, path)


def test_unknown_role_in_index_even_if_removed_locally(repo):
    path = ".codex/agents/extra.toml"
    (repo / path).write_text(role_config("extra"))
    subprocess.run(["git", "add", "-f", "--", path], cwd=repo, check=True)
    assert_rejected(repo, path)
    (repo / path).unlink()
    assert_rejected(repo, path)


def test_private_paths_outside_default_access_dir(repo):
    names = [
        "geekjob.json",
        "hh.json",
        "hirify.json",
        "remocate.json",
        "telegram.json",
        "remote-job.json",
        "remoteok.json",
        "greenhouse.json",
        "lever.json",
        "ashby.json",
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


@pytest.mark.parametrize("path", [".env.example", ".search-access/.gitignore"])
def test_local_edits_do_not_hide_empty_files_in_index(repo, path):
    target = repo / path
    target.write_bytes(b"")
    subprocess.run(["git", "add", "--", path], cwd=repo, check=True)
    target.write_text("example\n")
    assert_rejected(repo, path)


def test_markdown_examples_and_duplicate_headings(repo):
    guide = repo / "tests/AGENTS.md"
    guide.write_text("# A\n# A\n[second](#a-1)\n`[code](ignored.md)`\n~~~sh\n# Example\n~~~\n")
    assert check(repo).returncode == 0
    guide.write_text('~~~sh\n# Example\n~~~\n[bad](#example)\n[broken](missing.md "title")\n')
    result = check(repo)
    assert result.returncode == 1
    assert "#example" in result.stderr and "missing.md" in result.stderr
