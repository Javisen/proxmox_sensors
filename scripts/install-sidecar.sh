#!/usr/bin/env bash
set -euo pipefail

# Release packaging replaces this marker with the separately held Ed25519 public key.
MANIFEST_URL='https://raw.githubusercontent.com/Javisen/proxmox_sensors/main/scripts/sidecar-update-manifest.json'
SIGNATURE_URL="${MANIFEST_URL}.sig"

if [[ ${EUID} -ne 0 || $# -ne 0 ]]; then
  echo 'Run the official Sidecar installation command as root without arguments.' >&2
  exit 1
fi
if [[ ! -t 0 ]]; then
  echo 'Run interactively with bash <(curl -fsSL OFFICIAL_INSTALLER_URL).' >&2
  exit 1
fi
for program in curl openssl python3 systemctl; do
  command -v "${program}" >/dev/null || { echo "Missing required program: ${program}" >&2; exit 1; }
done
umask 077
STAGE="$(mktemp -d /var/tmp/pve-sensors-release.XXXXXXXX)"
trap 'rm -rf -- "${STAGE}"' EXIT
cat > "${STAGE}/update-public.pem" <<'PEM'
__PES_RELEASE_PUBLIC_KEY_PEM__
PEM
if ! openssl pkey -pubin -in "${STAGE}/update-public.pem" -noout >/dev/null 2>&1; then
  echo 'The official release signing key has not been provisioned.' >&2
  exit 1
fi
curl --proto '=https' --tlsv1.2 --fail --silent --show-error --max-time 15 --max-filesize 8192 \
  "${MANIFEST_URL}" -o "${STAGE}/manifest.json"
curl --proto '=https' --tlsv1.2 --fail --silent --show-error --max-time 15 --max-filesize 64 \
  "${SIGNATURE_URL}" -o "${STAGE}/manifest.sig"
openssl pkeyutl -verify -rawin -pubin -inkey "${STAGE}/update-public.pem" \
  -in "${STAGE}/manifest.json" -sigfile "${STAGE}/manifest.sig" >/dev/null
python3 - "${STAGE}" <<'PY'
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import ssl
import sys
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, Request

stage = Path(sys.argv[1])
raw = (stage / 'manifest.json').read_bytes()
if not raw or len(raw) > 8192 or (stage / 'manifest.sig').stat().st_size != 64:
    raise SystemExit('Invalid signed release manifest size')

def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate release manifest key')
        result[key] = value
    return result

manifest = json.loads(raw, object_pairs_hook=unique)
if (not isinstance(manifest, dict) or manifest.get('schema_version') != 2
        or not re.fullmatch(r'[0-9a-f]{40}', str(manifest.get('revision', '')))
        or not isinstance(manifest.get('files'), dict)
        or not re.fullmatch(r'[0-9a-f]{64}', str(manifest['files'].get('sidecar_release.py', '')))):
    raise SystemExit('Invalid signed release descriptor')

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ValueError('Release download redirected')

opener = build_opener(NoRedirect, HTTPSHandler(context=ssl.create_default_context()))
base = ('https://raw.githubusercontent.com/Javisen/proxmox_sensors/'
        + manifest['revision'] + '/scripts/')

def download(name):
    url = base + name
    with opener.open(Request(url, headers={'User-Agent': 'PES-Sidecar-Installer'}), timeout=12) as response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError('Unexpected official release response')
        content = response.read(1024 * 1024 + 1)
    if not content or len(content) > 1024 * 1024:
        raise ValueError('Invalid release file size')
    if hashlib.sha256(content).hexdigest() != manifest['files'][name]:
        raise ValueError('Release file digest mismatch')
    (stage / name).write_bytes(content)
    return content

download('sidecar_release.py')
spec = importlib.util.spec_from_file_location('signed_sidecar_release', stage / 'sidecar_release.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
descriptor = release.verify_manifest_file(stage / 'manifest.json', stage / 'manifest.sig',
                                          stage / 'update-public.pem')
if descriptor.get('schema_version') != 2:
    raise SystemExit('A complete signed release is required')
for name in release.RELEASE_FILES:
    release.verify_bundle_file(name, (stage / name).read_bytes() if name == 'sidecar_release.py'
                               else download(name), descriptor)
PY
python3 "${STAGE}/pve-sensors-package-install.py"
