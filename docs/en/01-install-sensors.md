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

### Drive bay numbers

Disks on a SAS HBA (or a RAID card in IT mode) and disks in an SES enclosure get **Bay**, **Bay Source** and **Enclosure** attributes. There's nothing to turn on, and it doesn't wake sleeping disks. Onboard SATA, NVMe, USB and RAID volumes don't report a bay, so they don't get these.

**Check the numbers against the front of the server before pulling a drive.** `Bay Source` tells you if they're likely to match:

| Bay Source | Where the number comes from | Matches the front panel? |
|---|---|---|
| `enclosure` | The drive enclosure (SES) | Usually. Some count from 0 where the label starts at 1. |
| `backplane` | The SAS controller, through an expander backplane | Usually, same as above. |
| `controller` | The SAS controller, with the disks cabled straight to it | Maybe not. It depends on which controller port each cable is plugged into. |
| `custom` | Your `BAY_MAP` setting | As you set it. |

To check, compare the serial number on a few drive labels with the **SMART Serial** attribute (on SAS disks **Serial** can be the WWN instead). Or make a drive blink: `ledctl locate=/dev/sdX` (from the `ledmon` package) if your backplane has locate lights, otherwise read from the disk and watch its activity light:

```bash
dd if=/dev/sdX of=/dev/null bs=1M count=5000
```

If the numbers are wrong, add a `BAY_MAP` line to `/etc/proxmox-sensors/sidecar.conf` with `reported:actual` pairs, then restart the Sidecar with `systemctl restart pve-sensors.service`. Bays you don't list keep their reported number. The map follows the bay and not the disk, so replacing a drive doesn't change it. You only need to redo it if you change the controller or the cables.

```ini
# 6-bay Dell R710 with an LSI SAS2008 controller
BAY_MAP=4:0,5:1,6:2,7:3,0:4,1:5
```

The right side can also be text, like `0:rear-1`. With more than one controller or enclosure the same number can show up twice. Put the **Enclosure** value in front to map only that one:

```ini
BAY_MAP=0x5000000000000001/0:shelf-1,0x5000000000000002/0:shelf-2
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
