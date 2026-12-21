#!/usr/bin/env python3
"""Verify a signed, fixed-source Sidecar release manifest."""

import ast
import hashlib
import json
import re
import subprocess
from urllib.parse import urlsplit

MAX_MANIFEST_BYTES = 8192
MAX_ARTIFACT_BYTES = 1024 * 1024
RELEASE_FILES = (
    "pve-sensors-api.py", "pve-sensors-update.py", "sidecar_release.py",
    "pve-sensors-control.py", "pve-sensors-control-setup.py",
    "pve-sensors-control-renew.py", "pve-sensors-package-install.py", "install-sidecar.sh",
    "install-sidecar-updater.sh", "install-sidecar-control.sh",
    "configure-sidecar-auto-update.sh", "pve-sensors-update.service",
    "pve-sensors-update.timer", "pve-sensors-update.path",
    "pve-sensors-control.service", "pve-sensors-control-renew.service",
    "pve-sensors-control-renew.timer",
)
REVISION = re.compile(r"[0-9a-f]{40}")
ARTIFACT_PATH = re.compile(
    r"/Javisen/proxmox_sensors/[0-9a-f]{40}/scripts/pve-sensors-api\.py"
)
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
SHA256 = re.compile(r"[0-9a-f]{64}")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate manifest key")
        result[key] = value
    return result


def verify_manifest(manifest_bytes, signature_bytes, public_key_path):
    """Return the authenticated release descriptor or fail closed."""
    if not isinstance(manifest_bytes, bytes) or len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("Invalid manifest size")
    if not isinstance(signature_bytes, bytes) or len(signature_bytes) != 64:
        raise ValueError("Invalid Ed25519 signature size")
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as directory:
        manifest_path = Path(directory) / "manifest.json"
        signature_path = Path(directory) / "manifest.sig"
        manifest_path.write_bytes(manifest_bytes)
        signature_path.write_bytes(signature_bytes)
        return verify_manifest_file(manifest_path, signature_path, public_key_path)


def _parse_manifest(manifest_bytes):
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as err:
        raise ValueError("Invalid manifest JSON") from err
    if not isinstance(manifest, dict):
        raise ValueError("Invalid manifest schema")
    if manifest.get("schema_version") == 2:
        if set(manifest) != {"schema_version", "version", "revision", "files"}:
            raise ValueError("Invalid bundle manifest schema")
        if not isinstance(manifest["version"], str) or not VERSION.fullmatch(manifest["version"]):
            raise ValueError("Invalid release version")
        if not isinstance(manifest["revision"], str) or not REVISION.fullmatch(manifest["revision"]):
            raise ValueError("Invalid release revision")
        files = manifest["files"]
        if not isinstance(files, dict) or set(files) != set(RELEASE_FILES):
            raise ValueError("Invalid release file set")
        if any(not isinstance(digest, str) or not SHA256.fullmatch(digest) for digest in files.values()):
            raise ValueError("Invalid release file digest")
        return manifest
    if set(manifest) != {"schema_version", "version", "artifact_url", "sha256"} or manifest.get("schema_version") != 1:
        raise ValueError("Invalid manifest schema")
    version = manifest["version"]
    digest = manifest["sha256"]
    url = manifest["artifact_url"]
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError("Invalid release version")
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise ValueError("Invalid artifact digest")
    if not isinstance(url, str):
        raise ValueError("Invalid artifact URL")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "raw.githubusercontent.com"
        or not ARTIFACT_PATH.fullmatch(parts.path)
        or parts.query or parts.fragment
    ):
        raise ValueError("Artifact is not a commit-pinned official Sidecar")
    return manifest


def bundle_file_url(descriptor, name):
    if descriptor.get("schema_version") != 2 or name not in RELEASE_FILES:
        raise ValueError("Invalid release file")
    return (
        "https://raw.githubusercontent.com/Javisen/proxmox_sensors/"
        f"{descriptor['revision']}/scripts/{name}"
    )


def verify_bundle_file(name, content, descriptor):
    if name not in RELEASE_FILES or descriptor.get("schema_version") != 2:
        raise ValueError("Invalid release file")
    if not isinstance(content, bytes) or not (0 < len(content) <= MAX_ARTIFACT_BYTES):
        raise ValueError("Invalid release file size")
    if hashlib.sha256(content).hexdigest() != descriptor["files"][name]:
        raise ValueError("Release file digest mismatch")
    if name.endswith(".py"):
        try:
            tree = ast.parse(content.decode("utf-8"))
        except (UnicodeError, SyntaxError) as err:
            raise ValueError("Invalid release Python syntax") from err
        if name == "pve-sensors-api.py":
            versions = [
                node.value.value for node in tree.body
                if isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "SIDECAR_VERSION"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ]
            if versions != [descriptor["version"]]:
                raise ValueError("Sidecar artifact version mismatch")


def verify_manifest_file(manifest_path, signature_path, public_key_path):
    """Verify the exact manifest bytes before reading any of its fields."""
    from pathlib import Path

    manifest_path = Path(manifest_path)
    signature_path = Path(signature_path)
    raw = manifest_path.read_bytes()
    signature = signature_path.read_bytes()
    if not raw or len(raw) > MAX_MANIFEST_BYTES or len(signature) != 64:
        raise ValueError("Invalid signed manifest size")
    completed = subprocess.run(
        [
            "openssl", "pkeyutl", "-verify", "-rawin", "-pubin",
            "-inkey", str(public_key_path), "-in", str(manifest_path),
            "-sigfile", str(signature_path),
        ],
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        raise ValueError("Invalid manifest signature")
    return _parse_manifest(raw)


def verify_artifact(artifact_bytes, descriptor):
    """Check integrity, syntax and declared version without executing the artifact."""
    if not isinstance(artifact_bytes, bytes) or not (0 < len(artifact_bytes) <= MAX_ARTIFACT_BYTES):
        raise ValueError("Invalid Sidecar artifact size")
    if hashlib.sha256(artifact_bytes).hexdigest() != descriptor["sha256"]:
        raise ValueError("Sidecar artifact digest mismatch")
    try:
        tree = ast.parse(artifact_bytes.decode("utf-8"))
    except (UnicodeError, SyntaxError) as err:
        raise ValueError("Invalid Sidecar Python syntax") from err
    versions = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "SIDECAR_VERSION"
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    if versions != [descriptor["version"]]:
        raise ValueError("Sidecar artifact version mismatch")
