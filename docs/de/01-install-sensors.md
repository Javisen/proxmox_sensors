# 🌡️ Schritt 1: Hardware-Sensoren und Sidecar

Diese Anleitung bereitet einen Proxmox-VE-Knoten für Hardwaredaten vor, die nicht über die Standard-Proxmox-API verfügbar sind. V5 nutzt den Sidecar unter anderem für Temperaturen, Speicherinformationen, Mounts und SMART und stellt zusätzlich **Sidecar Status** bereit.

## 1. Pakete installieren
```bash
apt update && apt install lm-sensors smartmontools -y
```
`lm-sensors` liefert unterstützte CPU-, Mainboard-, Chipsatz-, VRM- und Lüfterdaten; `smartmontools` SMART-Daten für HDD, SSD und unterstützte NVMe-Geräte.

## 2. Sensoren erkennen
```bash
sensors-detect
```
Folge dem Assistenten und aktiviere die für deine Hardware passenden Module. Werden Einträge für `/etc/modules` angeboten, stelle sicher, dass die benötigten Module für Neustarts gespeichert werden.

## 3. Prüfen
```bash
sensors
```
Bei Intel-Systemen mit `coretemp` kann bei Bedarf getestet werden:
```bash
modprobe coretemp
sensors
```
`coretemp` nicht auf Systemen erzwingen, die einen anderen Treiber verwenden.

## 4. Sidecar installieren

Führe den folgenden Befehl auf jedem PVE/PBS-Host aus, auf dem du den Hardware-Sidecar installieren möchtest:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Javisen/proxmox_sensors/main/scripts/install-sidecar.sh)
```

Während der Installation wirst du aufgefordert, die IP-Adresse(n) deiner Home-Assistant-Instanz(en) einzugeben. Mehrere IP-Adressen können durch Kommas getrennt angegeben werden.

Nur die angegebenen IP-Adressen dürfen auf den Hardware-Sidecar zugreifen.

> **Hinweis:** Wenn der Sidecar bereits installiert ist, führe denselben Befehl erneut aus, um die bestehende Installation zu aktualisieren und die autorisierten Home-Assistant-IP-Adressen zu konfigurieren.

### Optionale automatische Updates

Der Installer fragt, ob automatische Updates aktiviert werden sollen. Sie sind **standardmäßig deaktiviert**. Beim erneuten Ausführen des Installers ist deine letzte Antwort voreingestellt.

Wenn aktiviert, startet `pve-sensors-update.timer` einmal täglich zu einer zufälligen Uhrzeit `/usr/local/sbin/pve-sensors-update`. Der Updater:

- installiert nur die stabile Version aus dem [offiziellen Release-Manifest](https://github.com/Javisen/proxmox_sensors/blob/main/scripts/sidecar-versions.json) und macht nie ein Downgrade. Einen Sidecar mit unbekannter Version (z. B. einen Entwicklungs-Build) lässt er unverändert;
- lädt nur über HTTPS aus dem offiziellen Repository, fest auf einen Commit gepinnt, und prüft vor der Installation SHA-256-Prüfsumme und Version der Datei;
- lässt `sidecar.conf` und die Sicherheitseinstellungen des Dienstes unverändert;
- startet den Sidecar neu und prüft, dass er die neue Version meldet und 15 Sekunden ohne Neustart läuft. Ist das nicht der Fall, stellt er automatisch die vorherige Version aus `/var/lib/pve-sensors-update/pve-sensors-api.py.bak` wieder her;
- schließt ein unterbrochenes Update (z. B. durch einen Neustart) beim nächsten Lauf ab oder rollt es zurück;
- installiert ein Release, das auf diesem Node schon einmal fehlgeschlagen ist, nie wieder (über die Prüfsumme gemerkt, auch nach späteren erfolgreichen Updates). Jeder tägliche Lauf endet dann mit `1`, bis das Manifest eine andere Datei pinnt, damit das Problem sichtbar bleibt. `--force` versucht es trotzdem erneut.

Der API-Dienst aktualisiert sich nie selbst. Das Update läuft im separaten `pve-sensors-update.service`. Um nach einem Update die laufende Version zu prüfen, fragt der Updater `GET /health?compat=1` lokal auf dem Node ab. Das ist die einzige Anfrage, die der Sidecar von einer Loopback-Adresse (`127.0.0.0/8`) annimmt, ohne dass sie in `ALLOWED_IPS` steht. Sie liefert nur Version und Capabilities und liest weder Sensoren noch Festplatten.

Nützliche Befehle:

```bash
pve-sensors-update --check   # zeigt den Zustand, ändert nichts (Exit 0 auch bei verfügbarem oder unterbrochenem Update)
pve-sensors-update --force   # jetzt aktualisieren, auch wenn deaktiviert; versucht auch ein zuvor fehlgeschlagenes Release erneut
journalctl -u pve-sensors-update.service   # Update-Protokoll
systemctl list-timers pve-sensors-update.timer   # nächster geplanter Lauf
```

Exit-Codes: `0` aktuell, aktualisiert oder ein Nicht-Release-Build unverändert gelassen; `1` Update abgebrochen (z. B. falsche Prüfsumme, gepinnte Datei nicht mehr verfügbar) oder zurückgerollt; `2` Rollback fehlgeschlagen (`pve-sensors.service` manuell prüfen); `3` vorübergehendes Problem, etwa eine nicht erreichbare Release-Quelle oder ein laufender Installer (wird beim nächsten Lauf erneut versucht und nicht als Fehler gewertet). Bleibt die Release-Quelle 7 Läufe in Folge unerreichbar, endet der Lauf mit `1`, damit das Problem in `systemctl --failed` sichtbar wird. `--check` prüft nur: Exit `0` heißt, die Prüfung hat funktioniert, nicht, dass der Sidecar aktuell ist. Das steht in der Ausgabe.

Seinen Zustand (Sicherung, abgelehnte Releases, ein unterbrochenes Update) hält der Updater in `/var/lib/pve-sensors-update/`, nur für root lesbar. Ein erneuter Installer-Lauf prüft den laufenden Sidecar und löscht danach ein vermerktes unterbrochenes Update.

**Proxy:** systemd-Dienste lesen keine Proxy-Einstellungen aus apt oder `/etc/environment`. Erreicht der Node das Internet nur über einen Proxy, trage ihn für den Update-Dienst ein:

```bash
systemctl edit pve-sensors-update.service
# [Service]
# Environment=https_proxy=http://proxy.example:3128
```

Um automatische Updates später ein- oder auszuschalten, führe den Installer erneut aus. Der Updater selbst wird nur über den Installer aktualisiert.

**Vertrauensmodell:** Gepinnte URL und SHA-256 stammen aus demselben Manifest im offiziellen `main`-Branch. Sie schützen vor manipulierten Downloads und davor, etwas anderes als das veröffentlichte Release zu installieren, aber nicht vor einem kompromittierten Repository. Wenn du künftigen Releases nicht automatisch vertrauen möchtest, lass automatische Updates deaktiviert.

## 5. Sidecar prüfen

Überprüfe den Status des Sidecar-Dienstes:

```bash
systemctl status pve-sensors.service
```

Der Dienst sollte als `active (running)` angezeigt werden.

## 6. Verhalten bei Sidecar-Ausfall
V5 behält nach Möglichkeit die letzten gültigen Hardwarewerte. **Sidecar Status** zeigt pro PVE-Knoten den Zustand von Memory, Mounts, Sensors und SMART als `ok`, `degraded`, `error` oder `unknown`.

Weiter: [02. Proxmox-Benutzer und Berechtigungen](02-proxmox-config.md)
