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

## 5. Comprobar el Sidecar

Comprueba el estado del servicio Sidecar:

```bash
systemctl status pve-sensors.service
python3 /usr/local/bin/pve-sensors-api.py --version
```

El servicio debería aparecer como `active (running)`.
El comando de versión muestra la versión propia del Sidecar sin iniciar el servicio ni consultar discos. Tras actualizar, comprueba los atributos de versión y compatibilidad del sensor **Sidecar Status** en Home Assistant.

Cada nodo PVE dispone además del sensor **Actualización del sidecar** en la sección Sensores de su dispositivo de nodo existente, junto a Sidecar Status. Su estado interno es **No** o **Yes** (mostrado como **No** o **Sí** en el dashboard), y muestra como atributos las versiones instalada y estable disponible. Compara la versión instalada con la última versión estable del [manifiesto oficial](https://github.com/Javisen/proxmox_sensors/blob/main/scripts/sidecar-versions.json) y utiliza la versión estable conocida localmente como respaldo cuando el manifiesto no está disponible. Conserva la última versión remota válida si el manifiesto deja de estar disponible. Un sidecar sin versionado aparece como **Legacy** y muestra **Sí** en el dashboard cuando se conoce una versión estable de referencia. Una versión instalada superior nunca ofrece una instalación anterior. La disponibilidad solo queda desconocida cuando no puede determinarse la versión instalada del sidecar. Ejecuta manualmente el instalador anterior para actualizar el nodo. Los avisos de compatibilidad permanecen en Reparaciones de Home Assistant con independencia de la disponibilidad de actualización.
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
