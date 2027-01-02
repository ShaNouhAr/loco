**English** · [Français](fr/fleet.md) · [Español](es/fleet.md)

# My fleet: the device agent

![My fleet: status lights, updates and resources of each device](media/en/parc.webp)

The `loco-client` agent (Windows and Linux) reports the devices' inventory and runs the actions it receives from loco —
updates, software, scripts, restarts. A device stays attached even when its IP address changes.

The **My fleet** page lists the devices that have the `loco-client` agent. To add one, open **Enrollment**
(navigation bar, or *Add a device* in My fleet): one tab per system (Windows; Debian, Ubuntu;
Rocky, AlmaLinux, RHEL) with the agent installer to download — **MSI**, **.deb** or **.rpm** package — and its
installation command, then the configuration of the repositories and caches (APT, DNF, Flatpak) and, on Windows, the
software of the catalog. The agent's files and commands contain the server's enrollment key. Without a
package, the command is still available:

```powershell
# Windows 10/11, Windows Server 2016+ (administrator PowerShell): installs the MSI, "loco-client" service
irm 'https://<ip>:8443/agent/windows.ps1?key=<key>' | iex
```

On a device that does not have loco's authority yet, this command fails ("Could not establish trust relationship for
the SSL/TLS secure channel"). The one on the *Enrollment* page therefore starts with a check that recognizes
loco's certificate by its SHA-256 fingerprint: it works without importing anything first, and refuses any other
certificate (interception). Run it in **Windows PowerShell** (not PowerShell 7).

```bash
# Debian, Ubuntu, Rocky Linux, AlmaLinux, RHEL (systemd): Python agent and systemd timer
curl -fsSL 'https://<ip>:8443/agent/linux.sh?key=<key>' | sudo sh
```

