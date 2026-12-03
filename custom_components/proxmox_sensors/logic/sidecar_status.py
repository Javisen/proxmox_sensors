"""Sidecar health aggregation for the existing node diagnostic sensor."""


def overall_sidecar_status(health, compatibility=None):
    statuses = {item.get("status", "unknown") for item in health.values()}
    if compatibility in ("outdated", "legacy_incompatible"):
        return "degraded"
    if "error" in statuses:
        return "degraded" if "ok" in statuses else "error"
    if "unsupported" in statuses:
        return "degraded"
    if "ok" in statuses:
        return "ok"
    return "unknown"


def apply_endpoint_enablement(health, enabled):
    for endpoint, active in enabled.items():
        item = health[endpoint]
        if not active:
            item.update(status="disabled", error_type=None, last_error=None,
                        consecutive_failures=0)
        elif item["status"] == "disabled":
            item["status"] = "unknown"
