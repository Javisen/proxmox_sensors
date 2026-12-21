#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -ne 0 || $# -ne 1 || ( $1 != on && $1 != off ) ]]; then
  echo 'Usage as root: configure-sidecar-auto-update.sh on|off' >&2
  exit 1
fi
if [[ ! -f /etc/systemd/system/pve-sensors-update.service || ! -f /etc/systemd/system/pve-sensors-update.timer ]]; then
  echo 'Install the signed Sidecar updater first.' >&2
  exit 1
fi
if [[ $1 == on ]]; then
  systemctl enable --now pve-sensors-update.timer
  echo 'Automatic Sidecar update checks enabled.'
else
  systemctl disable --now pve-sensors-update.timer
  echo 'Automatic Sidecar update checks disabled.'
fi
