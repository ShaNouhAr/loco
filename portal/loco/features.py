"""Fonctionnalités générales activables : masquées et bloquées (pages, API, agents) quand un administrateur les coupe."""
import json

from flask import abort, flash, g, render_template, request, session

from . import app, config
from .i18n import L_, _
from .auth import audit, login_required
from .db import db
from .util import back

SETTING = "features_disabled"

# clé -> (libellé, description, dépend de, interrupteur de service de l'appliance)
FEATURES = {
    "apt": (L_("Paquets APT"), L_("Cache des paquets Debian/Ubuntu, dépôt local et script de configuration des postes."), (), ""),
    "rpm": (L_("Paquets RPM"), L_("Cache et dépôts locaux RHEL, Rocky et AlmaLinux."), (), "RPM_ENABLED"),
    "flatpak": (L_("Flatpak"), L_("Cache Flathub et applications Flatpak internes."), (), "FLATPAK_ENABLED"),
    "wu": (L_("Cache Windows Update"), L_("Mises à jour Windows téléchargées une fois puis servies en local."), (), "WU_ENABLED"),
    "wu_proxy": (L_("Proxy Windows Update (sans DNS)"), L_("Dirige automatiquement les postes Windows gérés vers le cache par leur proxy WinHTTP (Squid), sans redirection DNS. L'agent pose et retire le réglage."), ("wu", "fleet"), ""),
    "fleet": (L_("Mon parc et agents"), L_("Postes équipés de l'agent : inventaire, mises à jour, actions, groupes de machines."), (), ""),
    "windows_apps": (L_("Logiciels Windows"), L_("Catalogue local, centre de logiciels, groupes de logiciels et déploiements."), (), ""),
    "remote": (L_("Accès distant"), L_("Terminal et bureau à distance (console noVNC) par l'agent."), ("fleet",), ""),
    "scripts": (L_("Scripts"), L_("Bibliothèque de scripts PowerShell et shell exécutés sur les postes par l'agent."), ("fleet",), ""),
    "directories": (L_("Annuaires LDAP et RADIUS"), L_("Connexion avec un compte d'annuaire ; comptes locaux toujours disponibles."), (), ""),
    "alerts": (L_("Alertes et notifications"), L_("Notifications par e-mail et webhook sur l'état du serveur et du parc."), (), ""),
    "mcp": (L_("MCP et API"), L_("Un LLM, par son client MCP (Claude Code, Codex, Cursor, VS Code…), ou vos scripts, par l'API REST, consultent et pilotent loco avec une clé qui n'ouvre que les outils activés pour elle."), (), ""),
    "android": (L_("Appareils Android"), L_("Vos appareils Android équipés de l'application agent : écran distant, fichiers, assistant IA, et applications des dépôts F-Droid ou de Google Play installées depuis loco."), ("fleet",), ""),
    "homeassistant": (L_("Home Assistant"), L_("Votre Home Assistant relié par SSH avec une clé propre à loco : versions, mises à jour du cœur, du système et des modules complémentaires, sauvegardes, état de santé, redémarrages et terminal."), (), ""),
    "proxmox": (L_("Proxmox VE"), L_("Vos serveurs Proxmox reliés par un jeton d'API : sauvegarde des machines virtuelles et des conteneurs, à la demande ou planifiée, sur le stockage de Proxmox de votre choix (disque, NAS, Proxmox Backup Server), avec la conservation voulue, réunie avec les sauvegardes de loco et de Home Assistant dans Administration › Sauvegardes. Relié aussi par SSH avec une clé propre à loco, le serveur apparaît dans Mon parc : mises à jour, redémarrage et terminal."), (), ""),
    "network": (L_("Équipements réseau"), L_("Vos switchs Cisco (IOS, IOS-XE, Small Business) et Extreme (EXOS / Switch Engine, VOSS / Fabric Engine) et vos pare-feu Stormshield, reliés sans agent avec un compte de l'équipement : état et ports dans Mon parc, sauvegarde planifiée de la configuration avec l'historique de ses changements, terminal, redémarrage et installation d'un firmware déposé dans loco."), (), ""),
    "samba": (L_("Partages de fichiers"), L_("Le serveur loco partage des dossiers sur le réseau (SMB, comme un NAS) : chaque partage vit sur une partition déjà en service, avec une taille limite, et s'ouvre aux comptes loco choisis, en lecture ou en écriture, avec un mot de passe de partage propre à chacun."), (), ""),
    "tailscale": (L_("Tailscale"), L_("Votre tailnet lu par l'API de Tailscale (client OAuth ou clé d'API, en lecture seule) : appareils, adresses Tailscale et noms MagicDNS, connexion, version du client, clés qui expirent, routes de sous-réseau en attente d'approbation. Chaque appareil est rapproché du poste du parc correspondant, et loco reconnaît les postes qui le joignent par un routeur de sous-réseau Tailscale."), (), ""),
    "wazuh": (L_("Agent Wazuh"), L_("Installe l'agent Wazuh sur les postes du parc, réglé pour votre manager, et suit son état : le paquet officiel est téléchargé et vérifié par loco, puis remis aux postes par leur agent loco. Au retrait, loco peut aussi effacer l'entrée du poste sur le manager."), ("fleet",), ""),
}

