#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -x .venv-agent/bin/python || ! -d .jobnavigator/.git ]] ||
   [[ $(git -C .jobnavigator rev-parse HEAD) != "$(cat .jobnavigator-revision)" ]]; then
    echo 'Run bash scripts/bootstrap.sh first.' >&2
    exit 1
fi
# Never inherit a database, credentials, dotenv file or browser profile.
home=$(mktemp -d)
trap 'rm -rf -- "$home"' EXIT
run_tests() {
    env -i HOME="$home" PATH="$PWD/.venv-agent/bin:$PATH" PYTHONPATH="$PWD/.jobnavigator:$PWD" \
        XDG_RUNTIME_DIR="$home" PYTHON_DOTENV_DISABLED=1 MT_STRICT=1 \
        PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" \
        CHROMIUM_PATH="${CHROMIUM_PATH:-}" \
        HTTP_PROXY=http://127.0.0.1:1 HTTPS_PROXY=http://127.0.0.1:1 NO_PROXY=127.0.0.1,localhost \
        python -m pytest -p no:cacheprovider -q --allow-unix-socket --allow-hosts=127.0.0.1,::1 "$@"
}
case "$*" in
    baseline)
        run_tests -p scripts.offline_dns -c .jobnavigator/pytest.ini .jobnavigator/backend/tests -m 'not live' --disable-warnings
        ;;
    local)
        run_tests tests
        ;;
    daily)
        run_tests tests/test_daily.py
        ;;
    "stage 1")
        run_tests tests/test_stage1.py
        ;;
    *)
        echo "Supported checks: baseline | stage 1 | daily | local. Later gates are pending." >&2
        exit 2 ;;
esac
