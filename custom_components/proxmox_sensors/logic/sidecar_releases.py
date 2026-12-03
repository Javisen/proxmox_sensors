"""Validate the independently published Sidecar release manifest."""

import re


KNOWN_STABLE_VERSION = "1.0.0"


def latest_stable_version(payload):
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("Invalid Sidecar release manifest schema")
    version = payload.get("latest_stable")
    if version is not None and (
        not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)
    ):
        raise ValueError("Invalid stable Sidecar version")
    return version


def sidecar_update_available(installed, latest):
    if not installed or not latest:
        return False
    if installed == "Legacy":
        return True
    if not re.fullmatch(r"\d+\.\d+\.\d+", installed):
        return False
    return tuple(map(int, latest.split("."))) > tuple(map(int, installed.split(".")))
