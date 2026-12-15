#!/usr/bin/env bash
# Fetch upstream code separately so updates are explicit and the extension is reviewable.
set -euo pipefail
cd "$(dirname "$0")/.."
revision=$(cat .jobnavigator-revision)
if [[ ! -e .jobnavigator ]]; then
    git init -q .jobnavigator
    git -C .jobnavigator remote add origin https://github.com/vesaias/JobNavigator.git
fi
if ! git -C .jobnavigator rev-parse --verify HEAD >/dev/null 2>&1; then
    git -C .jobnavigator fetch --depth=1 --no-tags origin "$revision"
    git -C .jobnavigator checkout --detach "$revision"
fi
if [[ $(git -C .jobnavigator rev-parse HEAD) != "$revision" || -n $(git -C .jobnavigator status --porcelain) ]]; then
    echo "Expected a clean JobNavigator checkout at $revision. Move .jobnavigator aside and retry." >&2
    exit 1
fi

if [[ ${1:-} == --source-only ]]; then
    exit 0
fi
export UV_CACHE_DIR="${UV_CACHE_DIR:-$PWD/.uv-cache}"
if [[ ! -x .venv-agent/bin/python ]]; then
    uv venv --python 3.12 .venv-agent
fi
uv pip sync --python .venv-agent/bin/python requirements.lock
if ! command -v chromium >/dev/null && [[ -z "${CHROMIUM_PATH:-}" ]]; then
    .venv-agent/bin/playwright install chromium
fi
