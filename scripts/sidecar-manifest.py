#!/usr/bin/env python3
"""Maintain and validate the pinned Sidecar release in sidecar-versions.json.

  bump <commit>  Pin latest_stable, sidecar.url and sidecar.sha256 to the
                 pve-sensors-api.py of <commit>.
  check          Validate the manifest against the git history (used by CI).

The pinned commit must already be on the official main branch (--main-ref,
default origin/main). Release flow: merge the Sidecar change first, then pin
its main commit in a separate commit or PR:

  git fetch origin && python3 scripts/sidecar-manifest.py bump origin/main

Once the manifest has a "sidecar" object, change latest_stable only through
bump: a hand-edited latest_stable that differs from the pinned file makes every
node download and reject the pinned file until the manifest is fixed.

Works offline on the local git history; run from a full clone.

"origin/main" is whatever the clone calls origin: in a fork it is the fork's
main. The authoritative check is the CI run on the upstream repository
(pull requests into it and pushes to its main).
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


def module_constant(source, name):
    """Value of a top-level NAME = <constant> or NAME: T = <constant>, else None."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            return value.value if isinstance(value, ast.Constant) else None
    return None


def sidecar_version(source):
    value = module_constant(source, "SIDECAR_VERSION")
    if isinstance(value, str) and VERSION_RE.fullmatch(value):
        return value
    raise ManifestError(f"SIDECAR_VERSION missing or not x.y.z: {value!r}")


def loopback_health_path(source):
    return module_constant(source, "LOOPBACK_HEALTH_PATH")


def require_on_main(commit, main_ref):
    # A commit that is only reachable from a PR or fork may disappear or never be
    # served under the official repository's raw URL.
    git("rev-parse", "--verify", f"{main_ref}^{{commit}}")
    result = subprocess.run(
        ["git", "-C", str(ROOT), "merge-base", "--is-ancestor", commit, main_ref],
        capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise ManifestError(
            f"commit {commit} is not on {main_ref}; merge the Sidecar change first, "
            "then pin a commit from main"
        )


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
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ManifestError(f"Cannot read {MANIFEST_PATH}: {err}") from err
    if not isinstance(manifest, dict):
        raise ManifestError(f"{MANIFEST_PATH} must contain a JSON object")
    version = manifest.get("schema_version")
    # bool is a subclass of int: reject `true` explicitly
    if type(version) is not int or version != 1:
        raise ManifestError("schema_version must be the integer 1")
    return manifest


def bump(commit, main_ref):
    full = git("rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
    require_on_main(full, main_ref)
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


def check(main_ref):
    manifest = load_manifest()
    latest = manifest.get("latest_stable")
    if not isinstance(latest, str) or not VERSION_RE.fullmatch(latest):
        raise ManifestError("latest_stable must be a x.y.z version")

    try:
        head_version = sidecar_version((ROOT / SIDECAR_REPO_PATH).read_text(encoding="utf-8"))
    except ManifestError as err:
        # A development version on main is fine; it is just never pinned.
        print(f"Warning: {SIDECAR_REPO_PATH}: {err}, skipping comparison with latest_stable")
        head_version = None
    if head_version and tuple(map(int, head_version.split("."))) < tuple(map(int, latest.split("."))):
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

    require_on_main(match.group("commit"), main_ref)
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
    parser.add_argument(
        "--main-ref", default="origin/main",
        help="ref of the official main branch (default: origin/main)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    bump_parser = sub.add_parser("bump", help="pin the Sidecar of a commit")
    bump_parser.add_argument("commit")
    sub.add_parser("check", help="validate the manifest")
    args = parser.parse_args(argv)
    try:
        if args.command == "bump":
            bump(args.commit, args.main_ref)
        else:
            check(args.main_ref)
    except (ManifestError, SyntaxError, UnicodeError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