**DNS name, then IP.** When loco has a DNS name — the portal address, or failing that the name of its enterprise
certificate —, the preconfigured commands, Linux script, packages, MSI and APK try that name first,
then the server's IP. A DNS name often presents the certificate of an enterprise authority, which not every device
recognizes (new or off-domain device, agents' bundle without that authority); the IP presents loco's certificate,
recognized by the fingerprint of its authority. The device enrolls through the first address that answers, and the agent
keeps the other one as a fallback. The *Enrollment* page shows the addresses and their order. For an MSI deployed by hand or
by GPO, `SERVER` (or the `Server` registry value) likewise accepts several comma-separated addresses:
`SERVER=https://loco.company.lan:8443,https://192.168.1.10:8443`.

**Enroll straight into a group**: at the top of the Enrollment page, *Enroll devices into the group* switches
the MSI, the .deb/.rpm packages, the commands and the mass-deployment command (GPO, Intune) to the **group
key** (`g<id>-…`): a device enrolled with them joins that group (a device already enrolled joins it too, without
leaving its own). No agent to update: the group key takes the place of the server key. By default,
no group; *Enroll devices into this group* (⋯ menu of a group) opens the page on it. An account limited to
part of the fleet only enrolls into the groups assigned to its profile (never without a group: the device would leave
its fleet). *Change this group's key* (*Configure the fleet* right) voids its files and commands already
handed out; deleting the group does too.

- The agent contacts loco every two minutes when idle — and every ten seconds while an action is
  pending or has just run, so that it starts almost at once — and sends the inventory of the updates
  (Windows Update with the security fixes, APT, DNF, Flatpak), searched for again every 6 hours and after each
  action; *Check for updates* (device page, or the checked devices of My fleet) has it done at once.
  As soon as a device reports a version nobody had seen yet, loco also has the search redone by the devices it may
  concern (every Windows device for Windows Update; those with an older version of the software or package for winget,
  APT and DNF); each one confirms with its own sources. The inventory of the installed software is also
  reported, on Windows (installed programs) as on Linux (APT/RPM packages with version, architecture and size,
  Flatpak applications); it is shown on the device page in My fleet. On Linux as on Windows, the
  *Specifications* section (*Details* tab) also shows the processor (physical cores and logical processors), the
  memory, the system disk, the kernel or Windows version, virtualization, and the hardware configuration:
  machine and serial number, motherboard, BIOS, memory modules (slot, size, type, speed, manufacturer)
  and physical disks (model, size, SSD or hard drive — "—" when the device does not know, on a virtual
  machine for example), graphics cards (name, video memory, driver version).
- **NVIDIA driver (Windows)**: the *Updates* tab of a device with an NVIDIA card compares its driver with the
  latest *Game Ready* driver NVIDIA published for that card; *Update the driver* has the agent download it
  from download.nvidia.com (about 1 GB), check it (NVIDIA signature) and install it with no window and no restart —
  the screen flickers for a few seconds. Never included in *Update* or *Update everything*. Right: *Update a
  device*. On Linux, the driver is a system package. When a Linux device enrolls, its software and specifications
  show from the first contact, and the count of updates follows once the first network scan is done.
- **Status lights**: green, no updates; orange, 1 to 9 updates; red, 10 updates or more.
  The total adds up system, Flatpak and software (loco's catalog, and winget on Windows). The red threshold can be
  set in My fleet, as well as what the badge counts: *System only* keeps a device up to date with Windows Update (or
  its packages) green even if some software does not update; software behind stays flagged separately (Software
  badge of the list, device page). The same choice exists per device (*Status badge*, *Updates* tab) and per group
  (group menu): the device's own setting wins, then its groups' (if they disagree: system and software), then the
  fleet's. When only software is behind, the list says *system up to date* next to it; the *Situation* filter
  offers *System to update* and *Software to update*. Software that the device's network does not let download
  (see below) shows as *waiting for the network* and does not count in the badge.
  A missing or incomplete inventory, or a device without recent contact, is grey, without skewing the count.
- **Actions**: *Update* (one device) or *Update everything* (the whole fleet, all systems), with an optional
  restart; install or update a catalog application; inventory; restart; agent removal. An action already started
  shows above the buttons of its row; only the button of that action disappears (an agent update or an inventory in
  progress leaves *Update* available).
  These actions use a closed list; administrators also have the interactive terminal described below.
- **Devices ticked in My fleet**: a bar says how many devices are selected (across all pages) and offers
  *Restart*, *Update system*, *Update software* and *Update everything*; the *More* menu adds *Update, then restart if needed* and
  *Turn on remote wake*. A device that is already restarting or changing its system version, or an Android device, is
  left out and counted. Rights: those of each action on a device. An offline device does not show
  "restart required" and is not counted among the restarts to do: switched off, it restarts when powered on;
  if it was only unreachable, its agent says so again when it comes back.
- **Home Assistant and Proxmox** (optional features, once linked): their rows behave like
  the devices'. *Update everything* and the whole-fleet schedule update them too (Home
  Assistant with a backup first) and the button's number counts them; *Update this group* does not touch them,
  they belong to no group. They can be ticked, follow the filters (*Status*, *System › Home Assistant* or
  *Proxmox VE*, *Situation*), the search (Ctrl K included) and the live refresh, count in the page's numbers
  and in the overview ring, and their tasks appear in *Updates*. A Proxmox server
  also restarts with a selection, *Update, then restart if needed* or the button on its row
  when a restart is required — but only after the updates in progress on the fleet's devices have finished (an
  hour at most), since all its machines stop with it. Rights: those of Home Assistant and Proxmox.
- **Custom name**: a device's page (*More → Custom name…* menu) lets you give it a more
  meaningful name, shown instead of its hostname in My fleet and in the search; the hostname stays visible.
  *Name devices* right (Administrator and Operator).
