"""Check repository instructions and Git paths without network or credential reads."""

import os
import re
import subprocess
import sys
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
}
REQUIRED = GUIDES | {ROOT_GUIDE, Path(".search-access/.gitignore"), Path(".env.example")}
# SEARCH_ACCESS_DIR may point outside .search-access. Only the shipped examples are public.
PROFILES = {"hh.json", "remote-job.json", "remocate.json", "remocate-mail.json", "telegram.json"}
# File names created by ops/init inside SE_SECRETS, which must stay outside the repository.
SERVICE_SECRETS = {
    "db_password",
    "db_owner_url",
    "db_api_url",
    "db_worker_url",
    "backup_key",
    "operator",
    "recipient",
    "cursor",
    "key",
    "cert",
    "revocations.json",
}


def private_path(path: Path) -> bool:
    if path.as_posix() in {".search-access/.gitignore", ".env.example"}:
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


def git_paths(*args):
    paths = subprocess.check_output(["git", *args, "-z"]).split(b"\0")
    return {Path(os.fsdecode(name)) for name in paths if name}


def check():
    files = git_paths("ls-files")
    for path in sorted(files):
        if private_path(path):
            yield f"Local access file or database dump tracked by Git: {path!r}"
    for path in sorted(REQUIRED):
        if path not in files or not path.is_file() or path.is_symlink() or not path.stat().st_size:
            yield f"Required nonempty regular file missing from checkout or Git index: {path}"

    docs = {
        path: path.read_text(encoding="utf-8")
        for path in files
        if path.suffix == ".md"
        and not private_path(path)
        and not path.is_symlink()
        and path.is_file()
    }
    targets = files | {parent for path in files for parent in path.parents}
    yield from check_docs(docs, targets)

    # A local edit can hide a broken version already staged for the next commit.
    unstaged = git_paths("diff", "--name-only") & docs.keys()
    if unstaged:
        for path in unstaged:
            docs[path] = subprocess.check_output(["git", "show", f":{path}"]).decode("utf-8")
        for issue in check_docs(docs, targets):
            yield f"Git index: {issue}"


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])
    errors = list(check())
    if errors:
        sys.exit("\n".join(errors))
    print("Repository instructions, local links and tracked paths OK")
