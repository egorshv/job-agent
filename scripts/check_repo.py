"""Check repository instructions and Git paths without network or credential reads."""

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT_GUIDE = Path("AGENTS.md")
GUIDES = {
    Path("src/search_engine/AGENTS.md"),
    Path("tests/AGENTS.md"),
    Path("migrations/AGENTS.md"),
    Path("ops/AGENTS.md"),
    Path("config/providers/AGENTS.md"),
    Path(".github/ISSUE_TEMPLATE/agent-task.md"),
    Path(".github/pull_request_template.md"),
    Path("docs/job-search-engine/orchestration.md"),
    Path("docs/job-search-engine/agents/reviewer.md"),
    Path("docs/job-search-engine/adr/0019-orchestration.md"),
}
PUBLIC_ACCESS_FILES = {Path(".search-access/.gitignore"), Path(".env.example")}
REQUIRED = GUIDES | {ROOT_GUIDE} | PUBLIC_ACCESS_FILES
CODEX_CONFIG = Path(".codex/config.toml")
AGENT_DIR = Path(".codex/agents")
AGENTS = {AGENT_DIR / f"{name}.toml" for name in ("core", "db", "int", "qa", "reviewer")}
LIMIT_KEY = "max_concurrent_threads_per_session"
# SEARCH_ACCESS_DIR may point outside .search-access. Only the shipped examples are public.
PROFILES = {
    "geekjob.json",
    "hh.json",
    "hirify.json",
    "remote-job.json",
    "remoteok.json",
    "remocate.json",
    "remocate-mail.json",
    "telegram.json",
    "greenhouse.json",
    "lever.json",
    "ashby.json",
}
# File names created by ops/init inside SE_SECRETS, which must stay outside the repository.
SERVICE_SECRETS = {
    "db_password",
    "db_owner_url",
    "db_api_url",
    "db_worker_url",
    "backup_key",
    "jwt_signing_key",
    "operator",
    "recipient",
    "cursor",
    "key",
    "cert",
    "revocations.json",
}


def private_path(path: Path) -> bool:
    if path in PUBLIC_ACCESS_FILES:
        return False
    return (
        ".search-access" in path.parts
        or (path.name in PROFILES and path.parent != Path("ops/examples"))
        or path.name in SERVICE_SECRETS
        or path.name in {".env", ".envrc", "gmail.token"}
        or path.name.startswith(".env.")
        or path.match("client_secret*.json")
        or path.suffix == ".dump"
    )


def prose(markdown: str):
    """Skip fenced examples in both link and heading checks."""
    fence = ""
    for number, line in enumerate(markdown.splitlines(), 1):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1].startswith(fence) and not line[marker.end() :].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        else:
            yield number, line


def local_links(markdown: str):
    """Inline Markdown links using the repository's relative path conventions."""
    for number, line in prose(markdown):
        line = re.sub(r"(`+).*?\1", "", line)
        for match in re.finditer(r'\]\(([^\s)]+)(?:\s+"[^"]*")?\)', line):
            url = urlsplit(match[1])
            if not url.scheme and not url.netloc:
                yield number, unquote(url.path), unquote(url.fragment)


def headings(markdown: str) -> set[str]:
    anchors = set()
    for _, line in prose(markdown):
        if match := re.match(r"^#{1,6}\s+(.+)$", line):
            slug = re.sub(r"[^\w -]", "", match[1].strip().lower()).replace(" ", "-")
            anchor = slug
            index = 0
            while anchor in anchors:
                index += 1
                anchor = f"{slug}-{index}"
            anchors.add(anchor)
    return anchors


def check_docs(docs, targets):
    linked = set()
    for source, content in sorted(docs.items()):
        if (source.name == "AGENTS.md" or source in GUIDES) and not content.strip():
            yield f"{source}: empty instructions or template"
        for number, link, section in local_links(content):
            target = Path(os.path.normpath(source.parent / link)) if link else source
            if source == ROOT_GUIDE:
                linked.add(target)
            if target not in targets or not target.exists():
                yield f"{source}:{number}: missing local target {target}"
            elif section and target in docs and section not in headings(docs[target]):
                yield f"{source}:{number}: missing heading in {target} (#{section})"
    for path in sorted(GUIDES - linked):
        yield f"{ROOT_GUIDE}: missing link to {path}"