- **Pages followed live**: My fleet, a device's page, script runs, deployments, network devices, Home Assistant,
  Proxmox, Wazuh, backups, file shares and the Android catalog follow the fleet without reloading. The server tells an
  open page as soon as what it shows changes (WebSocket channel of the relay, `/live/ws`, through nginx with the
  portal's access rules), then sends only the parts of the page that changed, merged in place: no blinking, the scroll
  position, open menus, expanded logs and the chosen tab stay. Without that channel (hidden tab, relay off), the page
  reads its state on its own as before. A page shown again by the Back or Forward button catches up at once. The part where you are acting (typing, ticked boxes, selected text, open menu)
  waits until you are done, and only that part: an *Updates paused* pill says so, with *Update* not to wait. "Seen
  3 min ago" moves on its own in the browser, and each device's last check-in comes with every reading. A transient
  error (loco restarting) is retried a moment later, never by reloading onto an error page.
- **Actions without reloading**: the forms of these pages (cancel an action, update, rename, settings of the device…)
  are sent in the background: the page updates in place, the message shows as a notification, and the page stays where
  it was. The heavy tabs of a device's page (*Packages*, *Installed software*) are sent when opened. Hovering a link of
  the portal preloads its page (never a download or an action), and moving from one page to the next cross-fades
  instead of going blank (browsers that support it).
- **Updates one by one, live**: on a device's page, the *Updates* tab lets you tick
  some system updates (APT/RPM packages, Flatpak applications, or Windows updates) and start
  *Update the selection*; *Update* still does everything. While it runs, the page follows the progress
  without reloading: step (preparation, download, installation), package or update in progress, progress
  bar, and in the table the finished items (✓) and the one in progress. On Windows, the updates
  install one by one (servicing stack first) and an error no longer stops the next ones. Agents 2.120.0 and
  later (they update themselves); the MCP tool `update_device` accepts the same selection (`updates`, `flatpak`).
- **Software outside the catalog (Windows)**: the installed programs that winget can track (7-Zip, Notepad++, VLC,
  Remote Desktop Manager…) show in the *Updates* tab, next to the Windows updates, with their
  installed version and the new one ("25.01 → 26.06"), without entering loco's catalog. The agent lists the
  installed programs with `winget export` (SYSTEM account, with the winget of Microsoft's App Installer package); loco
  compares their versions with its winget index, renewed every day. They can be ticked like Windows updates, and
  *Update* (one device, the whole fleet, schedules) updates them all; the agent runs `winget upgrade` for
  each, silently, and the download comes from the vendor, as with winget. An application also present in
  loco's catalog follows the catalog's path. An application published only in English also updates on a Windows
  in French (the agent tries again accepting the English installer). What winget cannot update on a
  device is set aside, with its reason, as long as its version does not change; the components that Windows or their vendor
  keep up to date (App Installer, Edge, WebView2, Teams, OneDrive, Terminal) are never offered. Limits: the
  programs installed for a single user (in their profile) are not seen by the SYSTEM account; without App Installer (some editions of Windows Server), the page
  says so and only the Windows updates remain. Agents 2.175.0 and later.
- **Software that cannot be downloaded (Windows)**: loco reads each software failure in the agent's report and
  classifies it: network (download refused, name not found, connection reset), rights or busy device (access denied,
  locked file, Windows Installer busy), installer. A network failure is retried less and less often (1 h, then 2, 4…
  up to 24 h; the device page says when), no longer counts in the device's badge, and loco fetches the installer of
  the winget manifest itself (SHA-256 of the manifest checked), keeps it in its cache (6 GB at most, 30 days unused)
  and serves it to the device: the agent 2.225.0 and later downloads it from loco with loco's authority, checks the
  same SHA-256 and installs it silently, without going out to the Internet. Ticked by hand on the device page, the
  software is always tried.
- **Google Play Games (Windows)**: winget's catalog carries the version of Google's installer (159.x), not the
  application's (26.x), and its installer only reinstalls the base version: winget always believes it is out of
  date and never updates it. The agent asks **Google Updater**, present on the device, which knows the channel and the
  device's cohort (Google rolls out gradually): *Updates* shows the version Google offers to this device, and *Update*
  has Google Updater install it (agents 2.218.0 and later).
- **Software set aside, and repairing it (Windows)**: what winget cannot update on a device leaves the pending
  updates, but the device page keeps it in *Software set aside*, with the reason and two buttons: *Reinstall*
  (loco downloads the latest installer, uninstalls the software, then installs it — the download comes first, so a
  device never loses a program that could not be put back; an installation interrupted by a shutdown is picked up at
  the next update) and *Retry* (the software simply goes back in the list). When winget refuses to upgrade because
  the installer technology changed (0x8A15008E), loco repairs it by itself, once per version. Right: *Update a
  device*. Agents 2.214.0 and later.
- **Update to a new version of the system**: when the next major version is published, the device's
  page says so ("Update to Debian 13 (trixie)", next to the system's name and at the top of the *Updates*
  tab), as does My fleet, which also has the *Situation › Update to a new version* filter. The status light does not
  change: it is information. The button starts the upgrade, which always ends with a restart:
  - **Debian**: the next version, as soon as the device's archive publishes it as the stable version. The agent first
    updates the current version, refuses to start if there are held packages left (including loco's blocks) or
    inconsistent packages, then switches the repositories to the new version (`bookworm`, `-updates`, `-security`,
    `-backports` → `trixie`…, loco's repository included) and keeps a copy of the old files. A third-party repository that does not
    publish the new version yet is disabled (commented out, never deleted), and the report names it. The disk space
    is checked before installing anything; if the new repositories cannot be read or space is short, the repositories
    are put back as they were. Then `apt-get upgrade` and `full-upgrade`, with no questions (modified configuration
    files kept), and a restart.
  - **Ubuntu**: the version that `do-release-upgrade` offers according to the device's setting (LTS only by default). The
    current version is updated first; if it requires a restart, the device restarts and the upgrade
    resumes on its own. Ubuntu's official tool does the rest, with no questions, then loco's repository is put back for the
    new version.
  - **Fedora**: the next version as soon as it is published; `dnf system-upgrade` downloads it, then the device restarts
    to install it offline, and loco checks the version when it is back.
  - **Windows**: the new version that Windows Update offers (Windows 11 from Windows 10, 24H2 → 25H2…). It no longer
    goes with *Update*: only through this button, then Windows finishes it at the restart. My fleet shows the
    current version next to the system ("Windows 11 Pro 25H2"), so you see where the device starts from. Windows
    Server, named after its year, shows its build and revision ("Windows Server 2025 Standard · 26100.4349"),
    Debian its point release (13.2); the *System* filter lists each version (Windows 11 25H2 and 26H2, Debian 12
    and 13, Android 16 and 17). In the *Resources* column, a device offline shows its last reading in grey, with
    its date; the processor of an Android device is "n/a" (Android no longer lets an app read it), or read through
    adb when the device is paired.
  - Rocky Linux, AlmaLinux and RHEL are not concerned: moving from one major version to the next there requires Leapp
    or ELevate and manual checks.

  On Linux, the upgrade runs in its own service, outside the agent: it survives an agent restart and
  has no time limit (loco reports it as failed with no result after 24 h). Its progress shows live
  (step, packages) and its full log stays on the device (`/var/lib/loco-client/os-upgrade/upgrade.log`). In the
  meantime, loco sends nothing else to the device. Rights: *Update a device* and *Restart devices*. Agents
  2.171.0 and later.
- **Following the updates** (*My fleet → Updates*): the updates and restarts of your fleet, live. **In progress**:
  step, bar and packages or Windows updates one by one (installed, in progress, failed). **Pending**: what each row
  is really waiting for (next contact, schedule, device offline); a pending action does not expire, it goes when the
  device is back, and *Cancel* removes it. **Finished**: 24 hours on this page, failures first with their reason, then in the device's history.
- **Schedules** (*My fleet → Schedules*): updates, restarts and scripts started **once, every day, every
  week** (days of your choice) **or every month** (fixed day or last day), in the server's time, on the whole fleet,
  groups (members resolved at each run) or devices. You can also schedule in context: calendar button next to
  *Update* and *Restart* on a device's page, *Schedule…* next to *Update everything*, and a "Now /
  Schedule" choice when running a script. A plain-language summary ("Every Tuesday and Thursday at 02:00 · next run…")
  goes with the input; a device's page lists the schedules that concern it. A schedule that is due becomes
  an action sent at the agents' next contact; a missed occurrence is not caught up. Pause, resume and
  deletion from the list. A script modified after it was scheduled pauses the schedule (only what was
  reviewed runs); an action still queued can be cancelled from the device's page. Rights: those of the scheduled action (update,
  whole fleet, restart, run scripts), checked again when sending to the devices; restarting a group or the whole
  fleet also requires the "whole fleet" right. Android devices do not restart on a schedule.
- **Identity**: each device has its own identifier and token, independent of its address. A device that changes
  IP (DHCP, another site, VPN) stays in the fleet; only *Remove the agent*, pushed from loco, detaches it. Reinstalling
  the agent keeps the device's page: the agent proves it holds its token, without presenting it. The enrollment key
  alone therefore cannot take over a device: whoever presents the identifier of an already enrolled device without that proof
  (restored disk, clone, removed device) is enrolled as a new device, and the audit log notes it.
- **Security**: loco's HTTPS authority is pinned by the agent (SHA-256 fingerprint) without changing the device's
  certificate store; installers checked by SHA-256; tokens stored hashed on the server.
- **.deb and .rpm packages**: produced by loco for this server (address, pinned authority and key included), they
  install with `sudo apt install ./loco-client_<version>+depots_all.deb` or
  `sudo dnf install ./loco-client-<version>-1.depots.noarch.rpm` and enroll the device at once. This
  recommended variant also configures loco's repositories and cache (authority entrusted to the system); the
  "agent only" variant (`loco-client_<version>_all.deb`, `loco-client-<version>-1.noarch.rpm`) leaves the repositories alone.
  Moving from the agent only to the full package is an update that keeps the enrollment; uninstalling the package
  removes the agent (and, for the full package, the repository configuration). The package only contains the installation
  scripts: the agent then updates itself. They can also be downloaded from the device, over HTTPS or through
  the bootstrap HTTP port (`/agent/loco-client.deb?key=…`, `&depots=1` for the full variant).
- **Windows, downloaded MSI**: the *Enrollment* page offers the MSI as a direct download (public link, which can also
  be opened from the device's browser) and the `msiexec` command to run as administrator with the server's address, key
  and fingerprint; a simple double-click installs the service without enrolling it.
- **Windows at scale**: hand out `loco-client.msi` (GPO, Intune, SCCM) and set `Server`, `Key` and `CaSha256`
  under `HKLM\SOFTWARE\Policies\loco\Client`, or `msiexec /i loco-client.msi SERVER=… KEY=… CA_SHA256=… /qn`.
  The MSI is published with each version; the server downloads it from GitHub at the first installation
  (fingerprint checked) or uses the one placed in `portal/agents/`. It is not signed (no code-signing
  certificate): SmartScreen may warn during a manual installation.
- **Software**: in *Windows software*, filling in the name shown in Windows and the version lets loco spot the
  devices to update. The *Software center* imports an application with this information; *Check for WinGet updates*
  updates the applications that come from winget, then the devices concerned turn orange.
  An installer that opens a window cannot finish from a service: loco notices one that neither says nor does
  anything for ten minutes, stops it with everything it started — otherwise it would hold the Windows Installer
  lock and block every other installation — and retries it in the signed-in user's session. If it stays stuck even
  there, the software is set aside with its reason until its version changes.

The agent updates itself along with loco. On Windows, the installer lays down the whole new version before
removing the old one: a device switched off abruptly in the middle of an update keeps a working agent (the old one or the
new one) and resumes it later. Only the installer of the running version stays cached
(`C:\ProgramData\loco-client`), and the update's log (`update.log`) is written there line by line.

An installer stopped by loco can leave its installation open *inside* Windows Installer (a custom action still
waiting): every MSI installation of the machine is then refused with 1618, the agent's update included, although
the lock looks free. loco closes what it leaves behind right away. An installation that occupies Windows Installer
when loco has to install is **waited for** while it is recent (ten minutes at most, then the rest of the series is
postponed): it may be the uninstall of an old version started by the previous installer, and stopping it can leave
Windows Installer unusable (1601) until a restart — as Intune, ConfigMgr or Winget-AutoUpdate do, loco never stops
it. Only an installation **stuck for more than 30 minutes** is stopped (Windows rolls it back), then the Windows
Installer service as a last resort. A busy refusal (1618) does not count as a failed agent update (retried two
minutes later), and a restart of the machine starts the agent update attempts over. For a machine already blocked,
the built-in script *Libérer Windows Installer* (Scripts) frees it, or restart the machine.

**The agent update comes first**, as with Winget-AutoUpdate or Tactical RMM: its code is what changes the most from
one version to the next (installers, Windows Installer, Windows Update). On Windows, an update or a software
installation waits for the new agent (*after the agent update* on the device's page), for an hour at most; a passing
refusal such as "Windows Installer busy (1618)" does not lift the wait, only a real failure does. If loco is updated
*during* a long series, the agent sees it at its next progress report and stops before the next item: what is
installed stays installed, the action goes back to the queue, the agent updates itself, and the new agent resumes
the rest.

**Windows Update cut off** (0x80072EFE, 0x80072F8F…) while the machine "has Internet": a browser can go out when
Windows Update — running as SYSTEM, through the WinHTTP proxy, with pinned certificates — cannot. The agent then
tests the path the way Microsoft's troubleshooting does and names the fault in the report: the WinHTTP proxy (which
one, refusing or silent), the DNS sending Windows Update's servers to a private address or to loco, a firewall
cutting HTTPS, or **TLS inspection** (certificate issued by the firewall instead of Microsoft — exempt
`*.update.microsoft.com`, `*.delivery.mp.microsoft.com` and `*.windowsupdate.com`). If loco's own proxy is what cuts
Windows Update while the machine reaches Microsoft directly, Windows Update goes direct for 24 hours and the search is
retried. The same check runs on demand, without changing anything: `"C:\Program Files\loco-client\loco-client.exe" wu-diagnose`
(administrator prompt). When the network is fine, the built-in script *Réinitialiser Windows Update* (Scripts) stops its services, sets its
cache aside (SoftwareDistribution, catroot2) and starts them again.

![A device's page: live monitoring and over 24 hours](media/en/poste.webp)

![Fleet updates, followed live](media/en/mises-a-jour-fixe.webp)

**Changing the server's address**: first announce the future address (*My fleet › Server address for agents*,
or `sudo loco-fleet announce https://192.168.1.20:8443`), wait until every device has been told
(`loco-fleet servers`), then change the address (`install.sh --host`, or `setup-loco` on the appliance, which makes the announcement
itself). The agents move to the new address on their own, after checking loco's HTTPS authority; a device
left off during the whole announcement re-enrolls with the installation command (same identity). The Linux agents
also update their APT proxy and their repositories; a device configured by `setup.sh` without an agent must run it again.

![Schedules: recurring updates and scripts](media/en/planifications.webp)

**Deploying in waves**: in *Update everything* and when confirming a deployment, choose *In waves*, the number
of devices per wave, the wait between two waves, the failure threshold and, if needed, a pilot group. A wave only goes
if the previous one has at least one success and fewer failures than the threshold; otherwise everything pauses, the
overview flags it, a notification goes out, and you decide what comes next. A device that is off does not block. The
schedules and the actions on ticked devices always go all at once.

**User approval before the remote desktop** (off by default): required on a device (device page, *Details* tab) or on all
the devices of a group (*Device groups*, group menu), or requested for one session (*More* menu of the device page). The person in front of the device accepts or refuses in a window,
before any capture. No answer within a minute, or a locked screen, counts as a refusal. If nobody is signed in, the desktop
opens without asking. On Linux, zenity or kdialog is needed. The terminal and the files are not concerned.

![Blocked updates, on the whole fleet or on a group](media/en/blocages.webp)

**Blocking an update**: *Blocks* tab of My fleet, or *Block* on its row in a device's page. A package (Linux)
or a KB or a title (Windows), with "*" as a wildcard, on the whole fleet, a group or a single device. *Ignore here*, on
a software of a device's page, blocks it on that device only (like a winget pin): it no longer counts in its badge. loco no longer installs it, whatever the
path: device, whole fleet, waves, schedules, AI assistants. On the device, Debian and Ubuntu hold the package
(`apt-mark hold`), which also applies to their automatic updates, and Windows hides the update, except those it
enforces. With DNF, only the updates started by loco are concerned. An application updated by winget (Windows) is blocked
by its name or its winget identifier ("VLC*", "7zip.*"). Flatpak and loco's catalog software are not concerned.

**System or software only**: in My fleet, each row and the bar of selected devices offer *Update everything*, *Update
system* (Windows Update, APT, DNF, Flatpak, without software) and *Update software* (Windows devices: loco catalog and
winget, without Windows Update). A row only shows the useful button when a single kind of update is pending. The
*Update everything* window at the top of the page can also be limited to the system; devices with only software behind are
then left out.

**Interrupted actions**: the agents (2.225.0 and later) keep the action in progress and their reports on disk
(`%ProgramData%\loco-client\current.json` and `results.json` on Windows, `/var/lib/loco-client/` on Linux). A
report that could not be delivered (network cut at that moment) is delivered at the next contact. An action cut by a
restart of the device or of the agent is reported with its cause — on Windows, the System log says who requested
the restart (Windows Update, someone: event 1074) or that the shutdown was abrupt (6008, 41) — and an update, an
installation or an inventory cut by a planned restart or by an agent update starts again by itself, once. With an
older agent, an action that had reached its last step says *Result lost* (the device finished it, its report never
arrived; the inventory that follows says what is left). A long installation says since when it has been running; the
agent stops an installer after 30 minutes.

**Uninstalling any software**: a trash button on each line of a device's software, confirmed before anything starts:
- **Linux**: every package (dependencies included), Flatpak and Snap. loco first simulates the removal: if other
  packages would go with it (those that depend on it), or packages the agent needs (python3, systemd), nothing is
  removed and the device page says what would go, with *Uninstall anyway*. apt and dnf keep their own protections
  (essential packages).
- **Windows**: every program of *Installed apps*, installed for the machine or for an account signed in on the device
  (removed in that person's session), and Microsoft Store apps (for every account, and no longer set up for new
  ones). loco picks a silent way: Windows Installer, the program's silent command, Inno Setup, NSIS, otherwise winget;
  an uninstaller that would only open a window is marked *by hand* (start it from the remote desktop). An uninstaller
  that waits for a window is stopped after five minutes.
- **Android**: every app installed by a person (system apps stay). A device paired over adb is handled at once,
  with no question on it; otherwise the loco app asks Android, which shows its confirmation on the device.

The loco agent itself is removed with *Remove the agent*. The MCP tool `uninstall_software` does the same.

**Waking a device that is off** (Wake-on-LAN): *Wake* button on the device's page. It only appears if
the device had a connected Ethernet card at its last contact, never over Wi-Fi, and if the server or a device that is on is on the
same network: a wake-up packet does not cross routers. The device's page shows its cards and, otherwise, why
wake is not available. *Enable wake* (device page, or selection) asks the agent to turn it on for its Ethernet
cards and keep it on: on Linux, it applies it again at each contact, because a restart often resets it. It must
also be allowed in the BIOS, which the agent cannot do.

**Changing the interface port**: *System › Network › Web interface port*. The new port opens next to
the old one, so nothing is cut off. The agents learn it at their next contact and the page counts those that
know it. Then open the interface on the new port and close the old one from there: the agents switch
on their own, HTTPS repositories included. Think of the firewall in front of the server, the bookmarks, the MCP clients, the monitoring
and, with SSO, the redirect address declared at the identity provider. On the command line: `install.sh
--https-port N --https-old-ports "OLD"`, then `--https-old-ports ""` to close. Under Docker (`LOCO_HTTPS_PORT`) and on
a Windows server (`install.ps1 -HttpsPort`), first announce the new address to the agents: there is no dual listening.

**Opening loco by its name**: *System › Network › Portal address*. It is the address of the browsers and of the SSO redirect;
the agents and the enrollment keep theirs, so nothing changes for the fleet. The certificate must cover this name: for a
loco certificate, tick *Add this name to loco's certificate*; for an enterprise certificate, request one that
covers it. The page lists the redirect URLs to declare again at the SSO providers. On the command line: `loco-config
portal-url https://loco.example.lan:8443 [--add-to-certificate]`, and `--default` to go back to the agents' address. Under
Docker: `LOCO_PORTAL_URL`. On a Windows server: `install.ps1 -PortalUrl`.

**Names the server's DNS does not resolve**: *System › Network › Internal names*, or directly from *Check
configuration* of an SSO provider. They go in a dedicated block of `/etc/hosts`, rebuilt after an update or
`setup-loco`. The DNS servers of the Windows Update cache (`--resolvers`) do not change. Under Docker: `extra_hosts`.

On Windows, the MSI also installs **loco-tray.exe**, started in each user session. Its dot mirrors the state in My fleet: green with no updates, orange from 1 to 9 updates, red from 10 (adjustable threshold). An unavailable or outdated state is grey. The menu and the double-click only show details: **no update action is available to the user**. The companion does not contact the server and reads no token; it reads a public state file, which standard users can only read. The privileged service alone is responsible for the actions received from loco.

## IP addresses

**Every address of a device, recognized.** Agents 2.220 and later describe their network cards (name, type, addresses
with their prefix, temporary IPv6 privacy addresses). The device page (*Details* tab) lists each address with its kind:
*Local network*, *Tailscale*, *VPN*, *Mobile data*, *Virtual* (Docker bridges, Hyper-V, WSL, VirtualBox), *IPv6*,
*Public*. With an older agent, the kind is deduced from the range until the agent updates itself.

**Main address**: the one My fleet shows. It is the address loco sees the device from when the device declares it (but
never a Docker bridge), otherwise the most useful one it declares: the local network IPv4 before Tailscale, a VPN, mobile
data, then IPv6 — never a temporary IPv6. A phone whose traffic goes through a Tailscale subnet router no longer shows an
IPv6 address instead of its Wi-Fi address.

**Seen through**: when loco sees a device from an address it does not declare, the device page says what stands in between
— a Tailscale subnet router (named when the [Tailscale integration](tailscale.md) is linked), another device of the fleet
acting as a router, or a router / NAT.

**Addressing plan**: *My fleet › IP addresses* gathers the networks of the fleet and of the loco server and, for each, who
uses each address: devices (as their agent reports; an address declared by two online devices is flagged *duplicated*, an
offline device keeping an old address is only shown as *former address*), devices found by a scan, noted addresses. The
free ranges help choose a static address. The Tailscale addresses and the other addresses (VPN, mobile data, IPv6) come
below.

- **Scan the network** (right *Manage the addressing plan*): only on the loco server's own networks (1,024 addresses at
  most). loco sends one datagram to each address, which makes the system ask for its MAC address (ARP): the devices that
  are there answer, even when their firewall ignores ping. No privilege is needed and nothing is installed or changed on
  the network. Each device found is recorded with its MAC address and DNS name (and recognized when the MAC is that of a
  fleet device); a device not seen again for 30 days is forgotten.
- **Note an address** (same right): *Office printer*, *DHCP reservation*… An empty note removes it. A noted address is
  no longer counted as free.
- A profile limited to part of the fleet sees the addresses of its devices only, without scan results or notes.

The `get_device` tool (MCP and REST API) returns the same details in `network`: each address with its kind, card and
prefix, the main address, what stands between the device and loco, and its tailnet entry.

## Scripts

![Script library and run history](media/en/scripts.webp)

**My fleet → Scripts** gathers a library of **PowerShell** (Windows) and **shell** (Linux) scripts with their description, their author and their version: each change of content or system creates a new version. **Run** opens the selection of devices and device groups; only the active devices of the right system are kept. The reviewed version must be the one that runs: a script modified in the meantime has to be reviewed again.

The content sent is frozen at run time with its SHA-256 fingerprint, checked by the agent before running the script as **SYSTEM** (PowerShell without a profile) or **root** (`/bin/sh`, or the interpreter of the first `#!` line), with a 30-minute time limit. The run's page follows each device live: state, exit code, standard output and errors. The devices that have not received the script yet can be cancelled; a script already sent runs to the end. The results can still be viewed after the script is deleted.

The rights **View scripts**, **Manage scripts** and **Run a script on devices** are separate; the last two are sensitive and reserved to administrators by default. The run right is checked again before sending to the agent. Windows and Linux agents 2.14 or later.

---

[← Back to the overview](../README.md) · [All the documentation](README.md)
