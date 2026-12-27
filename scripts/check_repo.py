"""Check repository instructions and Git paths without network or credential reads."""

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

REQUIRED = {
    "AGENTS.md",
    "src/search_engine/AGENTS.md",
    "tests/AGENTS.md",
    "migrations/AGENTS.md",
    "ops/AGENTS.md",
    "config/providers/AGENTS.md",
    ".github/ISSUE_TEMPLATE/agent-task.md",
    ".github/pull_request_template.md",
    ".search-access/.gitignore",
    ".env.example",
}


def private_path(path: Path) -> bool:
    if path.as_posix() in {".search-access/.gitignore", ".env.example"}:
        return False
    return (
        ".search-access" in path.parts
        or path.name in {".env", ".envrc", "gmail.token"}
        or path.name.startswith(".env.")
        or path.match("client_secret*.json")
        or path.suffix == ".dump"
    )


def local_links(markdown: str):
    """Inline Markdown links outside fenced examples, using repository conventions."""
    in_code = False
    for number, line in enumerate(markdown.splitlines(), 1):
        if line.lstrip().startswith(("```", "~~~")):
            in_code = not in_code
        if not in_code:
            for match in re.finditer(r"\]\(([^\s)]+)\)", line):
                url = urlsplit(match[1])
                if not url.scheme and not url.netloc:
                    yield number, unquote(url.path), unquote(url.fragment)


def headings(markdown: str) -> set[str]:
    titles = re.findall(r"^#{1,6}\s+(.+)$", markdown, re.MULTILINE)
    return {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in titles}


def check():
    names = subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0")
    files = {Path(os.fsdecode(name)) for name in names if name}
    for path in sorted(files):
        if private_path(path):
            yield f"Local access file or database dump tracked by Git: {path!r}"
    for name in sorted(REQUIRED):
        path = Path(name)
        if path not in files or not path.is_file() or path.is_symlink() or not path.stat().st_size:
            yield f"Required nonempty regular file missing from checkout or Git index: {name}"

    docs = {
        path: path.read_text(encoding="utf-8")
        for path in files
        if path.suffix == ".md"
        and not private_path(path)
        and not path.is_symlink()
        and path.is_file()
    }
    targets = files | {parent for path in files for parent in path.parents}
    for source, content in sorted(docs.items()):
        if source.name == "AGENTS.md" and not content.strip():
            yield f"{source}: empty instructions"
        for number, link, section in local_links(content):
            target = Path(os.path.normpath(source.parent / link)) if link else source
            if target not in targets or not target.exists():
                yield f"{source}:{number}: missing local target {target}"
            elif section and target in docs and section not in headings(docs[target]):
                yield f"{source}:{number}: missing heading in {target} (#{section})"


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])
    errors = list(check())
    if errors:
        sys.exit("\n".join(errors))
    print("Repository instructions, local links and tracked paths OK")
