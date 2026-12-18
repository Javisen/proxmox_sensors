#!/usr/bin/env python3
import copy
import json
import os
import subprocess
import re
import hashlib
import math
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import stat
import sys
from urllib.parse import parse_qs, urlsplit

CONFIG_PATH = "/etc/proxmox-sensors/sidecar.conf"
SAS_DEVICES = Path("/sys/class/sas_device")
SIDECAR_VERSION = "1.1.1"
SIDECAR_CAPABILITIES = ("smart-disk", "smart-extended")

# defaults for the optional SMART_* settings in sidecar.conf, see load_smart_settings()
SMART_CACHE_SECONDS = 300
SMART_BACKGROUND_REFRESH = False
SMART_STANDBY_PROTECT = True
SMART_FORCE_READ_HOURS = 0
SMART_SCAN_WORKERS = 2


def load_allowed_ips():
    """Load and validate the allowed client IP list from the sidecar config."""
    if not os.path.exists(CONFIG_PATH):
        raise RuntimeError(f"Missing sidecar configuration: {CONFIG_PATH}")

    allowed = []
    with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
        for raw_line in config_file:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == "ALLOWED_IPS":
                for item in value.split(","):
                    candidate = item.strip()
                    if not candidate:
                        continue
                    allowed.append(str(ipaddress.ip_address(candidate)))

    if not allowed:
        raise RuntimeError("ALLOWED_IPS is missing or empty")

    return frozenset(allowed)