# Fonctionnalités expérimentales : désactivées par défaut, activables par un administrateur.
EXPERIMENTAL = {"android", "network"}
EXPERIMENTAL_SETTING = "features_experimental"
# Fonctionnalités facultatives : abouties, mais hors du cœur de loco et sans intérêt pour tout le monde. Désactivées
# par défaut elles aussi, à activer si l'on en a l'usage.
OPTIONAL = {"homeassistant", "proxmox", "wazuh", "samba", "tailscale"}
OPTIONAL_SETTING = "features_optional"
OPT_IN = {EXPERIMENTAL_SETTING: EXPERIMENTAL, OPTIONAL_SETTING: OPTIONAL}

# Module de la page -> fonctionnalités nécessaires ; quelques pages partagées sont précisées par leur nom.
MODULES = {"loco.linux": ("apt",), "loco.rpmrepo": ("rpm",), "loco.flatpak": ("flatpak",), "loco.wupdate": ("wu",),
           "loco.winapps": ("windows_apps",), "loco.winget": ("windows_apps",), "loco.deployments": ("windows_apps", "fleet"),
           "loco.fleet": ("fleet",), "loco.remote": ("fleet", "remote"), "loco.scripts": ("fleet", "scripts"), "loco.schedules": ("fleet",),
           "loco.directories": ("directories",), "loco.alerts": ("alerts",), "loco.mcp": ("mcp",), "loco.mcp_oauth": ("mcp",), "loco.mcp_install": ("mcp",),
           "loco.android_apps": ("fleet", "android"), "loco.adb": ("fleet", "remote", "android"),
           "loco.homeassistant": ("homeassistant",), "loco.wazuh": ("fleet", "wazuh"), "loco.proxmox": ("proxmox",),
           "loco.proxmox_system": ("proxmox",), "loco.network": ("network",), "loco.samba": ("samba",),
           "loco.sharefiles": ("samba",), "loco.reservations": ("fleet",), "loco.ipam": ("fleet",),
           "loco.tailscale": ("tailscale",)}
ENDPOINTS = {"linux_setup": ("apt",), "linux_proxmox": ("apt",), "linux_repository_source": ("apt",), "rpm_setup": ("rpm",),
             "flatpak_setup": ("flatpak",), "flatpak_repo_file": ("flatpak",), "windows_install_script": ("windows_apps",),
             "fleet_groups": ("fleet",), "fleet_group_editor": ("fleet",), "fleet_group_save": ("fleet",),
             "fleet_group_delete": ("fleet",), "fleet_group_membership": ("fleet",), "fleet_host_group_membership": ("fleet",),
             "fleet_remote_consent": ("fleet",), "fleet_group_remote_consent": ("fleet",),
             "update_blocks": ("fleet",), "update_block_add": ("fleet",), "update_block_remove": ("fleet",),
             "software_groups": ("windows_apps",), "software_group_editor": ("windows_apps",),
             "software_group_save": ("windows_apps",), "software_group_delete": ("windows_apps",),
             "software_group_attach": ("windows_apps",), "store_group_attach": ("windows_apps",),
             "deployment_compose_android": ("fleet", "android"), "deployment_preview_android": ("fleet", "android"),
             "backups_homeassistant_copy": ("homeassistant",), "backups_homeassistant_keep": ("homeassistant",)}
