#!/usr/bin/env bash
set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/Javisen/proxmox_sensors/main/scripts"
SIDECAR_PATH="/usr/local/bin/pve-sensors-api.py"
CONFIG_DIR="/etc/proxmox-sensors"
CONFIG_PATH="${CONFIG_DIR}/sidecar.conf"
SERVICE_PATH="/etc/systemd/system/pve-sensors.service"
UPDATER_PATH="/usr/local/sbin/pve-sensors-update"
UPDATE_SERVICE_PATH="/etc/systemd/system/pve-sensors-update.service"
UPDATE_TIMER_PATH="/etc/systemd/system/pve-sensors-update.timer"
# Shared with pve-sensors-update so installer and updater never overlap.
LOCK_PATH="/run/pve-sensors-update.lock"
# Written by pve-sensors-update while an update is in progress.
PENDING_PATH="/var/lib/pve-sensors-update/pending"

if [[ ${EUID} -ne 0 ]]; then
  echo "This installer must be run as root."
  exit 1
fi

echo "Proxmox Extended Sensors - Hardware Sidecar installer"
echo

# Check the unit file written by this installer directly. A pipe into `grep -q`
# can fail under pipefail (SIGPIPE, exit 141) and miss an existing install.
if [[ -f "${SERVICE_PATH}" ]]; then
  echo "Existing Sidecar installation detected."
fi

echo
echo "Enter the Home Assistant IP address(es) allowed to access the Sidecar."
echo "Use commas to separate multiple addresses."
echo "Example: 192.168.1.50,192.168.1.60"

# The IP prompt needs an interactive stdin. With `curl ... | bash`, stdin is the
# script itself, so `read` would consume script lines instead of user input.
if [[ ! -t 0 ]]; then
  echo "Error: stdin is not a terminal. Run the installer interactively, e.g.:" >&2
  echo "  bash <(curl -fsSL ${REPO_RAW}/install-sidecar.sh)" >&2
  exit 1
fi

# Read existing ALLOWED_IPS from sidecar.conf as default (parsed, not sourced)
DEFAULT_IPS=""
if [[ -r "${CONFIG_PATH}" ]]; then
  DEFAULT_IPS="$(sed -n 's/^[[:space:]]*ALLOWED_IPS[[:space:]]*=[[:space:]]*//p' "${CONFIG_PATH}" \
    | tail -n1 | tr -d "\"' \r")"
  if [[ -n "${DEFAULT_IPS}" ]]; then
    echo "Current value from ${CONFIG_PATH}: ${DEFAULT_IPS}"
    echo "Press Enter to keep it, or edit the line."
  fi
fi

while true; do
  # -e: use readline, -i: pre-fill the editable input line with the default
  read -r -e -i "${DEFAULT_IPS}" -p "Allowed IP(s): " ALLOWED_INPUT
  # Empty input falls back to the default (safety net if -i has no effect)
  ALLOWED_INPUT="${ALLOWED_INPUT:-${DEFAULT_IPS}}"
  if python3 - "${ALLOWED_INPUT}" <<'PY'
import ipaddress
import sys

raw = sys.argv[1]
items = [item.strip() for item in raw.split(",") if item.strip()]
if not items:
    raise SystemExit(1)
for item in items:
    ipaddress.ip_address(item)
PY
  then
    break
  fi
  echo "Invalid IP list. Please try again."
done

# Opt-in automatic updates, disabled unless explicitly enabled.
DEFAULT_AUTO_UPDATE="n"
case "$(sed -n 's/^[[:space:]]*AUTO_UPDATE[[:space:]]*=[[:space:]]*//p' "${CONFIG_PATH}" 2>/dev/null \
  | tail -n1 | tr -d "\"' \r" | tr '[:upper:]' '[:lower:]')" in
  1|true|yes|on) DEFAULT_AUTO_UPDATE="y" ;;
esac
echo
echo "Automatic updates install new stable Sidecar releases from the official"
echo "repository (SHA-256 verified, automatic rollback on failure)."
if [[ "${DEFAULT_AUTO_UPDATE}" == "y" ]]; then
  AUTO_UPDATE_PROMPT="Enable automatic updates? [Y/n]: "
else
  AUTO_UPDATE_PROMPT="Enable automatic updates? [y/N]: "
