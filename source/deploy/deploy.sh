#!/usr/bin/env bash
# Thin wrapper only. The supported deploy path is `python -m fleet deploy source`: it uses
# the shared pi_common SSH layer (host-key pinning, exit-code checks, timeouts,
# LF-normalized SFTP), installs the env file with mode 0600 and reports health.
#
# The old scp-based implementation diverged from the Python driver (bare sudo,
# no __pycache__ exclusion, no CRLF normalization, silent empty env file), so it
# was removed rather than kept in sync by hand.
set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${DEPLOY_DIR}/../.." && pwd)"

if [ -x "${ROOT_DIR}/.venv/bin/python" ]; then
  PYTHON="${ROOT_DIR}/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON="$(command -v python3)"
else
  echo "No Python interpreter found. Create .venv and install requirements.txt." >&2
  exit 1
fi

exec "${PYTHON}" "${ROOT_DIR}/deploy_bt_source.py" "$@"