# Droits rattachés à une fonctionnalité : coupée, elle rend ces droits inopérants (navigation, boutons, pages).
PERMISSIONS = {"linux": ("apt",), "rpm": ("rpm",), "flatpak": ("flatpak",), "wu": ("wu",), "windows": ("windows_apps",),
               "store": ("windows_apps",), "fleet": ("fleet",), "deployments": ("fleet", "windows_apps"),
               "remote": ("fleet", "remote"), "scripts": ("fleet", "scripts"), "sso": ("directories",), "alerts": ("alerts",),
               "mcp": ("mcp",), "android": ("fleet", "android"), "homeassistant": ("homeassistant",),
               "wazuh": ("fleet", "wazuh"), "proxmox": ("proxmox",), "network": ("network",), "samba": ("samba",),
               "tailscale": ("tailscale",)}
# Échanges des agents : refusés avec 503 (l'agent réessaie plus tard sans rien perdre).
AGENT_ENDPOINTS = {"agent_enroll", "agent_checkin", "agent_result", "agent_linux_installer", "agent_windows_installer",
                   "agent_file", "agent_deb", "agent_rpm", "remote_agent", "agent_logs", "agent_ca", "agent_android_apk",
                   "agent_adb_pair", "agent_wazuh_package", "agent_android_qr"}


def _opted_in(conn=None, setting=EXPERIMENTAL_SETTING):
    """Fonctionnalités expérimentales (ou facultatives) explicitement activées par un administrateur."""
    row = (conn or db()).execute("SELECT value FROM settings WHERE key=?", (setting,)).fetchone()
    try:
        return {k for k in json.loads(row[0]) if k in OPT_IN[setting]} if row else set()
    except (TypeError, ValueError):
        return set()


def disabled(conn=None):
    """Fonctionnalités coupées : par un administrateur, ou dès l'installation (RPM, Flatpak)."""
    if conn is None and "features_off" in g:
        return g.features_off
    row = (conn or db()).execute("SELECT value FROM settings WHERE key=?", (SETTING,)).fetchone()
    try:
        off = {k for k in json.loads(row[0]) if k in FEATURES} if row else set()
    except (TypeError, ValueError):
        off = set()
    if not config.RPM_ENABLED:
        off.add("rpm")
    if not config.FLATPAK_ENABLED:
        off.add("flatpak")
    if not config.WU_PROXY:
        off.add("wu_proxy")              # Squid absent : ne jamais pousser un proxy inexistant aux postes
    if not samba_possible():
        off.add("samba")                 # image Docker, serveur Windows : pas d'agent root pour tenir Samba
    # Expérimental et facultatif : coupés tant qu'un administrateur ne les a pas explicitement activés.
    for setting, keys in OPT_IN.items():
        off |= keys - _opted_in(conn, setting)
    # Une fonctionnalité dont un prérequis est coupé l'est aussi.
    off |= {k for k, f in FEATURES.items() if set(f[2]) & off}
    if conn is None:
        g.features_off = off
    return off


def samba_possible():
    """Partages de fichiers possibles ici : serveur Linux avec l'agent root (ni image Docker, ni serveur Windows)."""
    return config.SERVER_UPDATES and not config.CONTAINER and not config.WINDOWS


def enabled(key):
    return key not in disabled()


def allows(permission):
    """Faux si la fonctionnalité dont relève ce droit est coupée."""
    needed = PERMISSIONS.get(permission.split(".", 1)[0], ())
    return not needed or not (set(needed) & disabled())


def required(endpoint):
    if endpoint in ENDPOINTS:
        return ENDPOINTS[endpoint]
    view = app.view_functions.get(endpoint)
    return MODULES.get(getattr(view, "__module__", ""), ())


def is_administrator(user=None):
    """Compte actif au profil Administrateur, quel que soit son nom ou son origine (local, annuaire, SSO) : il peut couper
    ou rétablir une fonctionnalité et ouvrir le shell du serveur. Ce n'est plus réservé au compte « admin » de l'installation."""
    user = user if user is not None else g.get("user")
    return bool(user and user["role"] == "admin" and not user["disabled"])


