#!/bin/sh
set -eu

repos="$HOME/repos"
owner=someonee12345678-hue

missing_packages() {
    for pair in git:git python3:python gh:gh curl:curl termux-wake-lock:termux-tools; do
        if ! command -v "${pair%:*}" >/dev/null 2>&1; then
            printf '%s\n' "${pair#*:}"
        fi
    done
}

has_repo() {
    [ -d "$repos/$1/.git" ] || [ -f "$repos/$1/.git" ]
}

signed_in() {
    command -v gh >/dev/null 2>&1 && gh auth status --hostname github.com >/dev/null 2>&1
}

check_phone() {
    missing_packages | while IFS= read -r package; do
        printf 'Missing Termux package: %s\n' "$package"
    done
    for repo in apccs Opencode-; do
        if ! has_repo "$repo"; then printf 'Missing repo: %s\n' "$repos/$repo"; fi
    done
    if ! signed_in; then printf '%s\n' 'Missing gh sign-in'; fi
    if packages=$(pm list packages -3 2>/dev/null) && [ -n "$packages" ]; then
        if ! printf '%s\n' "$packages" | grep -Eiq 'folder[._-]?agent|deepseek[._-]?(phone[._-]?)?bridge'; then
            printf '%s\n' 'Folder Agent app not detected among packages visible to Termux'
        fi
    else
        printf '%s\n' 'Folder Agent app could not be checked'
    fi
    if [ ! -d "$HOME/llm-qwen4" ] ||
        [ -z "$(find "$HOME/llm-qwen4" -type f -iname '*.gguf' -print -quit)" ]; then
        printf 'Missing GGUF models in %s\n' "$HOME/llm-qwen4"
    fi
    if [ ! -f "$repos/deepseek-github-bridge/bridge.py" ] &&
        [ ! -f "$HOME/deepseek-github-bridge/bridge.py" ]; then
        printf '%s\n' 'Phone runner (deepseek-github-bridge/bridge.py) not found in the usual locations'
    fi
}

case "${1:-}" in
    --check) [ "$#" -eq 1 ] || exit 2; check_phone; exit 0 ;;
    '') [ "$#" -eq 0 ] || exit 2 ;;
    *) printf 'Usage: sh %s [--check]\n' "$0" >&2; exit 2 ;;
esac

missing=$(missing_packages)
if [ -n "$missing" ]; then
    # Package names come only from the fixed list above.
    # shellcheck disable=SC2086
    pkg install -y $missing
fi
mkdir -p "$repos"
if ! signed_in; then printf '%s\n' 'Run gh auth login to sign in to GitHub.'; fi
for repo in apccs Opencode-; do
    if has_repo "$repo"; then
        git -C "$repos/$repo" pull --ff-only
    else
        git clone "https://github.com/$owner/$repo.git" "$repos/$repo"
    fi
done

port=$(PYTHONPATH="$repos/apccs/code" python3 - <<'PY'
import json
from pathlib import Path
from apccs_mission_server import DEFAULT_PORT

path = Path.home() / ".apccs_mission.json"
settings = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
port = int(settings.get("port", DEFAULT_PORT))
if not 1 <= port <= 65535:
    raise SystemExit("Set a Mission Control port between 1 and 65535.")
print(port)
PY
)
address="http://127.0.0.1:$port/"
if curl --noproxy '*' -fsS --max-time 2 "${address}prior-art.html" | grep -Fq '<title>Has this been made before?</title>'; then
    printf 'Mission Control is running at %s\n' "$address"
    exit 0
fi
printf 'Starting Mission Control at %s\n' "$address"
exec sh "$repos/apccs/scripts/termux_start_mission.sh"
