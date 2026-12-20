# 🌡️ Step 1: Hardware Sensors and Sidecar Setup

This guide prepares a Proxmox VE node so **Proxmox Extended Sensors V5** can read hardware information that is not exposed by the standard Proxmox API.

The hardware sidecar is used for data such as temperatures, memory information, mounted disks and SMART details. V5 also exposes a **Sidecar Status** diagnostic entity so Home Assistant can report whether these endpoints are healthy.

---

## 1. Install the required packages

Install the hardware and SMART utilities on the Proxmox host:

```bash
apt update && apt install lm-sensors smartmontools -y
```

- **lm-sensors** → CPU, motherboard, chipset, VRM, fan and other supported sensor data
- **smartmontools** → SMART information for HDD, SSD and supported NVMe devices

---

## 2. Detect hardware sensors

Run:

```bash
sensors-detect
```

Follow the wizard and enable the modules appropriate for your hardware.

> [!CAUTION]
> At the end of `sensors-detect`, read the prompt carefully. If it asks whether detected modules should be added to `/etc/modules`, make sure the required modules are saved so they also load after reboot.

---

## 3. Verify `lm-sensors`

Run:

```bash
sensors
```

You should see the sensors exposed by your hardware and kernel drivers.

If your Intel system uses `coretemp` and it has not loaded automatically, you can test it with:

```bash
modprobe coretemp
sensors
```

Do not force `coretemp` on systems that use a different hardware sensor driver.

---

## 4. Install the Sidecar

