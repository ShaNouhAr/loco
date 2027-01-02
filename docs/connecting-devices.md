**English** · [Français](fr/connecting-devices.md) · [Español](es/connecting-devices.md)

# Connecting devices

Repositories, caches and software: one command per device, or a group policy for the whole domain. To manage the devices themselves (inventory, updates, remote control), see [My fleet](fleet.md).

In **Linux › Packages**, first create the repositories you need: distribution, optional version
number and code name (for example `debian/trixie` or `ubuntu/noble`). A future release is added
from this page, without changing the code. Each repository has its own files and signed indexes.

Devices trust the local authority (`ca.crt`, deployed by GPO or from the
*Administration › System* page), then:

```bash
# Debian / Ubuntu: local repository + APT cache
curl -fsSL https://<ip>:8443/linux/setup.sh | sudo sh
# … first connection, authority not yet imported (shows its fingerprint)
curl -fsSL http://<ip>:8088/linux/setup.sh | sudo sh -s -- --trust-ca
# Cache only, without the local repository
curl -fsSL https://<ip>:8443/linux/setup.sh | sudo sh -s -- --cache-only

# Rocky Linux, AlmaLinux, RHEL 8+: local elN repository + official repositories through the cache (--epel: EPEL too)
curl -fsSL https://<ip>:8443/rpm/setup.sh | sudo sh

# Flatpak: Flathub through the cache + local "loco" repository
curl -fsSL https://<ip>:8443/flatpak/setup.sh | sudo sh
```

**Outside the loco network**

If loco does not respond, APT and DNF 4 can contact public repositories directly. The connection check can take up to five seconds per address. APT may still warn that the local repository is unavailable. With DNF 5 or without the plugin, DNF chooses among the available addresses.

For Flatpak, the agent switches to direct Flathub access and temporarily disables the local repository when it detects the outage. It restores the repositories on the next successful check-in. Switching can therefore take until the next agent run.

Agent 2.237.1 updates existing configurations. Without the agent, rerun the APT or RPM setup script to enable fallback. The device needs direct access to public repositories.

```powershell
# Windows, administrator PowerShell: installs one or more programs from the catalog
irm 'https://<ip>:8443/win/i/7-zip,vlc' | iex
```

The Windows script checks the SHA-256 of each installer, gives each one 30 minutes (`$env:LOCO_TIMEOUT`)
and recognizes the "reboot required", "already installed" and "not applicable" codes.

For Windows Update, there are two ways to send the devices' downloads to loco, chosen on the
*Windows Update* page: **by DNS** (the network's DNS returns the server's IP for the update domains; a
script for an Active Directory DNS is provided) or **by proxy, without DNS** — loco ships a caching proxy (Squid) and
the agent sets the WinHTTP proxy of the managed Windows devices to loco (per device, reversible, removed if loco becomes
unreachable). Both cache the same immutable files and relay HTTPS without decrypting it. The
manual `netsh winhttp set proxy` command is also offered (*Windows Update* and *Enrollment* pages).

On Windows 11, Windows Update looks up its services (`tas02.sls.update.microsoft.com`) through Windows'
*automatic* proxy and ignores the WinHTTP proxy: behind a firewall that blocks Windows Update when it goes direct,
every search failed with 0x80072EFE. The agent therefore also sets, at machine level, an automatic configuration (PAC)
served by loco over HTTP (`/agent/wu.pac`, needs *HTTP access for machines*): only the Windows Update domains go to
loco, with a direct fallback if the proxy does not answer; everything else, browsing included, goes direct. The agent
leaves it alone when the machine's proxy is already set by someone else (group policy) or when an account has its own
proxy, and says so in the Windows Update report. **Laptops**: as soon as a check-in fails and loco's proxy does not
answer (another network), the agent removes the proxy and the PAC — Windows Update goes direct to Microsoft — and
sets them back at the first check-in on loco's network; a network change triggers a check-in at once.

The proxy is global for the device: every WinHTTP service and program goes through loco, not just Windows
Update. *What the proxy relays*, on the *Windows Update* page, decides what it accepts:

| Choice | What goes out through loco |
| --- | --- |
| *All traffic* (default) | everything the devices ask for, but only Windows Update is cached. Their other programs then escape your firewall's filtering, which only sees loco. |
| *Windows Update* | only the cached domains and the Microsoft services the updates need. Anything else is refused, including software updates and vendor installers: the Windows proxy applies to the whole device and cannot target a few domains. Refusals are listed per device and per domain on the page. |
| *No proxy* | nothing: the agents remove the setting at their next check-in and the devices go out directly. Windows Update still goes through loco if DNS points the domains at it. |

The Linux script reads `/etc/os-release` and selects the repository matching the device. If that repository
does not exist, it stops before replacing the configuration. Derivatives can choose explicitly with
`--distribution ubuntu --suite noble`. APT sources use the deb822 format (`loco.sources`).

**Upgrading from 1.0.0**: the old `/apt/` repository and the devices already connected keep working.
The *Copy to another repository* action keeps the originals. Check that each package is compatible,
then run the script again on the devices. `--legacy` explicitly keeps the old shared repository.

---

[← Back to the overview](../README.md) · [All the documentation](README.md)
