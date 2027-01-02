#!/usr/bin/env bash
set -euo pipefail

# Installs systemd --user units for Fuzzy Journey NIFTY 50 daily 5m ingestion.
# Does NOT touch unrelated user timers/services and leaves the timer DISABLED
# unless --enable is explicitly passed after dry-run, tests, and live smoke pass.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
ENV_FILE="${ENV_FILE:-${REPO_ROOT}/.env}"
DATA_DIR="${DATA_DIR:-${REPO_ROOT}/data}"
UV_BIN="${UV_BIN:-$(command -v uv)}"
UNIT_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
ENABLE_TIMER=0

for arg in "$@"; do
  case "${arg}" in
    --enable) ENABLE_TIMER=1 ;;
    *) echo "Unknown argument: ${arg}" >&2; exit 2 ;;
  esac
done

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Error: ENV_FILE not found: ${ENV_FILE}" >&2
  exit 2
fi
if [[ -z "${UV_BIN}" || ! -x "${UV_BIN}" ]]; then
  echo "Error: uv binary not found." >&2
  exit 2
fi

mkdir -p "${UNIT_DIR}"
sed \
  -e "s|@REPO_ROOT@|${REPO_ROOT}|g" \
  -e "s|@ENV_FILE@|${ENV_FILE}|g" \
  -e "s|@DATA_DIR@|${DATA_DIR}|g" \
  -e "s|@UV_BIN@|${UV_BIN}|g" \
  "${SCRIPT_DIR}/fuzzy-journey-nifty50-daily.service.in" \
  > "${UNIT_DIR}/fuzzy-journey-nifty50-daily.service"

cp "${SCRIPT_DIR}/fuzzy-journey-nifty50-daily.timer" \
  "${UNIT_DIR}/fuzzy-journey-nifty50-daily.timer"

systemctl --user daemon-reload
if [[ "${ENABLE_TIMER}" -eq 1 ]]; then
  systemctl --user enable --now fuzzy-journey-nifty50-daily.timer
  echo "Installed and enabled fuzzy-journey-nifty50-daily.timer"
else
  echo "Installed fuzzy-journey-nifty50-daily.{service,timer} (DISABLED pending validation)."
fi
systemctl --user list-unit-files 'fuzzy-journey-nifty50-daily.*'
