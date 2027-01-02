[English](../connecting-devices.md) · [Français](../fr/connecting-devices.md) · **Español**

# Conectar los equipos

Repositorios, cachés y software: un comando por equipo, o una directiva de grupo para todo el dominio. Para gestionar los propios equipos (inventario, actualizaciones, control remoto), vea [Mi parque](fleet.md).

En **Linux › Paquetes**, cree primero los repositorios necesarios: distribución, número de versión
opcional y nombre en clave (por ejemplo `debian/trixie` o `ubuntu/noble`). Una futura versión se añade
desde esta página, sin modificar el código. Cada repositorio tiene sus propios archivos e índices firmados.

Los equipos confían en la autoridad local (`ca.crt`, desplegada por GPO o desde la página
*Administración › Sistema*), y luego:

```bash
# Debian / Ubuntu: repositorio local + caché APT
curl -fsSL https://<ip>:8443/linux/setup.sh | sudo sh
# … primera conexión, autoridad aún no importada (muestra su huella)
curl -fsSL http://<ip>:8088/linux/setup.sh | sudo sh -s -- --trust-ca
# Solo la caché, sin repositorio local
curl -fsSL https://<ip>:8443/linux/setup.sh | sudo sh -s -- --cache-only

# Rocky Linux, AlmaLinux, RHEL 8+: repositorio local elN + repositorios oficiales a través de la caché (--epel: también EPEL)
curl -fsSL https://<ip>:8443/rpm/setup.sh | sudo sh

# Flatpak: Flathub a través de la caché + repositorio local «loco»
curl -fsSL https://<ip>:8443/flatpak/setup.sh | sudo sh
```

**Fuera de la red de loco**

Si loco no responde, APT y DNF 4 pueden acceder directamente a los repositorios públicos. La comprobación de la conexión puede tardar hasta cinco segundos por dirección. APT puede seguir avisando de que el repositorio local no está disponible. Con DNF 5 o sin el complemento, DNF elige entre las direcciones disponibles.

Para Flatpak, el agente cambia al acceso directo a Flathub y desactiva temporalmente el repositorio local cuando detecta la interrupción. Los restaura en el siguiente contacto correcto. El cambio puede tardar hasta la siguiente ejecución del agente.

El agente 2.237.1 adapta las configuraciones existentes. Sin agente, vuelve a ejecutar el script de configuración de APT o RPM para activar esta función. El equipo necesita acceso directo a los repositorios públicos.

```powershell
# Windows, PowerShell de administrador: instala uno o varios programas del catálogo
irm 'https://<ip>:8443/win/i/7-zip,vlc' | iex
```

El script de Windows comprueba el SHA-256 de cada instalador, concede 30 minutos a cada uno (`$env:LOCO_TIMEOUT`)
y reconoce los códigos «reinicio necesario», «ya instalado» y «no aplicable».

Para Windows Update, hay dos formas de enviar las descargas de los equipos a loco, a elegir en la página
*Windows Update*: **por DNS** (el DNS de la red devuelve la IP del servidor para los dominios de actualización; se proporciona
un script para un DNS de Active Directory) o **por proxy, sin DNS** — loco incluye un proxy-caché (Squid) y
el agente ajusta el proxy WinHTTP de los equipos Windows gestionados hacia loco (por equipo, reversible, retirado si loco deja
de estar accesible). Ambos guardan en caché los mismos archivos inmutables y retransmiten el HTTPS sin descifrarlo. También se propone
el comando manual `netsh winhttp set proxy` (páginas *Windows Update* e *Inscripción*).

En Windows 11, Windows Update busca sus servicios (`tas02.sls.update.microsoft.com`) por el proxy
*automático* de Windows e ignora el proxy WinHTTP: detrás de un cortafuegos que corta Windows Update en directo, toda
búsqueda fallaba con 0x80072EFE. El agente pone por tanto también, a nivel del equipo, una configuración automática
(PAC) servida por loco en HTTP (`/agent/wu.pac`, requiere el *acceso HTTP de los equipos*): solo los dominios de Windows
Update pasan por loco, con vuelta al directo si el proxy no responde; todo lo demás, navegación incluida, sale en
directo. El agente no lo toca cuando el proxy del equipo ya está configurado por otro (directiva de grupo) o cuando una
cuenta tiene su propio proxy, y lo indica en el informe de Windows Update. **Portátiles**: en cuanto falla un contacto
y el proxy de loco no responde (otra red), el agente retira el proxy y el PAC — Windows Update sale en directo hacia
Microsoft — y los vuelve a poner en el primer contacto en la red de loco; un cambio de red provoca un contacto enseguida.

El proxy es global para el equipo: todos los servicios y programas WinHTTP pasan por loco, no solo Windows
Update. *Lo que retransmite el proxy*, en la página *Windows Update*, decide lo que acepta:

| Opción | Lo que sale por loco |
| --- | --- |
| *Todo el tráfico* (por defecto) | todo lo que piden los equipos, pero solo Windows Update se guarda en caché. Sus otros programas escapan entonces al filtrado de su cortafuegos, que solo ve a loco. |
| *Windows Update* | solo los dominios de la caché y los servicios de Microsoft que necesitan las actualizaciones. El resto recibe un rechazo, incluidas las actualizaciones de programas y los instaladores de los editores: el proxy de Windows vale para todo el equipo y no puede apuntar a unos pocos dominios. Los rechazos se listan por equipo y por dominio en la página. |
| *Sin proxy* | nada: los agentes retiran el ajuste en su próximo contacto y los equipos salen directamente. Windows Update pasa igualmente por loco si el DNS dirige los dominios hacia él. |

El script de Linux lee `/etc/os-release` y selecciona el repositorio que corresponde al equipo. Si ese repositorio
no existe, se detiene antes de sustituir la configuración. Las derivadas pueden elegir explícitamente
`--distribution ubuntu --suite noble`. Las fuentes APT usan el formato deb822 (`loco.sources`).

**Actualización desde 1.0.0**: el antiguo repositorio `/apt/` y los equipos ya conectados siguen funcionando.
La acción *Copiar a otro repositorio* conserva los originales. Compruebe la compatibilidad de cada paquete
y vuelva a lanzar el script en los equipos. `--legacy` permite conservar explícitamente el antiguo repositorio compartido.

---

[← Volver a la presentación](../../README.es.md) · [Toda la documentación](README.md)
