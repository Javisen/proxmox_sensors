#!/usr/bin/env python3
"""Maintain and validate the pinned Sidecar release in sidecar-versions.json.

  bump <commit>  Pin latest_stable, sidecar.url and sidecar.sha256 to the
                 pve-sensors-api.py of <commit> (must be on the official repo).
  check          Validate the manifest against the git history (used by CI).

Works offline on the local git history; run from a full clone.
"""

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_URL_PREFIX = "https://raw.githubusercontent.com/Javisen/proxmox_sensors/"
SIDECAR_REPO_PATH = "scripts/pve-sensors-api.py"
SIDECAR_URL_RE = re.compile(
    re.escape(REPO_URL_PREFIX) + r"(?P<commit>[0-9a-f]{40})/" + re.escape(SIDECAR_REPO_PATH)
)
VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "scripts" / "sidecar-versions.json"


class ManifestError(Exception):
    pass


def git(*args):
    result = subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, check=False
    )
    if result.returncode != 0:
        raise ManifestError(
            f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout


def sidecar_version(source):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SIDECAR_VERSION" for t in node.targets
        ):
            value = getattr(node.value, "value", None)
            if isinstance(value, str) and VERSION_RE.fullmatch(value):
                return value
    raise ManifestError("SIDECAR_VERSION not found")


def loopback_health_path(source):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "LOOPBACK_HEALTH_PATH" for t in node.targets
        ):
            return getattr(node.value, "value", None)
    return None


def check_updatable(source, label):
    # pve-sensors-update verifies the restarted service through this loopback
    # request. A Sidecar without it answers 403, so every update would roll back.
    if loopback_health_path(source) != "/health?compat=1":
        raise ManifestError(
            f"{label} has no loopback /health?compat=1 access; "
            "auto-updates to it would always roll back"
        )


def sidecar_at(commit):
    return git("show", f"{commit}:{SIDECAR_REPO_PATH}")


def load_manifest():
    try:
        return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ManifestError(f"Cannot read {MANIFEST_PATH}: {err}") from err


def bump(commit):
    full = git("rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
    data = sidecar_at(full)
    source = data.decode("utf-8")
    version = sidecar_version(source)
    check_updatable(source, f"Sidecar at {full}")
    manifest = load_manifest()
    manifest["latest_stable"] = version
    manifest["sidecar"] = {
        "url": f"{REPO_URL_PREFIX}{full}/{SIDECAR_REPO_PATH}",
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Pinned Sidecar {version} to {full}")
    print("Make sure this commit is pushed to Javisen/proxmox_sensors before publishing.")


def check():
    manifest = load_manifest()
    if manifest.get("schema_version") != 1:
        raise ManifestError("schema_version must be 1")
    latest = manifest.get("latest_stable")
    if not isinstance(latest, str) or not VERSION_RE.fullmatch(latest):
        raise ManifestError("latest_stable must be a x.y.z version")

    head_version = sidecar_version((ROOT / SIDECAR_REPO_PATH).read_text(encoding="utf-8"))
    if tuple(map(int, head_version.split("."))) < tuple(map(int, latest.split("."))):
        raise ManifestError(
            f"{SIDECAR_REPO_PATH} is {head_version}, older than latest_stable {latest}"
        )

    sidecar = manifest.get("sidecar")
    if sidecar is None:
        print(f"latest_stable {latest} OK, no pinned Sidecar release (auto-update inactive)")
        return
    if not isinstance(sidecar, dict):
        raise ManifestError("sidecar must be an object")
    match = SIDECAR_URL_RE.fullmatch(str(sidecar.get("url")))
    if not match:
        raise ManifestError(f"sidecar.url not allowed: {sidecar.get('url')!r}")
    sha256 = sidecar.get("sha256")
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise ManifestError("sidecar.sha256 must be 64 lowercase hex characters")

    data = sidecar_at(match.group("commit"))
    digest = hashlib.sha256(data).hexdigest()
    if digest != sha256:
        raise ManifestError(f"sidecar.sha256 mismatch: manifest {sha256}, file {digest}")
    pinned_source = data.decode("utf-8")
    check_updatable(pinned_source, "pinned Sidecar")
    pinned_version = sidecar_version(pinned_source)
    if pinned_version != latest:
        raise ManifestError(
            f"pinned Sidecar is {pinned_version}, latest_stable is {latest}"
        )
    print(f"Pinned Sidecar {latest} at {match.group('commit')} OK")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    bump_parser = sub.add_parser("bump", help="pin the Sidecar of a commit")
    bump_parser.add_argument("commit")
    sub.add_parser("check", help="validate the manifest")
    args = parser.parse_args(argv)
    try:
        if args.command == "bump":
            bump(args.commit)
        else:
            check()
    except (ManifestError, SyntaxError, UnicodeError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
