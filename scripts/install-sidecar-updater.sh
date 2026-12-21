#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo 'Run the updater bootstrap locally as root.' >&2
  exit 1
fi
if [[ $# -ne 1 || ! -f $1 ]]; then
  echo 'Usage: install-sidecar-updater.sh TRUSTED_ED25519_PUBLIC_KEY.pem' >&2
  exit 1
fi

SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SIDECAR_PATH='/usr/local/bin/pve-sensors-api.py'
PUBLIC_KEY_PATH='/etc/proxmox-sensors/update-public.pem'

if [[ ! -f ${SIDECAR_PATH} || -L ${SIDECAR_PATH} ]]; then
  echo 'Install the normal Sidecar first; no monitor files were changed.' >&2
  exit 1
fi
if ! systemctl is-active --quiet pve-sensors.service; then
  echo 'The existing Sidecar service is not active; no monitor files were changed.' >&2
  exit 1
fi
if ! python3 "${SIDECAR_PATH}" --version >/dev/null; then
  echo 'The installed Sidecar did not report a version.' >&2
  exit 1
fi
KEY_INFO="$(openssl pkey -pubin -in "$1" -text -noout 2>/dev/null || true)"
if [[ ${KEY_INFO} != *ED25519* ]]; then
  echo 'The trusted public key is not Ed25519.' >&2
  exit 1
fi
if [[ -f ${PUBLIC_KEY_PATH} ]] && ! cmp -s -- "$1" "${PUBLIC_KEY_PATH}"; then
  echo 'A different release key is installed. Use the reviewed key-rotation procedure.' >&2
  exit 1
fi

python3 - "${SOURCE_DIR}/pve-sensors-update.py" "${SOURCE_DIR}/sidecar_release.py" <<'PY'
import ast
from pathlib import Path
import sys

for path in sys.argv[1:]:
    ast.parse(Path(path).read_text(encoding="utf-8"))
PY
install -d -m 0755 /etc/proxmox-sensors /usr/local/sbin
if [[ ! -e ${PUBLIC_KEY_PATH} ]]; then
  install -o root -g root -m 0644 -- "$1" "${PUBLIC_KEY_PATH}"
fi
install -o root -g root -m 0755 "${SOURCE_DIR}/pve-sensors-update.py" /usr/local/sbin/pve-sensors-update.py
install -o root -g root -m 0644 "${SOURCE_DIR}/sidecar_release.py" /usr/local/sbin/sidecar_release.py
install -o root -g root -m 0644 "${SOURCE_DIR}/pve-sensors-update.service" /etc/systemd/system/pve-sensors-update.service
install -o root -g root -m 0644 "${SOURCE_DIR}/pve-sensors-update.timer" /etc/systemd/system/pve-sensors-update.timer
install -o root -g root -m 0755 "${SOURCE_DIR}/configure-sidecar-auto-update.sh" /usr/local/sbin/configure-sidecar-auto-update.sh
systemctl daemon-reload

echo 'Updater installed. Sidecar monitoring, configuration and service were not changed.'
echo 'Automatic and remote updates remain disabled.'