def git_records(*args):
    return filter(None, subprocess.check_output(["git", *args, "-z"]).split(b"\0"))


def git_index():
    """Keep all tracked names, but only read regular files at stage zero."""
    index = {}
    for record in git_records("ls-files", "--stage"):
        metadata, name = record.split(b"\t", 1)
        mode, blob, stage = metadata.split()
        regular = mode.startswith(b"100") and stage == b"0"
        index[Path(os.fsdecode(name))] = blob if regular else None
    return index


def git_blob(blob: bytes) -> bytes:
    return subprocess.check_output(["git", "cat-file", "blob", blob])


def regular_file(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def check_config(path: Path, data: bytes):
    try:
        config = tomllib.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        yield f"{path}: invalid TOML"
        return

    # Allow only the agreed keys. Additional settings could change permissions.
    if path == CODEX_CONFIG:
        expected = {"agents": {LIMIT_KEY: 3}}
        if config != expected or not isinstance(config["agents"][LIMIT_KEY], int):
            yield f"{path}: expected only [agents] with integer {LIMIT_KEY} = 3"
    elif config.keys() != {"name", "description", "developer_instructions"}:
        yield f"{path}: expected only name, description and developer_instructions"
    elif config["name"] != path.stem:
        yield f"{path}: agent name must match filename"
    elif not all(isinstance(value, str) and value.strip() for value in config.values()):
        yield f"{path}: description and developer_instructions must be nonempty strings"


def check_configs(index):
    for directory in (CODEX_CONFIG.parent, AGENT_DIR):
        if directory.is_symlink():
            yield f"{directory}: configuration directory must not be a symlink"
            return
    paths = {path for path in index if path.is_relative_to(AGENT_DIR)}
    paths.update(AGENT_DIR.rglob("*"))
    for path in sorted(paths - AGENTS):
        if path.name.lower().endswith(".toml"):
            yield f"{path}: unexpected agent configuration"

    for path in sorted(AGENTS | {CODEX_CONFIG}):
        if not regular_file(path):
            yield f"{path}: expected regular configuration file"
        else:
            yield from check_config(path, path.read_bytes())
        if blob := index.get(path):
            for issue in check_config(path, git_blob(blob)):
                yield f"Git index: {issue}"
        else:
            yield f"Git index: {path}: expected regular configuration file"


def check():
    index = git_index()
    files = set(index)
    for path in sorted(files):
        if private_path(path):
            yield f"Local access file or database dump tracked by Git: {path!r}"
    for path in sorted(REQUIRED):
        if not index.get(path) or not regular_file(path) or not path.stat().st_size:
            yield f"Required nonempty regular file missing from checkout or Git index: {path}"
        elif path in PUBLIC_ACCESS_FILES:
            size = subprocess.check_output(["git", "cat-file", "-s", index[path]])
            if int(size) == 0:
                yield f"Git index: {path}: empty required file"

    yield from check_configs(index)
    docs = {
        path: path.read_text(encoding="utf-8")
        for path in files
        if path.suffix == ".md" and not private_path(path) and regular_file(path)
    }
    targets = files | {parent for path in files for parent in path.parents}
    yield from check_docs(docs, targets)

    # A local edit can hide a broken version already staged for the next commit.
    changed = {Path(os.fsdecode(name)) for name in git_records("diff", "--name-only")}
    unstaged = changed & docs.keys()
    if unstaged:
        for path in unstaged:
            if blob := index[path]:
                docs[path] = git_blob(blob).decode("utf-8")
        for issue in check_docs(docs, targets):
            yield f"Git index: {issue}"


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])
    errors = list(check())
    if errors:
        sys.exit("\n".join(errors))
    print("Repository instructions, agent configurations, local links and tracked paths OK")
