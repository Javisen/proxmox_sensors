# 🌡️ Paso 1: Configuración de sensores de hardware y Sidecar

Esta guía prepara un nodo Proxmox VE para que **Proxmox Extended Sensors V5** pueda leer información de hardware que no está disponible a través de la API estándar de Proxmox.

El sidecar de hardware se utiliza para obtener datos como temperaturas, información de memoria, discos montados y detalles SMART. V5 también expone una entidad de diagnóstico **Sidecar Status** para que Home Assistant pueda informar del estado de estos endpoints.

---

## 1. Instalar los paquetes necesarios

Instala las utilidades de hardware y SMART en el host Proxmox:

```bash
apt update && apt install lm-sensors smartmontools -y
```

- **lm-sensors** → CPU, placa base, chipset, VRM, ventiladores y otros sensores compatibles
- **smartmontools** → información SMART de HDD, SSD y dispositivos NVMe compatibles

---

## 2. Detectar los sensores de hardware

Ejecuta:

```bash
sensors-detect
```

Sigue el asistente y habilita los módulos adecuados para tu hardware.

> [!CAUTION]
> Al finalizar `sensors-detect`, lee atentamente la pregunta. Si te pide guardar los módulos detectados en `/etc/modules`, asegúrate de guardar los necesarios para que también se carguen después de reiniciar.

---

## 3. Verificar `lm-sensors`

Ejecuta:

```bash
sensors
```

Deberías ver los sensores expuestos por tu hardware y los controladores del kernel.

Si tu sistema Intel utiliza `coretemp` y no se ha cargado automáticamente, puedes probarlo con:

```bash
modprobe coretemp
sensors
```

No fuerces `coretemp` en sistemas que utilicen otro controlador de sensores de hardware.

---

## 4. Instalar el Sidecar

Ejecuta el siguiente comando en cada host PVE/PBS donde quieras instalar el Hardware Sidecar:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Javisen/proxmox_sensors/main/scripts/install-sidecar.sh)
```

Durante la instalación, se te pedirá que introduzcas la dirección o direcciones IP de tus instancias de Home Assistant. Puedes introducir varias direcciones IP separadas por comas.

Solo las direcciones IP especificadas podrán acceder al Hardware Sidecar.

> **Nota:** Si el Sidecar ya está instalado, ejecuta de nuevo el mismo comando para actualizar la instalación existente y configurar las direcciones IP autorizadas de Home Assistant.

El instalador instala `lm-sensors` si falta y conserva la configuración existente del Sidecar al actualizar la lista de IP autorizadas. SMART sigue necesitando `smartmontools`, como se indica arriba.

### Ajustes opcionales del escaneo SMART

Estos parámetros de `/etc/proxmox-sensors/sidecar.conf` afectan al escaneo SMART básico compartido por `/smart`, `/smart-extended` y el informe completo de `/health`. `/smart-extended` puede hacer consultas adicionales por disco. Home Assistant solo usa `/smart` cuando la opción de discos físicos está desactivada; con esa opción activa utiliza `/smart-disk` por disco y estos parámetros no le afectan. El instalador conserva los parámetros al actualizar. Tras cambiarlos, reinicia `pve-sensors.service`; los valores efectivos aparecen al inicio en `journalctl -u pve-sensors.service`.

| Parámetro | Valor predeterminado | Valores admitidos | Efecto |
|---|---|---|---|
| `SMART_CACHE_SECONDS` | `300` | `0`-`86400` | Duración de la caché; `0` obliga a escanear en cada petición. |
| `SMART_BACKGROUND_REFRESH` | `off` | `on`/`off` | Con `on`, escanea periódicamente aunque nadie consulte SMART. |
| `SMART_STANDBY_PROTECT` | `on` | `on`/`off` | Evita leer discos en reposo durante el escaneo global. |
| `SMART_FORCE_READ_HOURS` | `0` | `0`-`8760` | Fuerza una lectura tras ese tiempo sin lectura válida; `0` nunca despierta un disco por este motivo. |
| `SMART_SCAN_WORKERS` | `2` | `1`-`8` | Número de discos leídos en paralelo. |

El modo protegido descubre dispositivos con `smartctl --scan` y nunca usa `--scan-open`, cuya detección puede despertar discos. Conserva los últimos datos de los discos en reposo con `standby: true`. Algunos controladores pueden requerir una detección más profunda: comprueba que aparecen todos tus discos en TESTING. Con la protección desactivada vuelve a permitirse `--scan-open`. Una respuesta fallida del listado no sustituye los datos válidos de la caché. Los valores inválidos se registran y se sustituyen por los predeterminados.

La caché entrega la lectura anterior de inmediato mientras es reciente. Al superar la mitad del intervalo, una petición inicia una actualización en segundo plano. Una petición con la caché caducada espera hasta diez segundos y puede recibir la lectura anterior si todavía no triplica el intervalo configurado. Una primera petición sin lectura disponible puede indicar que el escaneo sigue en curso. El refresco periódico solo funciona si la caché está activada. Aumentar los trabajadores puede acelerar el escaneo, pero también permite despertar más discos a la vez cuando se hace una lectura.

## 5. Comprobar el Sidecar

Comprueba el estado del servicio Sidecar:

```bash
systemctl status pve-sensors.service
python3 /usr/local/bin/pve-sensors-api.py --version
```

El servicio debería aparecer como `active (running)`.
El comando de versión muestra la versión propia del Sidecar sin iniciar el servicio ni consultar discos. Tras actualizar, comprueba los atributos de versión y compatibilidad del sensor **Sidecar Status** en Home Assistant.

Cada nodo PVE dispone además del sensor **Actualización del sidecar** en la sección Sensores de su dispositivo de nodo existente, junto a Sidecar Status. Su estado se muestra como **No** o **Sí** en español e incluye como atributos las versiones instalada y estable disponible. Compara la versión instalada con la última versión estable del [manifiesto oficial](https://github.com/Javisen/proxmox_sensors/blob/main/scripts/sidecar-versions.json) y utiliza la versión estable conocida localmente como respaldo cuando el manifiesto no está disponible. Conserva la última versión remota válida si el manifiesto deja de estar disponible. Un sidecar sin versionado aparece como **Legacy** y muestra **Sí** en el dashboard cuando se conoce una versión estable de referencia. Una versión instalada superior nunca ofrece una instalación anterior. La disponibilidad solo queda desconocida cuando no puede determinarse la versión instalada del sidecar. Ejecuta manualmente el instalador anterior para actualizar el nodo. Los avisos de compatibilidad permanecen en Reparaciones de Home Assistant con independencia de la disponibilidad de actualización.
---

## 6. Qué hace V5 si falla el sidecar

Un fallo temporal del sidecar no provoca que desaparezcan inmediatamente todas las entidades de hardware que anteriormente tenían datos válidos.

V5 conserva, cuando es posible, los últimos datos de hardware válidos y expone un sensor **Sidecar Status** por cada nodo PVE con el estado de:

- Memoria
- Montajes
- Sensores
- SMART

Los estados habituales de Sidecar Status son:

- `ok`
- `degraded`
- `error`
- `unknown`

---

## ✔ Conclusión

Cuando `lm-sensors`, el soporte SMART y `pve-sensors.service` estén funcionando, Home Assistant podrá obtener la información adicional de hardware compatible con tu host Proxmox.

Siguiente: [02. Usuario y permisos de Proxmox](02-proxmox-config.md)
