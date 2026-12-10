#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}"

export DISPLAY="${DISPLAY:-:0}"
if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
    USER_ID="$(id -u)"
    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${USER_ID}/bus"
fi

export PATH="${HOME}/.local/bin:${PATH}"

UV_BIN="$(command -v uv || echo "${HOME}/.local/bin/uv")"
if [[ -x "${UV_BIN}" ]]; then
    PYTHON_CMD=("${UV_BIN}" "run" "--no-dev" "python")
elif [[ -x "${SCRIPT_DIR}/.venv/bin/python" ]] && "${SCRIPT_DIR}/.venv/bin/python" -c "import yaml" &>/dev/null; then
    PYTHON_CMD=("${SCRIPT_DIR}/.venv/bin/python")
else
    PYTHON_CMD=("$(command -v python3 || echo "/usr/bin/python3")")
fi

echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] Starting Job Radar weekly discovery digest ==="

"${PYTHON_CMD[@]}" "${SCRIPT_DIR}/radar.py" discover digest --notify --obsidian "$@"

echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] Job Radar weekly discovery digest finished ==="
