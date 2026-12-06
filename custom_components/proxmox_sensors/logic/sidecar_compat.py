"""Version and capability requirements for the optional PVE sidecar."""

import re


MIN_SIDECAR_VERSION = "1.0.0"
REQUIRED_CAPABILITY = "smart-disk"


def assess_version(payload, requires_smart_disk):
    if not isinstance(payload, dict):
        return "invalid"
    version = payload.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return "invalid"
    capabilities = payload.get("capabilities")
    if not isinstance(capabilities, list) or not all(
        isinstance(item, str) for item in capabilities
    ):
        return "invalid"
    if tuple(map(int, version.split("."))) < tuple(
        map(int, MIN_SIDECAR_VERSION.split("."))
    ):
        return "outdated"
    if requires_smart_disk and REQUIRED_CAPABILITY not in capabilities:
        return "outdated"
    return "compatible"


def sync_sidecar_repair(hass, issue_registry, domain, entry_id, node, status, active):
    """Change a node's repair only on a demonstrated compatibility transition."""
    issue_id = f"sidecar_incompatible_{entry_id}"
    if status in ("outdated", "legacy_incompatible") and active is not True:
        issue_registry.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            severity=issue_registry.IssueSeverity.WARNING,
            translation_key="sidecar_incompatible",
            translation_placeholders={"node": str(node)},
            learn_more_url="https://github.com/Javisen/proxmox_sensors/blob/main/docs/en/01-install-sensors.md",
        )
        return True
    if status in ("compatible", "legacy_compatible") and active is not False:
        issue_registry.async_delete_issue(hass, domain, issue_id)
        return False
    return active
