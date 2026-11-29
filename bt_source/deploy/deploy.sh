#!/usr/bin/env bash
set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${DEPLOY_DIR}/.." && pwd)"
SECRETS_FILE="${DEPLOY_DIR}/secrets.env"

if [ ! -f "${SECRETS_FILE}" ]; then
  echo "Missing ${SECRETS_FILE}. Copy secrets.env.example to secrets.env first." >&2
  exit 1
fi

set -a
# shellcheck source=/dev/null
source "${SECRETS_FILE}"
set +a

PI_PORT="${PI_PORT:-22}"
PI_USER="${PI_USER:-admin}"
SSH_OPTS=(-p "${PI_PORT}" -o StrictHostKeyChecking=accept-new)
SCP_OPTS=(-P "${PI_PORT}" -o StrictHostKeyChecking=accept-new)
if [ -n "${PI_SSH_KEY:-}" ]; then
  SSH_OPTS+=(-i "${PI_SSH_KEY}")
  SCP_OPTS+=(-i "${PI_SSH_KEY}")
fi

TMP_ENV="$(mktemp)"
trap 'rm -f "${TMP_ENV}"' EXIT
grep -E '^BLUESPIN_' "${SECRETS_FILE}" >"${TMP_ENV}" || true

TARGET="${PI_USER}@${PI_HOST}"
ssh "${SSH_OPTS[@]}" "${TARGET}" "rm -rf ~/bluespin-pi && mkdir -p ~/bluespin-pi"
scp "${SCP_OPTS[@]}" -r \
  "${ROOT_DIR}/bluespin_pi" \
  "${ROOT_DIR}/scripts" \
  "${ROOT_DIR}/systemd" \
  "${ROOT_DIR}/pyproject.toml" \
  "${TARGET}:~/bluespin-pi/"
scp "${SCP_OPTS[@]}" "${TMP_ENV}" "${TARGET}:~/bluespin-pi/bluespin.env"
ssh "${SSH_OPTS[@]}" "${TARGET}" \
  "chmod +x ~/bluespin-pi/scripts/install.sh && sudo mkdir -p /etc/bluespin && sudo mv ~/bluespin-pi/bluespin.env /etc/bluespin/bluespin.env && sudo chmod 0600 /etc/bluespin/bluespin.env && sudo bash ~/bluespin-pi/scripts/install.sh"