@app.before_request
def block_disabled_features():
    endpoint = request.endpoint
    if endpoint is None or endpoint == "static":
        return
    off = [key for key in required(endpoint) if key in disabled()]
    if not off:
        return
    label = FEATURES[off[0]][0]
    if endpoint in AGENT_ENDPOINTS:
        return ({"error": f"Fonctionnalité désactivée sur ce serveur : {label}."}, 503, {"Retry-After": "600"})
    if not session.get("uid") and endpoint not in ENDPOINTS:
        return              # visiteur non connecté : redirigé vers la connexion comme ailleurs, sans rien révéler
    abort(403, _("Fonctionnalité désactivée par l'administrateur : %(label)s.", label=label))


app.before_request_funcs[None].remove(block_disabled_features)
app.before_request_funcs[None].insert(0, block_disabled_features)
app.jinja_env.globals.update(feature=enabled, is_administrator=is_administrator)


@app.route("/administration/features")
@login_required
def features():
    if not is_administrator():
        abort(403, _("Réservé aux comptes au profil Administrateur."))
    off = disabled()
    manual = set()
    row = db().execute("SELECT value FROM settings WHERE key=?", (SETTING,)).fetchone()
    if row:
        try:
            manual = set(json.loads(row[0]))
        except (TypeError, ValueError):
            pass
    chosen = _opted_in(db(), EXPERIMENTAL_SETTING) | _opted_in(db(), OPTIONAL_SETTING)
    items, experimental, optional = [], [], []
    for key, (label, description, depends, switch) in FEATURES.items():
        install_off = (key == "rpm" and not config.RPM_ENABLED) or (key == "flatpak" and not config.FLATPAK_ENABLED)
        unavailable = key == "samba" and not samba_possible()
        opt_in = key in EXPERIMENTAL or key in OPTIONAL
        (experimental if key in EXPERIMENTAL else optional if key in OPTIONAL else items).append(
            {"key": key, "label": label, "description": description, "on": key not in off,
             "chosen": key in chosen if opt_in else key not in manual, "install_off": install_off, "unavailable": unavailable,
             "depends": [FEATURES[d][0] for d in depends], "depends_keys": list(depends),
             "blocked_by": [FEATURES[d][0] for d in depends if d in off],
             "service": bool(switch) and config.APPLIANCE})
    return render_template("features.html", items=items, experimental=experimental, optional=optional, appliance=config.APPLIANCE)


@app.route("/administration/features", methods=["POST"])
@login_required
def features_save():
    if not is_administrator():
        abort(403, _("Réservé aux comptes au profil Administrateur."))
    wanted_off = sorted(k for k in FEATURES if k not in EXPERIMENTAL and k not in OPTIONAL and request.form.get(k) != "1")
    conn = db()
    previous = disabled(conn)
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (SETTING, json.dumps(wanted_off)))
    for setting, keys in OPT_IN.items():
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (setting, json.dumps(sorted(k for k in keys if request.form.get(k) == "1"))))
    now = disabled(conn)
    changes = [f"{FEATURES[k][0]} {'désactivé' if k in now else 'activé'}" for k in FEATURES if (k in now) != (k in previous)]
    if changes:
        audit("systeme.fonctionnalites", ", ".join(changes), commit=False)
    conn.commit()
    g.pop("features_off", None)
    # Appliance : arrêter ou relancer aussi les services réseau correspondants (caches Windows Update, RPM, Flatpak).
    if config.APPLIANCE and changes:
        from . import appliance
        switches = {FEATURES[k][3]: "0" if k in now else "1" for k in FEATURES
                    if FEATURES[k][3] and (k in now) != (k in previous)}
        if switches:
            try:
                clean = appliance.locoadmin.validate(switches)
            except ValueError as e:
                clean = {}
                flash(_('Services réseau inchangés : %(e)s.', e=e), "error")
            if clean:
                appliance._submit("configure", clean)
    # Partages de fichiers : Samba arrêté quand la fonctionnalité est coupée (fichiers gardés), relancé quand elle revient.
    if ("samba" in now) != ("samba" in previous):
        from . import samba
        samba.switched("samba" not in now)
    flash((_('Fonctionnalités enregistrées.') if changes else _('Aucun changement.')), "ok")
    return back("features")
