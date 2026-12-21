#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo 'Usage as root: install-sidecar-control.sh [PORT] [--rotate-credentials]' >&2
  exit 1
fi
CONTROL_PORT=9443
ROTATE=0
if [[ $# -ge 1 && $1 =~ ^[0-9]+$ ]]; then
  CONTROL_PORT=$1
  shift
fi
if [[ $# -gt 1 ]]; then
  echo 'Usage as root: install-sidecar-control.sh [PORT] [--rotate-credentials]' >&2
  exit 1
fi
if [[ $# -eq 1 ]]; then
  if [[ $1 != --rotate-credentials ]]; then
    echo 'Usage as root: install-sidecar-control.sh [PORT] [--rotate-credentials]' >&2
    exit 1
  fi
  ROTATE=1
fi
if [[ ! ${CONTROL_PORT} =~ ^[0-9]+$ ]] || (( CONTROL_PORT < 1024 || CONTROL_PORT > 65535 || CONTROL_PORT == 9000 )); then
  echo 'The control port must be between 1024 and 65535 and distinct from monitoring port 9000.' >&2
  exit 1
fi
if [[ ! -f /etc/proxmox-sensors/update-public.pem || ! -f /usr/local/sbin/pve-sensors-update.py ]]; then
  echo 'Install the signed local updater first.' >&2
  exit 1
fi
if ! systemctl is-active --quiet pve-sensors.service; then
  echo 'The monitoring Sidecar must be active before control enrollment.' >&2
  exit 1
fi
SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ ! -f /etc/proxmox-sensors-control/control.json ]]; then
  python3 - "${CONTROL_PORT}" <<'PY'
import socket
import sys

with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    try:
        probe.bind(("0.0.0.0", int(sys.argv[1])))
    except OSError as err:
        raise SystemExit("Sidecar control port is already in use") from err
PY
fi
restore_credentials() {
  for name in cert.pem key.pem auth.key; do
    if [[ -f /etc/proxmox-sensors-control/${name}.previous ]]; then
      mv -f -- "/etc/proxmox-sensors-control/${name}.previous" "/etc/proxmox-sensors-control/${name}"
    fi
  done
  systemctl restart pve-sensors-control.service || true
}
if ! id -u pve-sensors-control >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin pve-sensors-control
fi

read -r -p 'Sidecar node IPv4 address for HTTPS control: ' NODE_IP
if [[ -z ${NODE_IP} ]]; then
  echo 'A node address is required.' >&2
  exit 1
fi

install -o root -g root -m 0755 "${SOURCE_DIR}/pve-sensors-control.py" /usr/local/sbin/pve-sensors-control.py
install -o root -g root -m 0755 "${SOURCE_DIR}/pve-sensors-control-setup.py" /usr/local/sbin/pve-sensors-control-setup.py
install -o root -g root -m 0755 "${SOURCE_DIR}/pve-sensors-control-renew.py" /usr/local/sbin/pve-sensors-control-renew.py
install -o root -g root -m 0644 "${SOURCE_DIR}/pve-sensors-control.service" /etc/systemd/system/pve-sensors-control.service
install -o root -g root -m 0644 "${SOURCE_DIR}/pve-sensors-control-renew.service" /etc/systemd/system/pve-sensors-control-renew.service
install -o root -g root -m 0644 "${SOURCE_DIR}/pve-sensors-control-renew.timer" /etc/systemd/system/pve-sensors-control-renew.timer
install -o root -g root -m 0644 "${SOURCE_DIR}/pve-sensors-update.path" /etc/systemd/system/pve-sensors-update.path

if [[ -f /etc/proxmox-sensors-control/control.json && ${ROTATE} -eq 0 ]]; then
  python3 /usr/local/sbin/pve-sensors-control-renew.py >/dev/null
fi
echo 'Copy the following one-time enrollment string into Home Assistant within 10 minutes:'
if (( ROTATE )); then
  python3 /usr/local/sbin/pve-sensors-control-setup.py "${NODE_IP}" "${CONTROL_PORT}" --rotate-credentials
else
  python3 /usr/local/sbin/pve-sensors-control-setup.py "${NODE_IP}" "${CONTROL_PORT}"
fi
systemctl daemon-reload
if ! systemctl enable --now pve-sensors-control.service pve-sensors-update.path pve-sensors-control-renew.timer >/dev/null; then
  if (( ROTATE )); then restore_credentials; fi
  echo 'Control service activation failed. Monitoring remains unchanged.' >&2
  exit 1
fi
if (( ROTATE )); then
  if ! systemctl restart pve-sensors-control.service; then
    restore_credentials
    echo 'Credential rotation failed; previous credentials were restored.' >&2
    exit 1
  fi
fi
if ! systemctl is-active --quiet pve-sensors-control.service || ! systemctl is-active --quiet pve-sensors-update.path; then
  if (( ROTATE )); then restore_credentials; fi
  echo 'Control service did not start. Monitoring remains unchanged.' >&2
  exit 1
fi
if (( ROTATE )); then
  rm -f -- /etc/proxmox-sensors-control/cert.pem.previous /etc/proxmox-sensors-control/key.pem.previous /etc/proxmox-sensors-control/auth.key.previous
fi
echo "Independent HTTPS control enabled on port ${CONTROL_PORT}. Monitoring remains on port 9000."