Run the following command on each PVE/PBS host where you want to install the Hardware Sidecar:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Javisen/proxmox_sensors/main/scripts/install-sidecar.sh)
```

During installation, you will be prompted to enter the IP address(es) of your Home Assistant instance(s). Multiple IP addresses can be entered separated by commas.

Only the specified IP addresses will be allowed to access the Hardware Sidecar.

> **Note:** If the Sidecar is already installed, run the same command again to update the existing installation and configure the authorized Home Assistant IP addresses.

The installer installs `lm-sensors` if it is missing and keeps the existing Sidecar configuration while updating the allowed IP list. SMART still requires `smartmontools` as described above.

### Optional automatic updates

The installer asks whether to enable automatic updates. They are **disabled by default**. Rerunning the installer keeps your previous answer as the default.

When enabled, `pve-sensors-update.timer` runs `/usr/local/sbin/pve-sensors-update` once a day at a random time. The updater:

- installs only the stable version published in the [official release manifest](https://github.com/Javisen/proxmox_sensors/blob/main/scripts/sidecar-versions.json), and never downgrades. A Sidecar whose version it doesn't recognise (e.g. a development build) is left alone;
- downloads only from the official repository over HTTPS, pinned to a specific commit, and verifies the file's SHA-256 checksum and version before installing it;
- keeps `sidecar.conf` and the service's security settings unchanged;
- restarts the Sidecar and checks that it reports the new version and keeps running for 15 seconds without restarting. If it doesn't, the previous version is restored automatically from `/var/lib/pve-sensors-update/pve-sensors-api.py.bak`;
- finishes or rolls back an update that was interrupted (e.g. by a reboot) on its next run;
- never installs a release again that failed on this node (remembered by checksum, also after later successful updates). Every daily run then ends with `1` until the manifest pins a different file, so the problem stays visible. `--force` retries it anyway.

The API service never updates itself. The update runs in the separate `pve-sensors-update.service`. To check the running version after an update, the updater queries `GET /health?compat=1` from the node itself. This is the only request the Sidecar accepts from a loopback address (`127.0.0.0/8`) without listing it in `ALLOWED_IPS`. It returns only the version and capabilities and does not read sensors or disks.

Useful commands:

```bash
pve-sensors-update --check   # report the state, change nothing (exit 0 also when an update is available or pending)
pve-sensors-update --force   # update now, even if disabled; also retries a release that failed before
journalctl -u pve-sensors-update.service   # update log
systemctl list-timers pve-sensors-update.timer   # next scheduled run
```

Exit codes: `0` up to date, updated, or a non-release build left alone; `1` update aborted (e.g. checksum mismatch, pinned file no longer available) or rolled back; `2` rollback failed (check `pve-sensors.service` manually); `3` temporary problem such as an unreachable release source or an installer run in progress (retried on the next run, not reported as a failure). If the release source stays unreachable for 7 runs in a row, the run ends with `1` so the problem shows up in `systemctl --failed`. `--check` only inspects: its exit `0` means the check worked, not that the Sidecar is up to date. Read its output for that.

The updater keeps its state (backup, rejected releases, an interrupted update) in `/var/lib/pve-sensors-update/`, readable by root only. Rerunning the installer verifies the running Sidecar and then clears a recorded interrupted update.

**Proxy:** systemd services don't read proxy settings from apt or `/etc/environment`. If the node reaches the internet only through a proxy, add it to the update service:

```bash
systemctl edit pve-sensors-update.service
# [Service]
# Environment=https_proxy=http://proxy.example:3128
```

To turn automatic updates on or off later, rerun the installer. The updater itself is only updated by rerunning the installer.

**Trust model:** the pinned URL and its SHA-256 come from the same manifest on the official `main` branch. They protect against tampered downloads and against installing anything that isn't the published release, but not against a compromised repository. If you don't want to trust future releases automatically, leave automatic updates disabled.

### Optional SMART scan settings

These settings control the shared basic SMART scan behind `/smart`, `/smart-extended` and the full `/health` report. `/smart-extended` may still make additional per-disk detail requests. Home Assistant only uses `/smart` when **physical disks** is turned off in the integration. With physical disks on (the default), each disk is read on its own through `/smart-disk` and these settings don't change anything.

To change one, add the line to `/etc/proxmox-sensors/sidecar.conf` and restart the Sidecar:

```bash
systemctl restart pve-sensors.service
```

Leave a setting out to use its default. Rerunning the installer keeps these lines. A bad value is logged and the default is used instead. `journalctl -u pve-sensors.service` shows the values in use at startup.

| Setting | Default | Allowed | What it does |
|---|---|---|---|
| `SMART_CACHE_SECONDS` | `300` | `0`-`86400` | How long a scan is reused. `0` turns caching off and every request scans live. |
| `SMART_BACKGROUND_REFRESH` | `off` | `on`/`off` | `on` rescans on a timer even when nothing asks. |
| `SMART_STANDBY_PROTECT` | `on` | `on`/`off` | Leaves spun-down disks asleep instead of waking them for a scan. |
| `SMART_FORCE_READ_HOURS` | `0` | `0`-`8760` | Wakes a sleeping disk for one read if it hasn't had one in this many hours. `0` never does. |
| `SMART_SCAN_WORKERS` | `2` | `1`-`8` | How many disks a scan reads at the same time. |

**`SMART_CACHE_SECONDS`**: a full scan reads every disk, which takes ~3s per SAS disk, so a 14-disk box needs ~40s. Without a cache every request pays that, and Home Assistant gives up after 15s. With the cache, a request gets the last scan immediately while it's younger than this value. Once it's past half this age, the next request also starts a new scan in the background. Past this age, a request waits up to 10s for a fresh scan, and gets the older data if the scan takes longer. Data older than three times this value is never served. The first request after a restart gets `SMART scan in progress` if the scan doesn't finish within 10s. A failed scan is retried after this many seconds.

**`SMART_BACKGROUND_REFRESH`**: with `off`, scans only run when something requests SMART data. With `on`, the Sidecar also rescans every `SMART_CACHE_SECONDS` by itself, so answers are always ready, but disks get read on a timer whether or not anything uses the data. Only worth it for large arrays polled through `/smart`. Ignored when `SMART_CACHE_SECONDS=0`.

**`SMART_STANDBY_PROTECT`**: discovers devices with `smartctl --scan` and checks each disk's power state before reading it. The protected scan never calls `--scan-open`, whose device probing can wake disks. A disk in standby is skipped and keeps its last data, marked with `"standby": true`. A disk that doesn't respond at all shows up without SMART data, not as asleep. Turn this off only if your disks never spin down; that setting allows `--scan-open` again. Some controllers may require explicit device probing to discover all disks, so verify the inventory on your hardware.

**`SMART_FORCE_READ_HOURS`**: a disk that stays asleep is never SMART-checked, so a disk that fails while spun down isn't noticed until something wakes it (normal I/O, a ZFS scrub, or this setting). `24` gives each sleeping disk one full read per day, counted from its last successful read, or from Sidecar startup if it hasn't been read yet. Only applies when `SMART_STANDBY_PROTECT` is on, and only when a scan runs.

**`SMART_SCAN_WORKERS`**: `1` reads disks one at a time. More workers make a scan faster on boxes with lots of disks, until the controller becomes the bottleneck. On boxes with spin-down, more workers can also wake more disks at once when a scan does read them. Start with the default of `2` and compare the scan duration only on hardware where a full SMART read is acceptable.

Each disk in the scan also includes `standby`, `last_read` (Unix time of its last real read) and `data_age_seconds`.

Example for a large SAS array that never spins down and is polled through `/smart`:

```ini
SMART_BACKGROUND_REFRESH=on
SMART_STANDBY_PROTECT=off
SMART_SCAN_WORKERS=4
```

## 5. Check the Sidecar

Check the status of the Sidecar service:

```bash
systemctl status pve-sensors.service
python3 /usr/local/bin/pve-sensors-api.py --version
```

The service should be shown as `active (running)`.
The version command prints the Sidecar's own version without starting the service or reading disks. Check the **Sidecar Status** sensor's version and compatibility attributes in Home Assistant after an update.

Each PVE node also has a **Sidecar Update** sensor in the Sensors section of its existing node device, beside Sidecar Status. Its state is **No** or **Yes**, with installed and latest stable versions as attributes. It compares the installed version with the latest stable Sidecar version in the [official release manifest](https://github.com/Javisen/proxmox_sensors/blob/main/scripts/sidecar-versions.json), using the locally known stable version as a fallback when the manifest is unavailable. The last valid remote version is retained if the manifest becomes unavailable. An unversioned Sidecar is shown as **Legacy** and reports **Yes** when a stable reference is known. A newer installed version never offers a downgrade. Availability is unknown only when the installed Sidecar version cannot be determined. Run the installer above manually to update a node. Compatibility warnings remain in Home Assistant Repairs independently of update availability.
---

## 6. What V5 does when the sidecar fails

A temporary sidecar failure does not force all previously valid hardware entities to disappear immediately.

V5 preserves the last valid hardware data where possible and exposes one **Sidecar Status** sensor per PVE node with the state of:

- Memory
- Mounts
- Sensors
- SMART

Typical Sidecar Status states are:

- `ok`
- `degraded`
- `error`
- `unknown`

---

## ✔ Conclusion

Once `lm-sensors`, SMART support and `pve-sensors.service` are working, Home Assistant can obtain the additional hardware information supported by your Proxmox host.

Next: [02. Proxmox User and Permissions](02-proxmox-config.md)
