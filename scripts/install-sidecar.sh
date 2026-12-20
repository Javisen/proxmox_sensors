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

config_checksum() {
  sha256sum "${CONFIG_PATH}" 2>/dev/null | cut -d' ' -f1 || true
}
# Defaults below come from this state of sidecar.conf (rechecked under the lock).
CONFIG_SNAPSHOT="$(config_checksum)"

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

# The lock is private (0600): a lock file that other users can open could be
# held by them and block every update and installer run.
(umask 077 && : >>"${LOCK_PATH}")
chmod 0600 "${LOCK_PATH}"
exec 9>>"${LOCK_PATH}"
if ! flock -w 120 9; then
  echo "Another Sidecar update or installation is still running. Try again later." >&2
  exit 1
fi

# The prompts ran without the lock: refuse to apply answers based on a
# configuration that another installer run changed in the meantime.
if [[ "$(config_checksum)" != "${CONFIG_SNAPSHOT}" ]]; then
  echo "${CONFIG_PATH} was changed while you answered the prompts. Run the installer again." >&2
  exit 1
fi

if ! command -v sensors >/dev/null 2>&1; then
  echo "Installing lm-sensors for the /sensors endpoint..."
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y lm-sensors
fi

# Download and check both scripts before anything live is changed, so a failed
# download leaves the existing installation untouched.
STAGED=()
cleanup_staged() {
  local file
  for file in "${STAGED[@]}"; do rm -f -- "${file}"; done
}
trap cleanup_staged EXIT

stage_script() {  # $1 = file name in the repository, $2 = destination
  local name="$1" dest="$2"
  STAGED_FILE="$(mktemp "${dest}.XXXXXX")"
  STAGED+=("${STAGED_FILE}")
  curl -fsSL --proto '=https' --proto-redir '=https' "${REPO_RAW}/${name}" -o "${STAGED_FILE}"
  python3 -c 'import ast, pathlib, sys; ast.parse(pathlib.Path(sys.argv[1]).read_text())' "${STAGED_FILE}"
  if [[ -e "${dest}" ]]; then
    # Keep permissions and ownership an administrator may have restricted.
    chmod --reference="${dest}" "${STAGED_FILE}"
    chown --reference="${dest}" "${STAGED_FILE}"
  else
    chmod 0755 "${STAGED_FILE}"
  fi
}

echo "Downloading Sidecar and updater..."
install -d -m 0755 "$(dirname "${UPDATER_PATH}")"
stage_script pve-sensors-api.py "${SIDECAR_PATH}"
STAGED_SIDECAR="${STAGED_FILE}"
stage_script pve-sensors-update.py "${UPDATER_PATH}"
STAGED_UPDATER="${STAGED_FILE}"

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

mv -f -- "${STAGED_SIDECAR}" "${SIDECAR_PATH}"
mv -f -- "${STAGED_UPDATER}" "${UPDATER_PATH}"
STAGED=()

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
StateDirectoryMode=0700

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

EXPECTED_VERSION="$(python3 "${SIDECAR_PATH}" --version)"

running_version() {
  curl -s --noproxy '*' --max-time 3 --max-redirs 0 'http://127.0.0.1:9000/health?compat=1' \
    | python3 -c 'import json, sys; print(json.load(sys.stdin).get("version", ""))' 2>/dev/null || true
}

restart_count() {
  systemctl show -p NRestarts --value pve-sensors.service 2>/dev/null || true
}

sidecar_healthy() {
  systemctl is-active --quiet pve-sensors.service && [[ "$(running_version)" == "${EXPECTED_VERSION}" ]]
}

# The running service must report the installed version and stay up for a
# short stability window, the same check the updater uses.
sidecar_verified() {
  local i restarts
  for ((i = 0; i < 30; i++)); do
    if sidecar_healthy; then
      restarts="$(restart_count)"
      sleep 10
      sidecar_healthy && [[ -n "${restarts}" && "$(restart_count)" == "${restarts}" ]]
      return
    fi
    sleep 1
  done
  return 1
}

echo "Verifying the running Sidecar..."
if sidecar_verified; then
  # A verified fresh install supersedes any interrupted automatic update.
  rm -f -- "${PENDING_PATH}"
  echo
  echo "Sidecar installed/updated successfully."
  echo "Allowed IP(s): ${ALLOWED_INPUT// /}"
  echo "Listening port: 9000"
  echo "Sidecar version: ${EXPECTED_VERSION}"
  echo "Automatic updates: ${AUTO_UPDATE}"
else
  echo
  echo "Sidecar did not start or does not report version ${EXPECTED_VERSION}."
  if [[ -e "${PENDING_PATH}" ]]; then
    echo "An interrupted automatic update is still recorded in ${PENDING_PATH}."
  fi
  systemctl --no-pager -l status pve-sensors.service || true
  exit 1
fi
