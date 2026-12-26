"""Read service secrets from injected environment values or Docker secret files."""

from pathlib import Path


def settings(env):
    cfg = dict(env)
    for name in (
        "SEARCH_DATABASE_URL",
        "SEARCH_OPERATOR_TOKEN",
        "SEARCH_RECIPIENT_TOKEN",
        "SEARCH_CURSOR_SECRET",
        "HIMALAYAS_API_KEY",
    ):
        if path := cfg.get(name + "_FILE"):
            if cfg.get(name):
                raise ValueError(f"Ambiguous source for {name}")
            cfg[name] = Path(path).read_text().rstrip("\r\n")
    return cfg