def load_smart_settings():
    """Apply the optional SMART_* settings from the sidecar config.

    A bad value is logged and the default is kept, so a typo doesn't stop the service.
    """
    global SMART_CACHE_SECONDS, SMART_BACKGROUND_REFRESH, SMART_STANDBY_PROTECT
    global SMART_FORCE_READ_HOURS, SMART_SCAN_WORKERS

    found = {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
        for raw_line in config_file:
            line = raw_line.strip()
            if line.startswith("SMART_") and "=" in line:
                key, value = line.split("=", 1)
                found[key.strip()] = value.strip().strip("\"'")

    def number(key, default, low, high):
        if key not in found:
            return default
        try:
            value = int(found[key])
        except ValueError:
            value = None
        if value is None or not low <= value <= high:
            print(
                f"Ignoring {key}={found[key]}: expected a number from {low} to {high}"
            )
            return default
        return value

    def switch(key, default):
        value = found.get(key, "").lower()
        if value in ("on", "yes", "true", "1"):
            return True
        if value in ("off", "no", "false", "0"):
            return False
        if key in found:
            print(f"Ignoring {key}={found[key]}: expected on or off")
        return default

    SMART_CACHE_SECONDS = number("SMART_CACHE_SECONDS", SMART_CACHE_SECONDS, 0, 86400)
    SMART_BACKGROUND_REFRESH = switch(
        "SMART_BACKGROUND_REFRESH", SMART_BACKGROUND_REFRESH
    )
    SMART_STANDBY_PROTECT = switch("SMART_STANDBY_PROTECT", SMART_STANDBY_PROTECT)
    SMART_FORCE_READ_HOURS = number(
        "SMART_FORCE_READ_HOURS", SMART_FORCE_READ_HOURS, 0, 8760
    )
    SMART_SCAN_WORKERS = number("SMART_SCAN_WORKERS", SMART_SCAN_WORKERS, 1, 8)


def load_bay_map():
    """BAY_MAP as {(enclosure id or None, bay): label}."""
    mapping = {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as config_file:
        for raw_line in config_file:
            key, _, value = raw_line.partition("=")
            if key.strip() != "BAY_MAP":
                continue
            for item in filter(str.strip, value.strip().strip("\"'").split(",")):
                detected, _, label = item.rpartition(":")
                enclosure, _, bay = detected.strip().lower().rpartition("/")
                label = label.strip()
                if not bay.isdecimal() or not label:
                    print(f"Ignoring BAY_MAP entry {item.strip()}: expected bay:label")
                    continue
                mapping[enclosure or None, int(bay)] = (
                    int(label) if label.isdecimal() else label
                )
    return mapping


ALLOWED_IPS = None
BAY_MAP = {}

STORCLI_CANDIDATES = (
    "storcli64",
    "storcli",
    "/opt/MegaRAID/storcli/storcli64",
    "/usr/local/sbin/storcli64",
)
_hba_lock = threading.Lock()
_hba_temps = {}
_hba_next_refresh = 0.0
_hba_refreshing = False


def _controller_identities(payload):
    """Return only controllers with a unique, persistent hardware identifier."""
    controllers = payload.get("Controllers") if isinstance(payload, dict) else None
    if not isinstance(controllers, list):
        return {}
    found = {}
    used = set()
    for controller in controllers:
        if not isinstance(controller, dict):
            continue
        status = controller.get("Command Status")
        data = controller.get("Response Data")
        if not isinstance(status, dict) or not isinstance(data, dict):
            continue
        if status.get("Status") != "Success":
            continue
        index = status.get("Controller")
        basics = data.get("Basics")
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not isinstance(basics, dict)
        ):
            continue
        identity = next(
            (
                f"{field}:{value.strip().casefold()}"
                for field in ("SAS Address", "Serial Number")
                if isinstance(value := basics.get(field), str)
                and value.strip().casefold() not in ("", "n/a", "unknown", "none", "0")
                and set(value.strip()) != {"0"}
            ),
            None,
        )
        if identity is None or index in found or identity in used:
            return {}
        found[index] = identity
        used.add(identity)
    return found


def _controller_temperatures(output):
    found = {}
    controller = None
    for line in output.splitlines():
        match = re.match(r"^\s*Controller\s*=\s*(\d+)\s*$", line)
        if match:
            controller = int(match.group(1))
            continue
        status = re.match(r"^\s*Status\s*=\s*(\S+)", line)
        if status and status.group(1) != "Success":
            return {}
        match = re.search(
            r"ROC temperature\(Degree Celsius\)\s*(?:=\s*)?(-?\d+(?:\.\d+)?)\b",
            line,
        )
        if match and controller is not None:
            value = float(match.group(1))
            if controller in found or not math.isfinite(value) or not 1 < value < 145:
                return {}
            found[controller] = value
    return found


def _refresh_hba_temps():
    global _hba_temps, _hba_next_refresh, _hba_refreshing
    temperatures = {}
    try:
        binary = next(
            (
                path
                for candidate in STORCLI_CANDIDATES
                if (path := shutil.which(candidate))
            ),
            None,
        )
        if binary:
            metadata = subprocess.run(
                [binary, "/call", "show", "all", "J"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            readings = subprocess.run(
                [binary, "/call", "show", "temperature"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if metadata.returncode == 0 and readings.returncode == 0:
                identities = _controller_identities(json.loads(metadata.stdout))
                for index, value in _controller_temperatures(readings.stdout).items():
                    if identity := identities.get(index):
                        key = hashlib.sha256(identity.encode()).hexdigest()[:16]
                        temperatures[f"storcli-hba-{key}"] = {
                            "Adapter": "LSI/Broadcom HBA",
                            "ROC temperature": {"temp1_input": value},
                        }
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    finally:
        with _hba_lock:
            _hba_temps = temperatures
            _hba_next_refresh = time.monotonic() + 90
            _hba_refreshing = False


def _cached_hba_temps():
    global _hba_refreshing
    with _hba_lock:
        if not _hba_refreshing and time.monotonic() >= _hba_next_refresh:
            _hba_refreshing = True
            try:
                threading.Thread(target=_refresh_hba_temps, daemon=True).start()
            except RuntimeError:
                _hba_refreshing = False
        return dict(_hba_temps)


STANDBY = object()


def _read_sysfs(path):
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _disk_bay(device):
    """Bay number for a disk, read from sysfs so it can't wake the disk."""
    bay = enclosure = source = ""
    try:
        device = device.resolve(strict=True)
        slot = next(device.glob("enclosure_device:*"), None)
    except (OSError, RuntimeError):
        slot = None
    if slot:
        bay = _read_sysfs(slot / "slot")
        enclosure = _read_sysfs(slot / ".." / "id")
        source = "enclosure"
    if not bay.isdecimal():
        end_device = next(
            (part for part in reversed(device.parts) if part.startswith("end_device-")),
            None,
        )
        if end_device:
            bay = _read_sysfs(SAS_DEVICES / end_device / "bay_identifier")
            enclosure = _read_sysfs(SAS_DEVICES / end_device / "enclosure_identifier")
            # no expander means this is just the hba port, so it depends on the cabling
            expander = any(part.startswith("expander-") for part in device.parts)
            source = "backplane" if expander else "controller"
    if not bay.isdecimal():
        return {"bay": None, "bay_source": None, "enclosure": None}

    bay, enclosure = int(bay), enclosure.lower() or None
    label = BAY_MAP.get((enclosure, bay), BAY_MAP.get((None, bay)))
    if label is not None:
        bay, source = label, "custom"
    return {"bay": bay, "bay_source": source, "enclosure": enclosure}


def _standby_args():
    # no ",5" like /smart-disk uses: disks that can't report a power state still get read
    return ["-n", "standby,3"] if SMART_STANDBY_PROTECT else []


def _smart_devices():
    """(path, type) for every disk smartctl finds."""
    result = subprocess.run(
        ["smartctl", "--scan" if SMART_STANDBY_PROTECT else "--scan-open"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode != 0:
        raise RuntimeError("SMART device listing failed")
    devices = []
    for line in result.stdout.splitlines():
        parts = line.split("#", 1)[0].split()
        if not parts:
            continue
        if len(parts) < 3 or parts[1] != "-d" or not parts[0].startswith("/dev/"):
            raise ValueError("Invalid SMART device listing")
        device_type = parts[2]
        if device_type == "scsi" and Path(parts[0]).parent == Path("/dev"):
            try:
                vendor_path = Path("/sys/class/block") / Path(parts[0]).name / "device/vendor"
                vendor = vendor_path.read_text(encoding="ascii")
                if vendor.strip() == "ATA":
                    device_type = "sat"
            except (OSError, UnicodeError):
                pass
        devices.append((parts[0], device_type))
    return devices


def _read_disk(device, device_type, protect, timeout=10):
    """Parsed SMART data for one disk, STANDBY if it was asleep and left alone, or None."""
    standby = _standby_args() if protect else []
    try:
        base_cmd = ["smartctl", *standby, "-a", "-d", device_type]

        cmd_json = base_cmd + ["-j", device]
        result = subprocess.run(
            cmd_json, capture_output=True, text=True, timeout=timeout
        )
        if protect and result.returncode == 3:
            return STANDBY

        try:
            disk_info = json.loads(result.stdout)
        except (ValueError, TypeError):
            disk_info = None
        if isinstance(disk_info, dict) and any(
            key in disk_info
            for key in (
                "serial_number",
                "model_name",
                "smart_status",
                "ata_smart_attributes",
                "nvme_smart_health_information_log",
                "scsi_grown_defect_list",
                "scsi_error_counter_log",
            )
        ):
            return Handler._parse_smart_info(disk_info, result.returncode)

        cmd_info = ["smartctl", *standby, "-i", "-d", device_type, device]
        result_info = subprocess.run(
            cmd_info, capture_output=True, text=True, timeout=timeout
        )
        if protect and result_info.returncode == 3:
            return STANDBY
        if result_info.stdout.strip() and not result_info.returncode & 3:
            return Handler._parse_basic_info_text(
                result_info.stdout, result_info.returncode
            )

    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        pass

    return None


def scan_smart(previous, started_at):
    """Read every disk. previous is the last good scan, kept for disks that are asleep."""
    smart_data = {}
    now = time.time()

    def read(device):
        path, device_type = device
        record = previous.get(path.replace("/dev/", ""))
        last_read = (record or {}).get("last_read") or started_at
        force = (
            SMART_FORCE_READ_HOURS and now - last_read >= SMART_FORCE_READ_HOURS * 3600
        )
        return (
            _read_disk(path, device_type, SMART_STANDBY_PROTECT and not force),
            time.time(),
        )

    try:
        devices = _smart_devices()
        with ThreadPoolExecutor(max_workers=SMART_SCAN_WORKERS) as pool:
            infos = list(pool.map(read, devices))

        for (device, device_type), (disk_info, read_at) in zip(devices, infos):
            device_key = device.replace("/dev/", "")

            if disk_info is STANDBY:
                disk_info = dict(
                    previous.get(device_key)
                    or {
                        "model": "Unknown",
                        "smart_available": False,
                        "smart_passed": None,
                        "device_type": device_type,
                        "path": device,
                        "last_read": None,
                    }
                )
                disk_info["standby"] = True
                smart_data[device_key] = disk_info
            elif disk_info:
                disk_info["standby"] = False
                disk_info["last_read"] = read_at
                smart_data[device_key] = disk_info
            else:
                smart_data[device_key] = {
                    "model": "Device (no SMART)",
                    "smart_available": False,
                    "device_type": device_type,
                    "path": device,
                }
            smart_data[device_key].update(
                _disk_bay(Path("/sys/block", device_key, "device"))
            )

        return smart_data

    except Exception as e:
        return {"error": f"Scan failed: {str(e)}"}


class SmartCache:
    """One shared SMART scan for /smart, /smart-extended and /health."""

    # stays under the integration's 15s timeout for /smart
    COLD_WAIT_SECONDS = 10

    def __init__(self, scan):
        self._scan = scan
        self._lock = threading.Lock()
        self._data = None
        self._scanned_at = 0.0
        self._failed_at = None
        self._running = None
        self._started_at = time.time()

    def get(self):
        with self._lock:
            age = time.monotonic() - self._scanned_at
            data = self._data
            if data is not None and age < SMART_CACHE_SECONDS:
                # the background loop already keeps it fresh, don't add scans on top
                if age >= SMART_CACHE_SECONDS / 2 and not SMART_BACKGROUND_REFRESH:
                    self._start_scan()
                return self._copy(data)
            usable = data is not None and age < 3 * SMART_CACHE_SECONDS
            asked_at = time.monotonic()
            done = self._start_scan()

        # SMART_CACHE_SECONDS=0 means always scan live, however long it takes
        if done:
            done.wait(None if SMART_CACHE_SECONDS == 0 else self.COLD_WAIT_SECONDS)
        with self._lock:
            if self._data is not None and self._scanned_at >= asked_at:
                return self._copy(self._data)
        if usable and time.monotonic() - self._scanned_at < 3 * SMART_CACHE_SECONDS:
            return self._copy(data)
        if done and not done.is_set():
            return {"error": "SMART scan in progress, try again shortly"}
        return {"error": "SMART scan failed, will retry"}

    def run_forever(self):
        while True:
            with self._lock:
                done = self._start_scan()
            if done:
                done.wait()
            time.sleep(SMART_CACHE_SECONDS)

    def _start_scan(self):
        # caller holds the lock. joins a running scan instead of starting a second one
        if self._running:
            return self._running
        if (
            self._failed_at is not None
            and SMART_CACHE_SECONDS
            and time.monotonic() - self._failed_at < SMART_CACHE_SECONDS
        ):
            return None
        self._running = threading.Event()
        threading.Thread(
            target=self._run_scan, args=(self._running,), daemon=True
        ).start()
        return self._running

    def _run_scan(self, done):
        with self._lock:
            previous = self._data or {}
        try:
            data = self._scan(previous, self._started_at)
        except Exception:
            data = None
        with self._lock:
            if isinstance(data, dict) and "error" not in data:
                self._data = data
                self._scanned_at = time.monotonic()
                self._failed_at = None
            else:
                self._failed_at = time.monotonic()
            self._running = None
        done.set()

    @staticmethod
    def _copy(data):
        # deep copy because /smart-extended adds keys to it
        data = copy.deepcopy(data)
        now = time.time()
        for record in data.values():
            if isinstance(record, dict) and record.get("last_read"):
                record["data_age_seconds"] = int(now - record["last_read"])
        return data


class Handler(BaseHTTPRequestHandler):
    def _client_is_allowed(self):
        return self.client_address[0] in ALLOWED_IPS

    def _send_forbidden(self):
        payload = json.dumps({"error": "forbidden"})
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload.encode())))
        self.end_headers()
        self.wfile.write(payload.encode())

    def do_GET(self):
        if not self._client_is_allowed():
            self._send_forbidden()
            return
        if self.path == "/sensors":
            self._handle_sensors()
        elif self.path == "/smart":
            self._handle_smart()
        elif self.path.startswith("/smart-disk?"):
            self._handle_smart_disk()
        elif self.path == "/smart-extended":
            self._handle_smart_extended()
        elif self.path == "/memory":
            self._handle_memory()
        elif self.path == "/health" or self.path == "/health?compat=1":
            self._handle_health()
        elif self.path == "/mounts":
            self._handle_mounts()
        elif self.path == "/ksm":
            self._handle_ksm()
        else:
            self.send_response(404)
            self.end_headers()

    def _handle_sensors(self):
        """Handle lm-sensors data."""
        try:
            data = subprocess.check_output(["sensors", "-j"], timeout=5)
            hba = _cached_hba_temps()
            if hba:
                try:
                    sensors = json.loads(data)
                    if isinstance(sensors, dict) and not any(
                        chip.lower().startswith("mpt3sas") for chip in sensors
                    ):
                        for chip, values in hba.items():
                            if chip not in sensors:
                                sensors[chip] = values
                        data = json.dumps(sensors).encode()
                except (ValueError, TypeError):
                    pass
            self._send_json_response(data)
        except Exception as e:
            self._send_error_response(f"Error getting sensors: {e}")

    def _handle_smart(self):
        """Handle SMART data - optimized version."""
        try:
            smart_data = SMART_CACHE.get()
            self._send_json_response(json.dumps(smart_data))
        except Exception as e:
            self._send_error_response(f"Error getting SMART data: {e}")

    def _handle_smart_disk(self):
        """Query one inventory-selected block device, without a global scan."""
        query = parse_qs(urlsplit(self.path).query)
        paths = query.get("path", [])
        protect = query.get("protect", [])
        if len(paths) != 1 or protect not in (["0"], ["1"]):
            self._send_error_response("Invalid SMART disk request")
            return
        path = paths[0]
        if not re.fullmatch(r"/dev/[A-Za-z0-9_./-]+", path) or ".." in path.split("/"):
            self._send_error_response("Invalid block device path")
            return
        location = {}

        def reply(status, **extra):
            self._send_json_response(
                json.dumps({"status": status, **location, **extra})
            )

        try:
            device_stat = os.stat(path)
            if not stat.S_ISBLK(device_stat.st_mode):
                self._send_error_response("Path is not a block device")
                return
            use_sat = False
            try:
                sysfs_device = Path(
                    f"/sys/dev/block/{os.major(device_stat.st_rdev)}:{os.minor(device_stat.st_rdev)}"
                ).resolve(strict=True)
                location = _disk_bay(sysfs_device / "device")
                for parent in (sysfs_device, *sysfs_device.parents):
                    vendor = parent / "idVendor"
                    product = parent / "idProduct"
                    if vendor.is_file() and product.is_file():
                        use_sat = (
                            vendor.read_text(encoding="ascii").strip().lower() == "0bda"
                            and product.read_text(encoding="ascii").strip().lower()
                            == "9201"
                        )
                        break
            except (OSError, RuntimeError):
                pass
            if not use_sat and Path(path).parent == Path("/dev"):
                try:
                    vendor = (Path("/sys/class/block") / Path(path).name / "device/vendor").read_text(encoding="ascii")
                    use_sat = vendor.strip() == "ATA"
                except (OSError, UnicodeError):
                    pass
            command = ["smartctl"]
            if protect == ["1"]:
                command.extend(("-n", "standby,3,5"))
            if use_sat:
                command.extend(("-d", "sat"))
            command.extend(("-a", "-j", path))
            result = subprocess.run(command, capture_output=True, text=True, timeout=7)
            if protect == ["1"] and result.returncode in (3, 5):
                status = "standby" if result.returncode == 3 else "unsupported"
                reply(status)
                return
            try:
                raw = json.loads(result.stdout)
            except ValueError:
                raw = None
            smartctl_info = raw.get("smartctl") if isinstance(raw, dict) else None
            messages = (
                smartctl_info.get("messages")
                if isinstance(smartctl_info, dict)
                else None
            )
            unknown_usb_bridge = "Unknown USB bridge" in (result.stderr or "") or any(
                isinstance(message, dict)
                and isinstance(message.get("string"), str)
                and "Unknown USB bridge" in message["string"]
                for message in (messages if isinstance(messages, list) else [])
            )
            if (
                not use_sat
                and result.returncode
                and unknown_usb_bridge
                and not (
                    isinstance(raw, dict) and isinstance(raw.get("smart_status"), dict)
                )
            ):
                sat_command = command[:-3] + ["-d", "sat"] + command[-3:]
                result = subprocess.run(
                    sat_command, capture_output=True, text=True, timeout=7
                )
                if protect == ["1"] and result.returncode in (3, 5):
                    status = "standby" if result.returncode == 3 else "unsupported"
                    reply(status)
                    return
                raw = json.loads(result.stdout)
            if (
                not isinstance(raw, dict)
                or not isinstance(raw.get("smart_status"), dict)
                or type(raw["smart_status"].get("passed")) is not bool
            ):
                reply("error")
                return
            parsed = self._parse_smart_info(raw, result.returncode)
            reply("ok", data=parsed)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            reply("error")

    def _handle_smart_extended(self):
        """Extended SMART data with more details."""
        try:
            smart_data = self._get_smart_data_extended()
            self._send_json_response(json.dumps(smart_data))
        except Exception as e:
            self._send_error_response(f"Error: {e}")

    def _handle_memory(self):
        """Handle memory information from dmidecode."""
        try:
            cmd = ["dmidecode", "-t", "memory"]
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=10, check=False
            )

            if result.returncode != 0:
                self._send_error_response(f"dmidecode failed: {result.stderr}")
                return

            memory_data = []
            current_module = {}

            for line in result.stdout.split("\n"):
                if "Memory Device" in line and "Array" not in line:
                    if current_module:
                        memory_data.append(current_module)
                    current_module = {}

                if "Locator:" in line and "Bank" not in line:
                    current_module["locator"] = line.split(":", 1)[1].strip()
                elif (
                    line.strip().startswith("Size:")
                    and "No Module Installed" not in line
                ):
                    current_module["size"] = line.split(":", 1)[1].strip()
                elif "Type:" in line and "Unknown" not in line:
                    current_module["type"] = line.split(":", 1)[1].strip()
                elif (
                    "Speed:" in line
                    and "Configured" not in line
                    and "Unknown" not in line
                ):
                    current_module["speed"] = line.split(":", 1)[1].strip()
                elif "Configured Memory Speed:" in line:
                    current_module["configured_speed"] = line.split(":", 1)[1].strip()
                elif "Manufacturer:" in line and "NO DIMM" not in line:
                    current_module["manufacturer"] = line.split(":", 1)[1].strip()

            if current_module:
                memory_data.append(current_module)

            memory_data = [
                m
                for m in memory_data
                if m.get("size") and "No Module Installed" not in m.get("size", "")
            ]

            total_gb = 0
            for module in memory_data:
                size_str = module.get("size", "0")
                if "GB" in size_str:
                    total_gb += int(size_str.replace("GB", "").strip())
                elif "MB" in size_str:
                    total_gb += int(size_str.replace("MB", "").strip()) / 1024

            result_data = {
                "modules": memory_data,
                "total_modules": len(memory_data),
                "total_gb": round(total_gb, 1),
                "timestamp": subprocess.check_output(["date", "+%s"]).decode().strip(),
            }

            self._send_json_response(json.dumps(result_data, indent=2))

        except subprocess.TimeoutExpired:
            self._send_error_response("dmidecode timeout (10s)")
        except Exception as e:
            self._send_error_response(f"Error getting memory info: {e}")

    def _handle_health(self):
        """Return health status."""
        try:
            if self.path == "/health?compat=1":
                self._send_json_response(
                    json.dumps(
                        {
                            "version": SIDECAR_VERSION,
                            "capabilities": SIDECAR_CAPABILITIES,
                        }
                    )
                )
                return
            sensors_ok = self._check_sensors()
            smart_ok = self._check_smartctl()
            disks = self._get_disk_health_summary()

            health_data = {
                "status": (
                    "healthy"
                    if sensors_ok
                    and smart_ok
                    and disks["available"]
                    and not disks["failed"]
                    and not disks["unknown"]
                    else "degraded"
                ),
                "sensors": sensors_ok,
                "smartctl": smart_ok,
                "disks_working": disks["working"],
                "disks_failed": disks["failed"],
                "disks_total": disks["total"],
                "disks_unknown": disks["unknown"],
                "timestamp": subprocess.check_output(["date", "+%s"]).decode().strip(),
                "version": SIDECAR_VERSION,
                "capabilities": SIDECAR_CAPABILITIES,
            }
            self._send_json_response(json.dumps(health_data))
        except Exception as e:
            self._send_error_response(f"Error: {e}")

    def _handle_mounts(self):
        """Handle disk mount status via lsblk."""
        try:
            result = subprocess.run(
                ["lsblk", "-J", "-o", "NAME,SIZE,TYPE,MOUNTPOINT,FSTYPE,LABEL,UUID"],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode != 0:
                self._send_error_response(f"lsblk failed: {result.stderr}")
                return

            raw = json.loads(result.stdout)
            mounted = []
            unmounted = []

            def _walk(devices, parent=None):
                for dev in devices or []:
                    name = dev.get("name", "")
                    dtype = dev.get("type", "")
                    fstype = dev.get("fstype")
                    mountpoint = dev.get("mountpoint")

                    # Solo particiones y discos con filesystem
                    if dtype in ("part", "disk") and fstype:
                        entry = {
                            "name": name,
                            "size": dev.get("size"),
                            "fstype": fstype,
                            "mountpoint": mountpoint,
                            "label": dev.get("label"),
                            "parent": parent,
                        }
                        if mountpoint:
                            mounted.append(entry)
                        else:
                            unmounted.append(entry)

                    # Recursivo para children
                    _walk(dev.get("children", []), parent=name)

            _walk(raw.get("blockdevices", []))

            df_mounts = []

            try:
                df = subprocess.run(
                    ["df", "-h", "--output=source,target"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

                if df.returncode == 0:
                    lines = df.stdout.strip().split("\n")[1:]  # skip header

                    for line in lines:
                        parts = line.split()
                        if len(parts) >= 2:
                            source = parts[0]
                            target = parts[1]

                            if source.startswith(
                                ("tmpfs", "udev", "overlay", "efivarfs")
                            ):
                                continue

                            if target.startswith(("/run", "/sys", "/proc", "/dev")):
                                continue

                            if target in ("/", "/boot/efi", "/etc/pve"):
                                continue

                            df_mounts.append({"source": source, "target": target})

            except Exception:
                pass

            response = {
                "mounted": mounted,
                "unmounted": unmounted,
                "mounted_count": len(mounted),
                "unmounted_count": len(unmounted),
                "mount_points": df_mounts,
            }

            self._send_json_response(json.dumps(response))

        except Exception as e:
            self._send_error_response(f"Error getting mount info: {e}")

    def _handle_ksm(self):
        """Expose a fixed, read-only KSM snapshot without client-controlled commands."""
        base = Path("/sys/kernel/mm/ksm")
        fields = (
            "run",
            "pages_shared",
            "pages_sharing",
            "pages_unshared",
            "pages_volatile",
            "full_scans",
            "pages_to_scan",
            "sleep_millisecs",
        )
        payload = {"available": False, "error": None, "ksmtuned": {}}
        values = {}
        if base.is_dir():
            try:
                for field in fields:
                    values[field] = int(
                        (base / field).read_text(encoding="ascii").strip()
                    )
                payload.update(values)
                payload["available"] = True
                payload["page_size"] = os.sysconf("SC_PAGE_SIZE")
                # pages_sharing counts mappings beyond the first mapping per page.
                payload["memory_saved_bytes"] = (
                    values["pages_sharing"] * payload["page_size"]
                )
            except (OSError, ValueError):
                payload["error"] = "KSM counters are unavailable"
        else:
            payload["error"] = "KSM subsystem is unavailable"
        try:
            result = subprocess.run(
                [
                    "systemctl",
                    "show",
                    "ksmtuned",
                    "--property=LoadState,ActiveState,SubState,UnitFileState",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            payload["ksmtuned"] = dict(
                line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
            )
            if result.returncode and not payload["ksmtuned"]:
                payload["ksmtuned_error"] = "ksmtuned status is unavailable"
        except (OSError, subprocess.TimeoutExpired):
            payload["ksmtuned_error"] = "ksmtuned status is unavailable"
        self._send_json_response(json.dumps(payload))

    def _get_smart_data_extended(self):
        """Get extended SMART data with retry logic."""
        smart_data = SMART_CACHE.get()

        for disk_key in list(smart_data.keys()):
            disk = smart_data[disk_key]
            if (
                isinstance(disk, dict)
                and disk.get("smart_available")
                and not disk.get("standby")
            ):
                detailed = self._get_detailed_smart_attributes(f"/dev/{disk_key}")
                if detailed:
                    for field, value in detailed.items():
                        if smart_data[disk_key].get(field) is None:
                            smart_data[disk_key][field] = value

        return smart_data

    @staticmethod
    def _parse_smart_info(disk_info, returncode):
        smart_status = disk_info.get("smart_status")
        smart_status = smart_status if isinstance(smart_status, dict) else {}
        device = disk_info.get("device")
        device = device if isinstance(device, dict) else {}
        ata_attributes = disk_info.get("ata_smart_attributes")
        ata_attributes = ata_attributes if isinstance(ata_attributes, dict) else {}
        parsed = {
            "model": disk_info.get("model_name", "Unknown"),
            "serial": disk_info.get("serial_number", "Unknown"),
            "firmware": disk_info.get("firmware_version", "Unknown"),
            "capacity_gb": (
                round(disk_info["user_capacity"]["bytes"] / (1024**3), 1)
                if isinstance(disk_info.get("user_capacity"), dict)
                and type(disk_info["user_capacity"].get("bytes")) is int
                else None
            ),
            "smart_passed": (
                False
                if returncode & 0x18
                else (
                    None
                    if returncode & 0x03
                    else (
                        smart_status.get("passed")
                        if type(smart_status.get("passed")) is bool
                        else None
                    )
                )
            ),
            "smart_available": bool(
                smart_status
                or ata_attributes
                or disk_info.get("nvme_smart_health_information_log")
                or disk_info.get("scsi_grown_defect_list") is not None
                or disk_info.get("scsi_error_counter_log")
            ),
            "temperature_c": None,
            "power_on_hours": None,
            "device_type": device.get("type", ""),
            "returncode": returncode,
            "reallocated_sectors": None,
            "pending_sectors": None,
            "uncorrectable_errors": None,
            "media_errors": None,
            "spin_retry_count": None,
            "seek_error_rate": None,
            "available_spare": None,
            "available_spare_threshold": None,
            "percentage_used": None,
            "data_units_read": None,
            "data_units_written": None,
            "data_units_read_tb": None,
            "data_units_written_tb": None,
            "host_read_commands": None,
            "host_write_commands": None,
            "controller_busy_time": None,
            "power_cycles": None,
            "unsafe_shutdowns": None,
            "error_info_log_entries": None,
            "warning_temp_time": None,
            "critical_temp_time": None,
            "critical_warning": None,
        }

        device_type = str(device.get("type") or "").lower()

        if "nvme" in device_type:
            nvme_smart = disk_info.get("nvme_smart_health_information_log", {})
            nvme_smart = nvme_smart if isinstance(nvme_smart, dict) else {}
            if nvme_smart:

                def nvme_value(*keys):
                    for key in keys:
                        value = nvme_smart.get(key)
                        if value is not None:
                            return value
                    return None

                parsed["temperature_c"] = nvme_smart.get("temperature")
                parsed["available_spare"] = nvme_smart.get("available_spare")
                parsed["available_spare_threshold"] = nvme_smart.get(
                    "available_spare_threshold"
                )
                parsed["percentage_used"] = nvme_smart.get("percentage_used")

                data_units_read = nvme_smart.get("data_units_read")
                if data_units_read is not None:
                    parsed["data_units_read"] = data_units_read
                    parsed["data_units_read_tb"] = round(
                        data_units_read * 512000 / (1000**4), 1
                    )

                data_units_written = nvme_smart.get("data_units_written")
                if data_units_written is not None:
                    parsed["data_units_written"] = data_units_written
                    parsed["data_units_written_tb"] = round(
                        data_units_written * 512000 / (1000**4), 1
                    )

                parsed["host_read_commands"] = nvme_value(
                    "host_reads",
                    "host_read_commands",
                )
                parsed["host_write_commands"] = nvme_value(
                    "host_writes",
                    "host_write_commands",
                )
                parsed["controller_busy_time"] = nvme_smart.get("controller_busy_time")
                parsed["power_cycles"] = nvme_smart.get("power_cycles")
                parsed["unsafe_shutdowns"] = nvme_smart.get("unsafe_shutdowns")
                parsed["media_errors"] = nvme_value(
                    "media_errors",
                    "media_and_data_integrity_errors",
                )
                parsed["error_info_log_entries"] = nvme_value(
                    "num_err_log_entries",
                    "error_information_log_entries",
                )
                parsed["warning_temp_time"] = nvme_value(
                    "warning_temp_time",
                    "warning_composite_temperature_time",
                )
                parsed["critical_temp_time"] = nvme_value(
                    "critical_comp_time",
                    "critical_composite_temperature_time",
                )
                parsed["critical_warning"] = nvme_smart.get("critical_warning")
                parsed["power_on_hours"] = nvme_smart.get("power_on_hours")

            if "pending_sectors" in parsed:
                parsed["pending_sectors"] = None

        else:
            model_name = str(disk_info.get("model_name") or "").strip()
            seagate = (
                any(
                    "seagate" in str(disk_info.get(key) or "").casefold()
                    for key in ("vendor", "model_family", "model_name")
                )
                or re.match(r"^ST[0-9]{3,}", model_name, re.IGNORECASE) is not None
            )
            if seagate:
                parsed.update(
                    {
                        "seek_error_rate_normalized": None,
                        "seek_error_rate_raw": None,
                        "seek_error_rate_worst": None,
                        "seek_error_rate_threshold": None,
                    }
                )
            temp = disk_info.get("temperature")
            temp = temp if isinstance(temp, dict) else {}
            if temp:
                parsed["temperature_c"] = temp.get("current", temp.get("value"))

            power_time = disk_info.get("power_on_time")
            power_time = power_time if isinstance(power_time, dict) else {}
            if power_time:
                parsed["power_on_hours"] = power_time.get("hours")

            attributes = ata_attributes.get("table", [])
            attributes = attributes if isinstance(attributes, list) else []
            for attr in attributes:
                if not isinstance(attr, dict):
                    continue
                name = str(attr.get("name") or "")
                raw = attr.get("raw")
                raw_value = raw.get("value") if isinstance(raw, dict) else None
                normalized_name = name.lower().replace("_", "").replace("-", "")

                if type(raw_value) is not int or raw_value < 0:
                    continue
                if "temperature" in normalized_name:
                    parsed["temperature_c"] = (
                        raw_value
                        if not parsed["temperature_c"]
                        else parsed["temperature_c"]
                    )
                elif "poweronhours" in normalized_name:
                    parsed["power_on_hours"] = (
                        raw_value
                        if not parsed["power_on_hours"]
                        else parsed["power_on_hours"]
                    )
                elif any(
                    x in normalized_name for x in ["currentpendingsector", "pending"]
                ):
                    parsed["pending_sectors"] = raw_value
                elif any(
                    x in normalized_name for x in ["reallocatedsectorct", "reallocated"]
                ):
                    parsed["reallocated_sectors"] = raw_value
                elif any(
                    x in normalized_name
                    for x in ["uncorrectableerrorcnt", "offlineuncorrectable"]
                ):
                    parsed["uncorrectable_errors"] = raw_value
                elif "spinretrycount" in normalized_name:
                    parsed["spin_retry_count"] = raw_value
                elif "seekerrorrate" in normalized_name:
                    parsed["seek_error_rate"] = raw_value

                attr_id = attr.get("id")
                if attr_id:
                    if attr_id == 5:
                        parsed["reallocated_sectors"] = raw_value
                    elif attr_id == 12:
                        parsed["power_cycles"] = raw_value
                    elif attr_id == 197:
                        parsed["pending_sectors"] = raw_value
                    elif attr_id == 198:
                        parsed["uncorrectable_errors"] = raw_value
                    elif attr_id == 10:
                        parsed["spin_retry_count"] = raw_value
                    elif attr_id == 7:
                        parsed["seek_error_rate"] = raw_value

                if seagate and (attr_id == 7 or "seekerrorrate" in normalized_name):
                    raw = attr.get("raw")
                    parsed["seek_error_rate_raw"] = (
                        raw.get("value") if isinstance(raw, dict) else None
                    )
                    for field, source in (
                        ("seek_error_rate_normalized", "value"),
                        ("seek_error_rate_worst", "worst"),
                        ("seek_error_rate_threshold", "thresh"),
                    ):
                        value = attr.get(source)
                        if type(value) is int and 0 <= value <= 255:
                            parsed[field] = value

        if device_type == "scsi":
            parsed["wwn"] = Handler._smart_wwn(disk_info)
            Handler._apply_scsi_counters(disk_info, parsed)
        return parsed

    @staticmethod
    def _smart_wwn(disk_info):
        """World Wide Name as 16 lowercase hex digits, or None.

        Proxmox lists SAS drives (and some others) by WWN rather than by the
        vendor serial, so the WWN lets the integration match the two.
        """
        raw_luid = disk_info.get("logical_unit_id")
        luid = None
        if raw_luid is not None:
            if not isinstance(raw_luid, str):
                return None
            luid = raw_luid.strip().lower().removeprefix("0x")
            if not re.fullmatch(r"[0-9a-f]{16}", luid) or not int(luid, 16):
                return None
        wwn = disk_info.get("wwn")
        alternate = None
        if wwn is not None:
            if not isinstance(wwn, dict) or not all(
                type(wwn.get(k)) is int and 0 <= wwn[k] < limit
                for k, limit in (("naa", 16), ("oui", 16**6), ("id", 16**9))
            ):
                return None
            alternate = f"{wwn['naa']:x}{wwn['oui']:06x}{wwn['id']:09x}"
            if not int(alternate, 16):
                return None
        if luid and alternate and luid != alternate:
            return None
        return luid or alternate

    @staticmethod
    def _apply_scsi_counters(disk_info, parsed):
        """SCSI/SAS equivalents of the ATA counters, when smartctl has them."""
        if (disk_info.get("device") or {}).get("type") != "scsi":
            return
        grown = disk_info.get("scsi_grown_defect_list")
        if (
            type(grown) is int
            and grown >= 0
            and parsed.get("reallocated_sectors") is None
        ):
            parsed["reallocated_sectors"] = grown
        log = disk_info.get("scsi_error_counter_log")
        if isinstance(log, dict) and parsed.get("uncorrectable_errors") is None:
            total = 0
            seen = False
            for direction in ("read", "write", "verify"):
                counter = log.get(direction)
                value = (
                    counter.get("total_uncorrected_errors")
                    if isinstance(counter, dict)
                    else None
                )
                if type(value) is int and value >= 0:
                    total += value
                    seen = True
            if seen:
                parsed["uncorrectable_errors"] = total

    @staticmethod
    def _parse_basic_info_text(text_output, returncode):
        parsed = {
            "model": "Unknown",
            "smart_available": False,
            "returncode": returncode,
            "reallocated_sectors": None,
            "pending_sectors": None,
            "uncorrectable_errors": None,
        }

        lines = text_output.split("\n")
        for line in lines:
            line_lower = line.lower()

            if "model:" in line_lower and "unknown" not in line_lower:
                parsed["model"] = line.split(":", 1)[1].strip()
            elif "serial number:" in line_lower:
                parsed["serial"] = line.split(":", 1)[1].strip()
            elif "user capacity:" in line_lower:
                match = re.search(r"(\d+[,\.]?\d*)\s*bytes", line, re.IGNORECASE)
                if match:
                    try:
                        bytes_str = match.group(1).replace(",", "").replace(".", "")
                        bytes_val = int(bytes_str)
                        parsed["capacity_gb"] = round(bytes_val / (1024**3), 1)
                    except (ValueError, TypeError):
                        pass

        return parsed

    def _get_detailed_smart_attributes(self, device):
        detailed = {}

        try:
            cmd_check = ["smartctl", *_standby_args(), "-i", device]
            result_check = subprocess.run(
                cmd_check, capture_output=True, text=True, timeout=5
            )

            device_type = "unknown"
            if "nvme" in result_check.stdout.lower():
                device_type = "nvme"
            elif (
                "ata" in result_check.stdout.lower()
                or "sata" in result_check.stdout.lower()
            ):
                device_type = "ata"

            if device_type == "nvme":
                cmd = ["smartctl", *_standby_args(), "-x", device]
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)

                if not result.returncode & 3:
                    lines = result.stdout.split("\n")
                    for line in lines:

                        if "Available Spare:" in line:
                            match = re.search(r"Available Spare:\s+(\d+)%", line)
                            if match:
                                detailed["available_spare"] = int(match.group(1))

                        elif "Available Spare Threshold:" in line:
                            match = re.search(
                                r"Available Spare Threshold:\s+(\d+)%", line
                            )
                            if match:
                                detailed["available_spare_threshold"] = int(
                                    match.group(1)
                                )

                        elif "Percentage Used:" in line:
                            match = re.search(r"Percentage Used:\s+(\d+)%", line)
                            if match:
                                detailed["percentage_used"] = int(match.group(1))

                        elif "Data Units Read:" in line:
                            match = re.search(r"Data Units Read:\s+([\d,]+)", line)
                            if match:
                                val = int(match.group(1).replace(",", ""))
                                detailed["data_units_read"] = val
                                detailed["data_units_read_tb"] = round(
                                    val * 512000 / (1000**4), 1
                                )

                        elif "Data Units Written:" in line:
                            match = re.search(r"Data Units Written:\s+([\d,]+)", line)
                            if match:
                                val = int(match.group(1).replace(",", ""))
                                detailed["data_units_written"] = val
                                detailed["data_units_written_tb"] = round(
                                    val * 512000 / (1000**4), 1
                                )

                        elif "Host Read Commands" in line:
                            match = re.search(
                                r"Host\s+Read\s+Commands:\s+([\d,]+)", line
                            )
                            if match:
                                detailed["host_read_commands"] = int(
                                    match.group(1).replace(",", "")
                                )

                        elif "Host Write Commands" in line:
                            match = re.search(
                                r"Host\s+Write\s+Commands:\s+([\d,]+)", line
                            )
                            if match:
                                detailed["host_write_commands"] = int(
                                    match.group(1).replace(",", "")
                                )

                        elif "Controller Busy Time:" in line:
                            match = re.search(r"Controller Busy Time:\s+(\d+)", line)
                            if match:
                                detailed["controller_busy_time"] = int(match.group(1))

                        elif "Power Cycles:" in line:
                            match = re.search(r"Power Cycles:\s+(\d+)", line)
                            if match:
                                detailed["power_cycles"] = int(match.group(1))

                        elif "Power On Hours:" in line:
                            match = re.search(r"Power On Hours:\s+(\d+)", line)
                            if match:
                                detailed["power_on_hours"] = int(match.group(1))

                        elif "Unsafe Shutdowns:" in line:
                            match = re.search(r"Unsafe Shutdowns:\s+(\d+)", line)
                            if match:
                                detailed["unsafe_shutdowns"] = int(match.group(1))

                        elif "Media and Data Integrity Errors:" in line:
                            match = re.search(
                                r"Media and Data Integrity Errors:\s+(\d+)", line
                            )
                            if match:
                                detailed["media_errors"] = int(match.group(1))

                        elif "Error Information Log Entries" in line:
                            match = re.search(r"Entries:\s+(\d+)", line)
                            if match:
                                detailed["error_info_log_entries"] = int(match.group(1))

                        elif "Warning  Comp. Temperature Time" in line:
                            match = re.search(r"Time:\s+(\d+)", line)
                            if match:
                                detailed["warning_temp_time"] = int(match.group(1))

                        elif "Critical Comp. Temperature Time" in line:
                            match = re.search(r"Time:\s+(\d+)", line)
                            if match:
                                detailed["critical_temp_time"] = int(match.group(1))

            else:
                cmd = ["smartctl", *_standby_args(), "-A", device]
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)

                if not result.returncode & 3:
                    lines = result.stdout.split("\n")
                    for line in lines:
                        match = re.match(
                            r"^\s*\d+\s+(\S+)\s+0x[0-9a-fA-F]+\s+\d+\s+\d+\s+\d+"
                            r"\s+\S+\s+\S+\s+\S+\s+(\d+)(?:\s|$)",
                            line,
                        )
                        if match:
                            field = {
                                "Reallocated_Sector_Ct": "reallocated_sectors",
                                "Current_Pending_Sector": "pending_sectors",
                                "Uncorrectable_Error_Cnt": "uncorrectable_errors",
                            }.get(match.group(1))
                            if field:
                                detailed[field] = int(match.group(2))

        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
            pass

        return detailed

    def _check_sensors(self):
        try:
            result = subprocess.run(["sensors", "-v"], capture_output=True, timeout=3)
            return result.returncode == 0
        except Exception:
            return False

    def _check_smartctl(self):
        try:
            result = subprocess.run(
                ["smartctl", "--version"], capture_output=True, timeout=3
            )
            return result.returncode == 0
        except Exception:
            return False

    def _get_disk_health_summary(self):
        try:
            smart_data = SMART_CACHE.get()
            if not isinstance(smart_data, dict) or "error" in smart_data:
                raise ValueError("SMART scan unavailable")
            working = 0
            failed = 0
            unknown = 0

            for disk, info in smart_data.items():
                if not isinstance(info, dict) or info.get("smart_passed") is None:
                    unknown += 1
                elif info["smart_passed"] is True:
                    working += 1
                else:
                    failed += 1

            return {
                "working": working,
                "failed": failed,
                "unknown": unknown,
                "total": working + failed + unknown,
                "available": bool(smart_data),
            }
        except (ValueError, TypeError):
            return {
                "working": 0,
                "failed": 0,
                "unknown": 0,
                "total": 0,
                "available": False,
            }

    def _send_json_response(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if isinstance(data, bytes):
            self.wfile.write(data)
        else:
            self.wfile.write(data.encode())

    def _send_error_response(self, message):
        error_data = json.dumps({"error": message})
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(error_data.encode())

    def log_message(self, format, *args):
        pass


SMART_CACHE = SmartCache(scan_smart)


def main():
    global ALLOWED_IPS, BAY_MAP
    if sys.argv[1:] == ["--version"]:
        print(SIDECAR_VERSION)
        return
    ALLOWED_IPS = load_allowed_ips()
    load_smart_settings()
    BAY_MAP = load_bay_map()
    port = 9000
    if SMART_BACKGROUND_REFRESH and SMART_CACHE_SECONDS:
        threading.Thread(target=SMART_CACHE.run_forever, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"PVE Sensors API {SIDECAR_VERSION} started on port {port}")
    print(f"Allowed client IPs: {', '.join(sorted(ALLOWED_IPS))}")
    print(
        f"SMART cache: {SMART_CACHE_SECONDS}s, background refresh: {SMART_BACKGROUND_REFRESH}, "
        f"standby protect: {SMART_STANDBY_PROTECT}, force read hours: {SMART_FORCE_READ_HOURS}, "
        f"scan workers: {SMART_SCAN_WORKERS}"
    )
    if BAY_MAP:
        print(f"Bay map: {len(BAY_MAP)} entries")
    print("Endpoints:")
    print("  GET /sensors         - lm-sensors data")
    print("  GET /smart           - Basic SMART data (fast)")
    print("  GET /smart-disk      - One disk with optional standby protection")
    print("  GET /smart-extended  - Extended SMART data")
    print("  GET /memory          - Memory module information")
    print("  GET /health          - System health status")
    print("  GET /mounts          - Disk mount status")
    print("  GET /ksm             - KSM status and counters")
    # no tty under systemd, so stdout is block-buffered and none of this reaches the journal otherwise
    sys.stdout.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
