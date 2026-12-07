[English](../tailscale.md) · [Français](../fr/tailscale.md) · **Español**

# Tailscale

**Opcional** — a activar en *Administración › Funcionalidades › Opcional*.

Usa [Tailscale](https://tailscale.com): loco lee su tailnet por la API de Tailscale, **en solo lectura**, y muestra sus
dispositivos junto a su parque. No cambia nada en el tailnet ni instala nada.

**Índice** —
[Vincular el tailnet](#vincular-el-tailnet) ·
[Lo que muestra loco](#lo-que-muestra-loco) ·
[Routers de subred](#routers-de-subred) ·
[Derechos](#derechos) ·
[Si no funciona](#si-no-funciona)

---

## Vincular el tailnet

*Mi parque › Tailscale*, bloque **Acceso a la API de Tailscale**:

| Acceso | Cómo crearlo | A saber |
|---|---|---|
| **Cliente OAuth** (recomendado) | consola de administración de Tailscale › *Settings › Trust credentials* › cliente OAuth, con el único alcance `devices:core:read` | su acceso no caduca: loco obtiene de él un token de una hora en cada lectura |
| **Clave de API** | consola de administración de Tailscale › *Settings › Keys › Generate access token* | tiene todos los derechos de su creador y caduca a los 90 días como máximo |

**Tailnet**: deje `-` para el del acceso. loco comprueba el acceso leyendo el tailnet antes de guardarlo; el secreto se
cifra con la clave del servidor y no se vuelve a mostrar. loco accede a `api.tailscale.com` por HTTPS, a través del proxy
del servidor si lo tiene. **Desvincular** borra el acceso y la lista de dispositivos de loco — revoque después el cliente
o la clave en la consola de Tailscale.

## Lo que muestra loco

loco vuelve a leer el tailnet cada 5 minutos (**Volver a leer** para hacerlo enseguida). Para cada dispositivo:

- sus **direcciones Tailscale** (100.x y `fd7a:115c:a1e0::`) y su nombre **MagicDNS**;
- **conectado** al servidor de coordinación de Tailscale, o cuándo se vio por última vez;
- la **versión del cliente**, y *actualización disponible* cuando Tailscale lo indica;
- su **clave**: *no caduca*, *caduca en N días* (señalada por debajo de 14 días) o *caducada*;
- sus **rutas**: rutas de subred aprobadas, rutas *por aprobar* en la consola, *nodo de salida*;
- etiquetas, *compartido* (dispositivo de otro tailnet), *efímero*, *por autorizar*, *misma clave en varias máquinas*;
- el **equipo del parque** que es: misma dirección Tailscale declarada por el agente loco, si no, mismo nombre.

La parte superior de la página resume lo que requiere atención: claves caducadas o a punto de caducar, clientes por
actualizar, rutas pendientes de aprobación, dispositivos por autorizar. La ficha de un equipo muestra su entrada en el
tailnet, la página [Direcciones IP](fleet.md#direcciones-ip) lista las direcciones del tailnet, y la herramienta MCP / REST
`get_device` la devuelve en `network.tailscale`.

## Routers de subred

Un equipo que llega a loco por un **router de subred** Tailscale (un teléfono Android con *Usar subredes de Tailscale*,
por ejemplo) es visto por loco desde la dirección local del router, no desde la suya. loco lo reconoce: la dirección
local del router figura entre los puntos de acceso que anuncia Tailscale, y Mi parque muestra *via Tailscale · nombre del
router*, la ficha *router de subred Tailscale «nombre del router»: el equipo llega a loco por Tailscale*. Incluso sin la
integración, la dirección principal sigue siendo la dirección del equipo en la red local.

## Derechos

| Derecho | Lo que permite |
|---|---|
| **Consultar Tailscale** | la página Tailscale, volver a leer el tailnet |
| **Vincular Tailscale** (sensible) | guardar o quitar el cliente OAuth o la clave de API |

## Si no funciona

| Mensaje | Qué comprobar |
|---|---|
| *Tailscale rechaza el acceso (HTTP 401/403)* | el ID y el secreto del cliente, o la clave; el alcance del cliente OAuth debe permitir leer los dispositivos |
| *Tailnet no encontrado (HTTP 404)* | deje `-`, o indique el nombre exacto del tailnet |
| *API de Tailscale inaccesible desde este servidor* | el DNS y el acceso HTTPS saliente del servidor, o su proxy (*Administración › Configuración*) |

La última lectura sigue mostrándose cuando una nueva falla, con el error encima de la lista.

---

[← Volver a la presentación](../../README.es.md) · [Toda la documentación](README.md)