fi
while true; do
  # Empty input keeps the current setting (default: disabled).
  read -r -p "${AUTO_UPDATE_PROMPT}" AUTO_UPDATE_INPUT
  case "$(echo "${AUTO_UPDATE_INPUT:-${DEFAULT_AUTO_UPDATE}}" | tr '[:upper:]' '[:lower:]')" in
    y|yes) AUTO_UPDATE="true"; break ;;
    n|no) AUTO_UPDATE="false"; break ;;
  esac
  echo "Please answer y or n."
done

exec 9>"${LOCK_PATH}"
if ! flock -w 120 9; then
  echo "Another Sidecar update or installation is still running. Try again later." >&2
  exit 1
fi

if ! command -v sensors >/dev/null 2>&1; then
  echo "Installing lm-sensors for the /sensors endpoint..."
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y lm-sensors
fi

install -d -m 0755 "${CONFIG_DIR}"
# Set only ALLOWED_IPS and AUTO_UPDATE, keep every other line (e.g. SMART_*).
python3 - "${CONFIG_PATH}" "${ALLOWED_INPUT// /}" "${AUTO_UPDATE}" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
values = {"ALLOWED_IPS": sys.argv[2], "AUTO_UPDATE": sys.argv[3]}
lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
lines = [line for line in lines if line.strip().split("=", 1)[0].strip() not in values]
lines.extend(f"{key}={value}" for key, value in values.items())
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
chmod 0644 "${CONFIG_PATH}"

# Download a Python script to a temp file next to DEST, check its syntax,
# then replace DEST atomically.
DOWNLOAD_TMP=""
trap 'if [[ -n "${DOWNLOAD_TMP}" ]]; then rm -f -- "${DOWNLOAD_TMP}"; fi' EXIT
download_script() {
  local name="$1" dest="$2"
  DOWNLOAD_TMP="$(mktemp "${dest}.XXXXXX")"
  curl -fsSL "${REPO_RAW}/${name}" -o "${DOWNLOAD_TMP}"
  python3 -c 'import ast, pathlib, sys; ast.parse(pathlib.Path(sys.argv[1]).read_text())' "${DOWNLOAD_TMP}"
  chmod 0755 "${DOWNLOAD_TMP}"
  mv -f -- "${DOWNLOAD_TMP}" "${dest}"
  DOWNLOAD_TMP=""
}

echo "Downloading Sidecar..."
download_script pve-sensors-api.py "${SIDECAR_PATH}"

echo "Downloading updater..."
install -d -m 0755 "$(dirname "${UPDATER_PATH}")"
download_script pve-sensors-update.py "${UPDATER_PATH}"

cat > "${SERVICE_PATH}" <<'EOF'
[Unit]
Description=PVE Sensors API
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/bin/pve-sensors-api.py
Restart=always
RestartSec=10s

NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

# The updater runs in its own oneshot unit, so the API daemon keeps its
# hardening and never gets write access to /usr.
cat > "${UPDATE_SERVICE_PATH}" <<'EOF'
[Unit]
Description=PVE Sensors Sidecar automatic update
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /usr/local/sbin/pve-sensors-update
# 3: temporary problem (source unreachable, installer running), retried next run
SuccessExitStatus=3
StateDirectory=pve-sensors-update

NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectHome=yes
ProtectSystem=full
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
ReadWritePaths=/usr/local/bin
EOF

cat > "${UPDATE_TIMER_PATH}" <<'EOF'
[Unit]
Description=Daily check for PVE Sensors Sidecar updates

[Timer]
OnCalendar=daily
RandomizedDelaySec=6h
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable pve-sensors.service >/dev/null
systemctl restart pve-sensors.service
if [[ "${AUTO_UPDATE}" == "true" ]]; then
  systemctl enable --now pve-sensors-update.timer >/dev/null
else
  systemctl disable --now pve-sensors-update.timer >/dev/null 2>&1 || true
fi

sleep 1
if systemctl is-active --quiet pve-sensors.service; then
  # A fresh install supersedes any interrupted automatic update.
  rm -f -- "${PENDING_PATH}"
  echo
  echo "Sidecar installed/updated successfully."
  echo "Allowed IP(s): ${ALLOWED_INPUT// /}"
  echo "Listening port: 9000"
  echo "Sidecar version: $(python3 "${SIDECAR_PATH}" --version)"
  echo "Automatic updates: ${AUTO_UPDATE}"
else
  echo
  echo "Sidecar failed to start."
  systemctl --no-pager -l status pve-sensors.service || true
  exit 1
fi
