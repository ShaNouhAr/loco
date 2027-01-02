"""Parc de postes : agent loco-client (Windows, Linux), état des mises à jour, actions à distance.

L'agent s'inscrit avec la clé d'inscription du serveur, puis s'authentifie avec un jeton qui lui est propre :
le poste est reconnu par son identifiant, jamais par son adresse IP (un changement d'adresse ne le déconnecte
pas). Il contacte le serveur toutes les CHECKIN secondes, envoie son inventaire et reçoit les actions en attente.
Les actions forment une liste fermée ; les sessions interactives des administrateurs sont gérées par remote.py.
Seule « uninstall » retire l'agent du poste.
"""

import base64
import datetime
import fnmatch
import functools
import hashlib
import hmac
import ipaddress
import io
import json
import os
import re
import secrets
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile

from flask import Response, abort, current_app, flash, g, redirect, render_template, request, url_for

from . import addresses, agentpkg, app, apksign, config, features, ipam, permissions, scope, wake
from .i18n import L_, _, n_
from .auth import audit, can, login_required, require
from .db import db, durable, relax
from .util import back, date_fr, safe_next, counted

CHECKIN = 120                   # secondes entre deux contacts de l'agent, au repos
ACTIVE_INTERVAL = 10            # fenêtre active : l'agent qui honore l'intervalle revient vite (action en attente, inventaire en cours)
ACTIVE_GRACE = 90               # reste vif ce délai après une commande terminée, pour enchaîner sans attendre
ONLINE_SECONDS = 3 * CHECKIN     # disponibilité : laisser passer trois cycles avant de déclarer le poste hors ligne
SCAN_HOURS = 6                  # inventaire complet des mises à jour (et après chaque action)
STALE_DAYS = 1                  # sans contact depuis : orange
SENT_TIMEOUT_HOURS = 6          # action transmise sans résultat : échec
MAX_ATTEMPTS = 3                # transmissions d'une action que le poste n'a jamais démarrée, avant de la dire en échec
RESUMABLE = ("update", "install-app", "scan", "software-repair")   # reprises sans risque après une coupure prévue
REBOOT_HOLD = 300               # redémarrage annoncé par l'agent : rien d'autre ne lui est transmis avant son retour, ou ce délai
AGENT_UPDATE_MINUTES = 15       # mise à jour de l'agent demandée : échec si, prévenu, il n'annonce pas la version du serveur dans ce délai
EVENTS_AGENT = (2, 217)         # agents Windows qui servent l'observateur d'événements (session « events »)
SERVICES_AGENT = (2, 236)       # agents Windows qui servent la gestion des services (session « services »)
AGENT_UPDATE_HOLD_MINUTES = 60  # actions de mise à jour et d'installation retenues au plus ce temps pendant que l'agent se met à jour
UPGRADE_TIMEOUT_HOURS = 24      # mise à niveau du système (version majeure) : longue, redémarrages compris ; échec au-delà
UPGRADE_AGENT = (2, 171)        # agents qui savent passer leur poste à la version majeure suivante
RELEASE_KINDS = ("debian", "ubuntu", "fedora", "windows")
MAX_BODY = 4 * 1024 * 1024
UID_RE = re.compile(r"^[0-9a-f]{32}$")
FAMILIES = {"windows": L_("Windows"), "debian": L_("Debian / Ubuntu"), "rhel": L_("Red Hat"), "android": L_("Android")}
# Type d'un appareil Android, annoncé par l'application d'après son écran et son système.
FORMS = {"phone": L_("Téléphone"), "tablet": L_("Tablette"), "tv": L_("Téléviseur")}
ACTIONS = {"scan": L_("Inventaire"), "update": L_("Mise à jour"), "install-app": L_("Installation"), "install-package": L_("Installation de paquet"),
           "remove-package": L_("Désinstallation"), "gpu-driver": L_("Mise à jour du pilote graphique"),
           "run-script": L_("Script"), "reboot": L_("Redémarrage"), "uninstall": L_("Retrait de l'agent"),
           "wake": L_("Réveil"), "wake-relay": L_("Envoi d'un réveil"), "install-apk": L_("Installation d'application"),
           "agent-update": L_("Mise à jour de l'agent"), "wazuh": L_("Agent Wazuh"), "os-upgrade": L_("Mise à jour vers une nouvelle version"),
           "software-repair": L_("Réparation d'un logiciel")}
AGENT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agents")


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ago(text):
    try:
        return datetime.datetime.now() - datetime.datetime.fromisoformat(text[:19])
    except (TypeError, ValueError):
        try:
            return datetime.datetime.now() - datetime.datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return None


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def device_form(data):
    """Type annoncé par l'application Android (2.153.0 et plus) : téléphone, tablette ou téléviseur ; None sinon."""
    value = data.get("form")
    return value if isinstance(value, str) and value in FORMS else None


def device_kind(dev):
    """Icône d'un poste dans les listes : « pc » pour un ordinateur ; pour un appareil Android, son type — un
    téléphone tant que l'application ne l'a pas annoncé. Accepte une ligne de la base comme un dictionnaire partiel."""
    def field(name):
        try:
            return dev[name] or ""
        except (KeyError, IndexError, TypeError):
            return ""
    if field("lxc_vmid"):
        return "container"                 # conteneur LXC d'un Proxmox relié
    if field("os_family") != "android":
        return "pc"
    form = field("form")
    return form if form in FORMS else "phone"


def device_kind_label(kind):
    if kind == "container":
        return _("Conteneur LXC")
    return str(FORMS[kind]) if kind in FORMS else _("Ordinateur")


app.jinja_env.globals.update(device_kind=device_kind, device_kind_label=device_kind_label)


# --------------------------------------------------------------------------- réglages

def setting(key, default=""):
    row = db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    db().execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))
    db().commit()


# Réseaux privés laissés en accès direct (jamais via le proxy) : le proxy ne sert qu'à atteindre Internet (Windows Update).
# Les deux sondes de connectivité IPv6 de Windows y sont ajoutées : elles n'existent qu'en IPv6, le proxy ne peut
# rien en faire et elles encombraient son journal.
_PROXY_BYPASS = ("<local>;10.*;192.168.*;169.254.*;"
                 + ";".join(f"172.{n}.*" for n in range(16, 32))
                 + ";ipv6.msftconnecttest.com;ipv6.msftncsi.com")


def apt_https_relay():
    """Relais des dépôts HTTPS pour les postes Debian/Ubuntu qui ne les joignent pas en direct : le proxy de loco
    (squid), seulement quand il relaie tout le trafic — en mode « Windows Update seulement », il les refuserait."""
    from . import wupdate
    if not config.WU_PROXY or "wu_proxy" in features.disabled(db()) or wupdate.proxy_mode() != "all":
        return None
    return {"host": config.HOST, "port": int(config.WU_PROXY_PORT)}


def wu_proxy_directive():
    """Réglage proxy WinHTTP à pousser aux postes Windows (cache WU sans DNS), ou False pour le retirer.
    Actif par défaut ; coupé par la fonctionnalité « Proxy Windows Update » (ou le cache WU / le parc), ou par
    le réglage « Proxy des postes » de la page Windows Update (mode « off »)."""
    from . import wupdate
    mode = wupdate.proxy_mode()
    if "wu_proxy" in features.disabled(db()) or mode == "off":
        return False
    # « mode » : ce que le proxy relaie (« all » ou « wu »). L'agent en tire ses messages : un téléchargement qui
    # échoue n'est la faute du proxy que s'il ne relaie que Windows Update.
    directive = {"host": config.HOST, "port": int(config.WU_PROXY_PORT), "bypass": config.HOST + ";" + _PROXY_BYPASS,
                 "mode": mode}
    # « pac » : configuration automatique du proxy, servie en HTTP (WinHTTP ne télécharge un PAC en HTTPS que si le
    # certificat est reconnu). Windows 11 (moteur de Windows Update 1511) cherche ses services (SLS) par le proxy
    # automatique et ignore le proxy WinHTTP : sans ce PAC, il sort en direct (voir agent_wu_pac).
    if config.HTTP_URL:
        directive["pac"] = config.HTTP_URL + "/agent/wu.pac"
    return directive


def red_threshold():
    """Seuil du voyant rouge. Lu une fois par requête : la liste du parc le demande pour chaque poste."""
    try:
        if "red_threshold" in g:
            return g.red_threshold
    except RuntimeError:                                         # hors requête (tâche de fond)
        return _red_threshold()
    g.red_threshold = _red_threshold()
    return g.red_threshold


def _red_threshold():
    try:
        value = int(setting("fleet_red_threshold", "10"))
        return value if 2 <= value <= 10000 else 10
    except (TypeError, ValueError):
        return 10


STATUS_SCOPES = ("all", "system")


def status_scope():
    """Ce que compte la pastille d'un poste : « all » (système et logiciels, par défaut) ou « system » (le système seul,
    les logiciels en retard restant signalés à part) — un serveur à jour de Windows Update dont un logiciel ne se met pas
    à jour ne paraît plus en retard. Lu une fois par requête, comme le seuil rouge."""
    try:
        if "status_scope" in g:
            return g.status_scope
    except RuntimeError:                                         # hors requête (tâche de fond)
        return _status_scope()
    g.status_scope = _status_scope()
    return g.status_scope


def _status_scope():
    value = setting("fleet_status_scope", "all")
    return value if value in STATUS_SCOPES else "all"


def device_scope(dev):
    """Ce que compte la pastille de CE poste : son propre réglage, sinon celui de ses groupes (s'ils se contredisent,
    système et logiciels : rien n'est caché), sinon celui du parc. Réglage par poste ou par groupe : un groupe de
    serveurs suivi « système seulement » à côté de postes de travail suivis en entier."""
    own = dev["status_scope"] if "status_scope" in dev.keys() else ""
    if own in STATUS_SCOPES:
        return own
    found = _group_scopes().get(dev["id"])
    if found:
        return "all" if len(found) > 1 else next(iter(found))
    return status_scope()


def _group_scopes():
    """{poste: {réglages de ses groupes}}, une requête par requête HTTP (vide si aucun groupe n'a de réglage)."""
    try:
        if "group_scopes" in g:
            return g.group_scopes
    except RuntimeError:
        return _read_group_scopes()
    g.group_scopes = _read_group_scopes()
    return g.group_scopes


def _read_group_scopes():
    found = {}
    for device_id, value in db().execute("SELECT m.device_id, g.status_scope FROM device_group_members m JOIN device_groups g "
                                         "ON g.id=m.group_id WHERE g.status_scope IN ('all', 'system')"):
        found.setdefault(device_id, set()).add(value)
    return found


def enroll_key():
    key = setting("enroll_key")
    if not key:
        key = secrets.token_urlsafe(18)
        set_setting("enroll_key", key)
    return key


GROUP_KEY_RE = re.compile(r"g([1-9][0-9]{0,8})-([A-Za-z0-9_-]{16,64})")


def group_key(group_id):
    """Clé d'inscription d'un groupe de machines, « g<id>-<secret> » : un poste inscrit avec elle rejoint le groupe.
    Acceptée partout où la clé du serveur l'est (MSI, paquets .deb/.rpm, scripts) ; aucun agent à mettre à jour."""
    conn = db()
    if conn.execute("SELECT 1 FROM device_groups WHERE id=? AND enroll_key=''", (group_id,)).fetchone():
        conn.execute("UPDATE device_groups SET enroll_key=? WHERE id=? AND enroll_key=''", (secrets.token_urlsafe(18), group_id))
        conn.commit()
    row = conn.execute("SELECT enroll_key FROM device_groups WHERE id=?", (group_id,)).fetchone()
    if row is None:
        abort(404)
    return f"g{group_id}-{row['enroll_key']}"


# Clé d'inscription choisie par l'administrateur (plus facile à saisir sur un téléphone) : mêmes caractères que les clés
# tirées au sort, pour passer telle quelle dans les commandes, les adresses et le MSI. Les clés refusées sont comptées par
# adresse : au-delà de KEY_FAILURES en LOGIN_WINDOW, l'adresse attend (429) — une clé courte ne se devine pas à la chaîne.
CUSTOM_KEY_RE = re.compile(r"[A-Za-z0-9_-]{12,64}")
KEY_FAILURES = 20
KEY_FAILURE_TAG = "#inscription"


def _key_blocked(ip):
    since = time.time() - config.LOGIN_WINDOW
    return db().execute("SELECT COUNT(*) FROM login_failures WHERE ip=? AND username=? AND at>=?",
                        (ip, KEY_FAILURE_TAG, since)).fetchone()[0] >= KEY_FAILURES


def key_group(key):
    """Groupe désigné par une clé d'inscription : None pour la clé du serveur, l'identifiant du groupe pour la clé
    d'un groupe ; 403 pour toute autre clé (groupe supprimé ou clé renouvelée), 429 après trop de clés refusées."""
    key = str(key or "")
    ip = _client_ip()
    if _key_blocked(ip):
        abort(Response("Trop de clés d'inscription refusées depuis cette adresse : réessayez dans quelques minutes.\n",
                       status=429, mimetype="text/plain", headers={"Retry-After": "300"}))
    if hmac.compare_digest(key.encode(), enroll_key().encode()):
        return None
    m = GROUP_KEY_RE.fullmatch(key)
    row = db().execute("SELECT id, enroll_key FROM device_groups WHERE id=?", (int(m.group(1)),)).fetchone() if m else None
    if row is None or not row["enroll_key"] or not hmac.compare_digest(row["enroll_key"].encode(), m.group(2).encode()):
        conn = db()
        conn.execute("DELETE FROM login_failures WHERE at < ?", (time.time() - config.LOGIN_WINDOW,))
        conn.execute("INSERT INTO login_failures (at, ip, username) VALUES (?,?,?)", (time.time(), ip, KEY_FAILURE_TAG))
        conn.commit()
        abort(403)
    return row["id"]


# --------------------------------------------------------------------------- versions et logiciels

def version_key(v):
    """Version comparable : « 24.09 » < « 24.10 », « 1.2 » == « 1.2.0 »."""
    parts = [int(x) for x in re.findall(r"\d+", v or "")]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def matches(pattern, display_name):
    """Nom affiché dans Windows (Programmes et fonctionnalités) : motif avec *, nom exact, ou nom suivi d'une
    version ou d'une précision entre parenthèses (« 7-Zip 26.04 (x64) », « Notepad++ (64-bit x64) ») ;
    « Git » ne correspond donc pas à « Git Extensions »."""
    pattern, name = (pattern or "").strip().lower(), (display_name or "").strip().lower()
    if not pattern or not name:
        return False
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatchcase(name, pattern)
    if name == pattern:
        return True
    return name.startswith(pattern) and bool(re.match(r"^\s*(\(|-\s|v?\d|x64\b|x86\b|64-bit|32-bit)", name[len(pattern):]))


def catalog():
    return db().execute("SELECT * FROM win_apps WHERE status='ready' ORDER BY name COLLATE NOCASE").fetchall()


_SUFFIX_RE = re.compile(r"\s*(\(|-\s|v?\d|x64\b|x86\b|64-bit|32-bit)")


@functools.lru_cache(maxsize=1024)
def _matcher(pattern):
    """Test « ce nom déjà mis en minuscules correspond-il au motif ? », préparé une fois par motif : mêmes règles que
    matches(), sans refaire la mise en forme du motif pour chacun des centaines de logiciels installés d'un poste."""
    pattern = (pattern or "").strip().lower()
    if not pattern:
        return lambda name: False
    if any(c in pattern for c in "*?["):
        glob = re.compile(fnmatch.translate(pattern))
        return lambda name: glob.match(name) is not None
    size = len(pattern)
    return lambda name: name == pattern or (name.startswith(pattern) and _SUFFIX_RE.match(name, size) is not None)


def catalog_state(inventory, apps=None):
    """Logiciels du catalogue sur un poste Windows : [(fiche, version installée, à mettre à jour)]."""
    # Programmes installés pour un seul compte (agents 2.229 et plus) : le catalogue pose des installeurs pour toute la
    # machine, il ne les prend pas pour les siens.
    installed = [((s.get("name") or "").strip().lower(), s.get("version", ""))
                 for s in inventory.get("apps") or [] if isinstance(s, dict) and not s.get("user")]
    installed = [(name, version) for name, version in installed if name]
    out = []
    for a in apps if apps is not None else catalog():
        match = _matcher(a["detect"] or a["name"])
        versions = [version for name, version in installed if match(name)]
        if not versions:
            out.append((a, "", False))
            continue
        current = max(versions, key=version_key)
        outdated = bool(a["version"]) and version_key(current) < version_key(a["version"])
        out.append((a, current or "?", outdated))
    return out


def fleet_usage(apps):
    """Par logiciel du catalogue : {slug: (postes où il est installé, postes à mettre à jour)}."""
    usage = {a["slug"]: [0, 0] for a in apps}
    for dev in db().execute("SELECT inventory FROM devices WHERE state='active' AND os_family='windows'" + scope.sql()):
        try:
            inv = json.loads(dev["inventory"] or "{}")
        except ValueError:
            continue
        for a, installed, outdated in catalog_state(inv, apps):
            if installed:
                usage[a["slug"]][0] += 1
            if outdated:
                usage[a["slug"]][1] += 1
    return usage


def app_payload(a):
    return {"slug": a["slug"], "name": a["name"], "version": a["version"], "kind": a["kind"], "args": a["args"],
            "file": a["filename"], "sha256": a["sha256"],
            "url": f"/win/files/{a['slug']}/{urllib.parse.quote(a['filename'])}"}


# --------------------------------------------------------------------------- état des postes

def inventory(dev):
    """Inventaire d'un poste. Une ligne lue sans sa colonne « inventory » (la liste du parc) le relit à la demande."""
    try:
        if "inventory" in dev.keys():
            raw = dev["inventory"]
        else:
            row = db().execute("SELECT inventory FROM devices WHERE id=?", (dev["id"],)).fetchone()
            raw = row[0] if row else ""
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


# Ce que les listes tirent de l'inventaire d'un poste, gardé en mémoire tant que cet inventaire n'a pas changé :
# identifiant du poste -> (révision, {erreur, avertissement}, {catalogue: logiciels à mettre à jour}). La révision
# (devices.inv_rev) est une valeur neuve à chaque inventaire enregistré, jamais réutilisée — un poste supprimé puis
# réinscrit sous le même identifiant ne retrouve donc pas l'ancien condensé ; 0 (aucun inventaire enregistré) n'est
# jamais gardé.
_DIGESTS = {}
_LIST_COLUMNS = []


def list_columns():
    """Colonnes d'un poste sans son inventaire, pour les listes : « d.* » moins le bloc JSON."""
    if not _LIST_COLUMNS:
        _LIST_COLUMNS.extend(r[1] for r in db().execute("PRAGMA table_info(devices)") if r[1] != "inventory")
    return ", ".join(_LIST_COLUMNS)


def _digest(dev):
    keys = dev.keys()
    known = "uid" in keys and "inv_rev" in keys and bool(dev["inv_rev"])
    entry = _DIGESTS.get(dev["uid"]) if known else None
    if entry is None or entry[0] != dev["inv_rev"]:
        inv = inventory(dev)
        entry = (dev["inv_rev"] if known else None, {"error": inv.get("error") or "", "warning": inv.get("warning") or "",
                                                     "release": inv.get("release") if isinstance(inv.get("release"), dict) else None}, {})
        if known:
            _DIGESTS[dev["uid"]] = entry
    return entry


def inventory_error(dev):
    return _digest(dev)[1]["error"]


def inventory_warning(dev):
    return _digest(dev)[1]["warning"]


def release_offer(dev):
    """Nouvelle version majeure du système annoncée par le dernier inventaire du poste ({kind, version, name…}), ou None."""
    return _digest(dev)[1]["release"] if dev["os_family"] != "android" else None


def upgrade_ready(dev):
    """L'agent du poste sait-il le passer à la version majeure suivante ?"""
    return version_key(dev["agent_version"]) >= UPGRADE_AGENT


def _clean_release(value):
    """Nouvelle version annoncée par l'agent, bornée : Debian, Ubuntu et Fedora donnent un numéro (et Debian son nom de
    code), Windows l'identifiant Windows Update de la mise à niveau."""
    if not isinstance(value, dict) or value.get("kind") not in RELEASE_KINDS:
        return None
    out = {"kind": value["kind"], "name": _text(value.get("name"), 120), "version": _text(value.get("version"), 20)}
    if value["kind"] == "windows":
        if not UPDATE_ID_RE.fullmatch(str(value.get("id") or "")):
            return None
        out["id"] = str(value["id"])
    elif not re.fullmatch(r"\d{1,4}(\.\d{1,2})?", out["version"]):
        return None
    if value["kind"] == "debian":
        if not re.fullmatch(r"[a-z][a-z0-9]{1,30}", str(value.get("codename") or "")):
            return None
        out["codename"] = value["codename"]
    if not out["name"]:
        out["name"] = {"debian": "Debian", "ubuntu": "Ubuntu", "fedora": "Fedora Linux", "windows": "Windows"}[value["kind"]] + " " + out["version"]
    return out


def _catalog_signature(apps):
    """Empreinte du catalogue tel qu'il sert à la comparaison ; calculée une fois par requête pour une même liste."""
    try:
        memo = g.get("catalog_signature")
        if memo is not None and memo[0] is apps:
            return memo[1]
    except RuntimeError:                                         # hors requête (tâche de fond)
        memo = False
    signature = hash(tuple((a["slug"], a["name"], a["detect"], a["version"]) for a in apps))
    if memo is not False:
        g.catalog_signature = (apps, signature)
    return signature


def app_updates(dev, apps=None):
    """Logiciels du catalogue à mettre à jour sur un poste Windows. Comparer les centaines de logiciels installés aux
    motifs du catalogue est le calcul le plus lourd de la liste du parc : il n'est refait que si l'inventaire du
    poste ou le catalogue a changé."""
    if dev["os_family"] != "windows":
        return []
    apps = catalog() if apps is None else apps
    signature, found = _catalog_signature(apps), _digest(dev)[2]
    slugs = found.get(signature)
    if slugs is None:
        slugs = frozenset(a["slug"] for a, _, outdated in catalog_state(inventory(dev), apps) if outdated)
        found.clear()                                            # un seul catalogue courant par poste
        found[signature] = slugs
    return [a for a in apps if a["slug"] in slugs] if slugs else []


LAST_RESULT = ("SELECT id FROM device_commands INDEXED BY device_commands_recent WHERE device_id={} "
               "AND state IN ('success', 'failed') AND action != 'scan' ORDER BY id DESC LIMIT 1")


def last_result(dev_id):
    # Index par poste imposé : SQLite remonte les actions du poste depuis la plus récente et s'arrête à la première
    # qui convient, au lieu de trier tout son historique. Liste du parc : réponses lues d'avance (last_results).
    try:
        known = g.get("last_results")
    except RuntimeError:                                         # hors requête (tâche de fond)
        known = None
    if known is not None:
        return known.get(dev_id)
    return db().execute(f"SELECT * FROM device_commands WHERE id=({LAST_RESULT.format('?')})", (dev_id,)).fetchone()


def last_results():
    """Dernière action terminée (hors relevés) de chaque poste, en une seule requête : la liste du parc la demande
    pour chaque poste. Gardée le temps de la requête ; last_result() la consulte ensuite."""
    rows = db().execute(f"SELECT c.* FROM devices d JOIN device_commands c ON c.id=({LAST_RESULT.format('d.id')}) "
                        "WHERE d.state != 'removed'").fetchall()
    g.last_results = {r["device_id"]: r for r in rows}
    return g.last_results


def is_online(dev, seen=False):
    """L'agent a donné signe de vie récemment. La liste du parc ne veut que ce booléen, pas les libellés de presence()."""
    seen = _ago(dev["last_seen"]) if seen is False else seen
    return (dev["state"] != "removed" and seen is not None
            and datetime.timedelta(0) <= seen <= datetime.timedelta(seconds=ONLINE_SECONDS))


@app.template_global()
def reboot_needed(dev, seen=False):
    """Redémarrage à demander : annoncé par l'agent, sur un poste en ligne. Hors ligne (éteint, le plus souvent), le poste
    redémarre en se rallumant : rien à faire, rien à compter, et pas de redémarrage à demander qui doublerait le sien.
    S'il était seulement injoignable, son agent le redit à son retour."""
    return bool(dev["reboot_required"]) and is_online(dev, seen)


def presence(dev):
    """Disponibilité d'après les contacts de l'agent, indépendante de son inventaire et des mises à jour."""
    seen = _ago(dev["last_seen"])
    online = is_online(dev, seen)
    label = _("En ligne") if online else _("Hors ligne")
    detail = (_("Contact de l'agent dans les %(n)s dernières minutes", n=ONLINE_SECONDS // 60) if online
              else _("Aucun contact de l'agent depuis %(n)s minutes", n=ONLINE_SECONDS // 60)
              if seen is not None else _("Aucun contact de l'agent enregistré"))
    return {"online": online, "label": label, "detail": detail}


def record_contact(dev, conn):
    """Un échange valide prouve la présence même pendant une longue installation.
    Borner l'écriture au rythme habituel : le relais noVNC peut appeler cette fonction plusieurs fois par seconde.
    La transaction du point d'entrée reste responsable du commit."""
    age = _ago(dev["last_seen"])
    if age is None or age < datetime.timedelta(0) or age >= datetime.timedelta(seconds=CHECKIN):
        conn.execute("UPDATE devices SET last_seen=? WHERE id=? AND last_seen=?",
                     (_now(), dev["id"], dev["last_seen"]))


def status(dev, apps=None):
    """Voyant du volume de mises à jour : aucune / quelques-unes / au moins le seuil rouge.
    Une information de santé (sécurité, échec, redémarrage) ne change pas ce comptage."""
    if dev["state"] == "removing":
        return "grey", _("retrait de l'agent demandé")
    seen = _ago(dev["last_seen"])
    held = software_held(dev)
    pending_apps = len(app_updates(dev, apps)) + software_count(dev) - len(held)
    reasons = []
    if dev["security_updates"]:
        reasons.append(n_("%(num)s mise à jour de sécurité en attente", "%(num)s mises à jour de sécurité en attente", dev["security_updates"]))
    other = dev["updates"] - dev["security_updates"]
    if other > 0:
        reasons.append(n_("%(num)s autre mise à jour du système", "%(num)s autres mises à jour du système", other) if dev["security_updates"]
                       else n_("%(num)s mise à jour du système", "%(num)s mises à jour du système", other))
    if pending_apps:
        reasons.append(n_("%(num)s logiciel à mettre à jour", "%(num)s logiciels à mettre à jour", pending_apps))
    if held:
        reasons.append(n_("%(num)s logiciel en attente du réseau (téléchargement impossible depuis le poste)",
                          "%(num)s logiciels en attente du réseau (téléchargement impossible depuis le poste)", len(held)))
    if reboot_needed(dev, seen):
        reasons.append(_("redémarrage nécessaire"))
    if dev["blocked_updates"]:
        reasons.append(n_("%(num)s mise à jour bloquée", "%(num)s mises à jour bloquées", dev["blocked_updates"]))
    offer = release_offer(dev)
    if offer:
        reasons.append(_("mise à jour vers %(name)s possible", name=offer["name"]))     # information : le voyant ne change pas
    last = last_result(dev["id"])
    if last and last["state"] == "failed":
        from . import removal               # désinstallation arrêtée avant de rien retirer : pas un échec, une question
        reasons.append(_("désinstallation à confirmer") if removal.needs_confirmation(last)
                       else _("échec : %(action)s", action=ACTIONS.get(last["action"], last["action"]).lower()))
    error = inventory_error(dev)
    if error:
        reasons.append(_("inventaire incomplet : %(error)s", error=error))
    warning = inventory_warning(dev)
    if warning:
        reasons.append(warning.rstrip(". "))   # un dépôt en panne parmi d'autres : le voyant reste celui du reste des mises à jour
    if seen is None or seen > datetime.timedelta(days=STALE_DAYS):
        reasons.append(_("poste sans contact récent"))
    color = _colour(dev, seen, error, pending_apps)
    return color, ", ".join(reasons) or (_("inventaire en cours") if color == "grey" else _("à jour"))


def _colour(dev, seen, error, pending_apps):
    """Couleur du voyant : gris sans inventaire exploitable, sinon d'après le nombre de mises à jour en attente."""
    if error or not dev["last_scan"] or seen is None or seen > datetime.timedelta(days=STALE_DAYS):
        return "grey"
    total = dev["updates"] + (0 if device_scope(dev) == "system" else pending_apps)
    return "green" if total == 0 else "red" if total >= red_threshold() else "orange"


def status_color(dev, apps=None):
    """Couleur du voyant seule (anneau de la vue d'ensemble, métriques) : la même que status(), sans en construire
    l'explication ni relire la dernière action du poste — une requête de moins par poste."""
    if dev["state"] == "removing":
        return "grey"
    return _colour(dev, _ago(dev["last_seen"]), inventory_error(dev), len(app_updates(dev, apps)) + software_open(dev))


def status_label(dev, color):
    """Libellé court du voyant (pastille de la fiche) ; le détail reste dans l'explication complète."""
    if color != "grey":
        return {"green": _("à jour"), "orange": _("mises à jour en attente"), "red": _("à traiter")}[color]
    seen = _ago(dev["last_seen"])
    if dev["state"] == "removing":
        return _("retrait demandé")
    if seen is None or seen > datetime.timedelta(days=STALE_DAYS):
        return _("sans contact récent")
    if inventory_error(dev):
        return _("inventaire incomplet")
    return _("inventaire en cours")


def action_label(cmd):
    """« Installation : 7-Zip » plutôt que « Installation »."""
    label = ACTIONS.get(cmd["action"], cmd["action"])
    try:
        params = json.loads(cmd["params"] or "{}")
    except ValueError:
        params = {}
    if params.get("slug"):
        row = db().execute("SELECT name FROM win_apps WHERE slug=?", (params["slug"],)).fetchone()
        label = _("%(action)s : %(name)s", action=label, name=row["name"] if row else params["slug"])
    if params.get("app_snapshots") or cmd["action"] == "install-apk" and params.get("apps"):
        names = [a.get("name", a.get("slug", "")) for a in params.get("app_snapshots") or params["apps"]]
        label = _("%(action)s : %(name)s", action=label, name=", ".join(names[:3]) + ("…" if len(names) > 3 else ""))
    only = params.get("only") if isinstance(params.get("only"), dict) else None
    if only:
        count = (len(only.get("packages") or only.get("updates") or []) + len(only.get("software") or [])
                 + (1 if only.get("flatpak") else 0))
        label = n_("%(action)s : %(num)s sélectionnée", "%(action)s : %(num)s sélectionnées", count, action=label)
    if cmd["action"] == "os-upgrade":
        return _("Mise à jour vers %(name)s", name=params.get("name") or params.get("version") or "?")
    if params.get("system_only"):
        label = _("%(action)s : système", action=label)
    if params.get("software_only"):
        label = _("%(action)s : logiciels du catalogue", action=label) if params["software_only"] == "catalog" else _("%(action)s : logiciels", action=label)
    if params.get("reboot"):
        label = _("%(action)s (avec redémarrage)", action=label)
    if cmd["action"] == "wazuh":
        label = _("Retrait de l'agent Wazuh") if params.get("op") == "remove" else _("Installation de l'agent Wazuh")
    if cmd["action"] == "gpu-driver" and params.get("label"):
        label = _("%(action)s : %(name)s", action=label, name=params["label"])
    return label


UPDATE_ID_RE = re.compile(r"[0-9A-Za-z-]{8,64}")       # identifiant Windows Update (GUID)
SELECT_UPDATES = (2, 120)                                # agents qui appliquent une sélection (les autres feraient tout)
CONSENT_VERSION = (2, 137)                               # agents qui savent demander l'accord avant le bureau distant


def selectable(dev):
    """Mises à jour du système choisissables une par une sur ce poste : agent assez récent et, sous Windows,
    inventaire avec les identifiants Windows Update."""
    if version_key(dev["agent_version"]) < SELECT_UPDATES:
        return False
    updates = inventory(dev).get("updates") or []
    return dev["os_family"] != "windows" or all(u.get("id") for u in updates)


def select_updates(dev, wanted, flatpak=False, software=()):
    """Mises à jour choisies une par une, limitées à celles que l'inventaire du poste annonce : paquets (Linux) ou
    identifiants Windows Update, désignés par identifiant, nom, ou numéro KB, et logiciels hors catalogue (Windows,
    identifiants winget). ValueError si rien ne correspond."""
    if not selectable(dev):
        raise ValueError(_("Choisir les mises à jour une par une demande l'agent %(v)s.0 ou plus récent sur ce poste.",
                           v=".".join(map(str, SELECT_UPDATES))))
    from . import update_blocks
    updates = [u for u in update_blocks.annotate(db(), dev, inventory(dev).get("updates") or [])
               if not u.get("blocked") and not u.get("pending_reboot")]
    wanted = [str(w).strip() for w in wanted if str(w).strip()]
    if dev["os_family"] == "windows":
        def matches(u, w):
            return w.lower() in (u.get("id", "").lower(), u.get("name", "").lower()) or w.upper() in u.get("version", "").split()
        chosen = [u["id"] for u in updates if u.get("id") and any(matches(u, w) for w in wanted)]
        asked = {str(w).strip().lower() for w in software if str(w).strip()}
        picked = [item["id"] for item in update_blocks.annotate_software(db(), dev, inventory(dev).get("software") or [])
                  if not item.get("blocked") and item.get("id", "").lower() in asked]
        only = dict({"updates": chosen}, **({"software": picked} if picked else {}))
    else:
        names = set(wanted)
        chosen = [u["name"] for u in updates if u.get("name") in names]
        only = {"packages": chosen, "flatpak": bool(flatpak) and bool(inventory(dev).get("flatpak"))}
    if not chosen and not only.get("flatpak") and not only.get("software"):
        raise ValueError(_("Aucune mise à jour en attente ne correspond à la sélection."))
    return only


def update_selection(dev, form):
    """Mises à jour cochées sur la fiche du poste (400 si aucune ne correspond à l'inventaire)."""
    try:
        return select_updates(dev, form.getlist("only"), form.get("only_flatpak") == "1", form.getlist("only_software"))
    except ValueError as e:
        abort(400, str(e))


def software_count(dev):
    """Logiciels hors catalogue à mettre à jour (Windows, winget), comptés à l'enregistrement de l'inventaire."""
    return dev["software_updates"] if "software_updates" in dev.keys() else 0


def software_held(dev):
    """Logiciels de ce poste retenus par un téléchargement impossible (voir software_failures.held) : montrés, mais ni
    comptés dans sa pastille ni redemandés avant leur nouvel essai. Lus une fois par requête pour toute la liste."""
    if dev["os_family"] != "windows" or not software_count(dev):
        return set()
    from . import software_failures
    try:
        if "software_held" not in g:
            g.software_held = software_failures.held(db())
        found = g.software_held
    except RuntimeError:                                         # hors requête
        found = software_failures.held(db(), dev["id"])
    return found.get(dev["id"], set())


def software_open(dev):
    """Logiciels hors catalogue à mettre à jour, sans ceux que le réseau retient."""
    return max(0, software_count(dev) - len(software_held(dev)))


def needs_update(dev, apps=None):
    return dev["state"] == "active" and bool(dev["updates"] or dev["security_updates"] or software_open(dev)
                                             or app_updates(dev, apps))


def pending(dev_id):
    return db().execute("SELECT * FROM device_commands WHERE device_id=? AND state IN ('queued', 'sent', 'running') "
                        "ORDER BY id", (dev_id,)).fetchall()


def in_progress(dev, commands):
    """Ce qui est déjà lancé sur un poste, pour ne pas le proposer une seconde fois. Mise à jour : demandée et pas
    terminée (« queued » tant que le poste ne l'a pas prise, « running » ensuite). Redémarrage : demandé, ou annoncé
    par l'agent et pas encore constaté — l'action est alors terminée, mais le poste n'a pas encore redémarré."""
    update = next((c for c in commands if c["action"] in ("update", "os-upgrade")), None)
    restart = any(c["action"] == "reboot" or (c["action"] == "update" and '"reboot": true' in (c["params"] or ""))
                  for c in commands) or reboot_held(dev)
    upgrade = next((c for c in commands if c["action"] == "os-upgrade"), None)
    scan = next((c for c in commands if c["action"] == "scan"), None)
    # Mise à niveau du système : elle compte comme une mise à jour en cours (rien d'autre n'est lancé par-dessus).
    return {"updating": "" if update is None else "queued" if update["state"] == "queued" else "running", "rebooting": restart,
            "upgrading": "" if upgrade is None else "queued" if upgrade["state"] == "queued" else "running",
            "scanning": scan is not None}


def _active_window(conn, dev, commands):
    """Fenêtre « active » : l'agent qui honore l'intervalle revient vite (ACTIVE_INTERVAL) au lieu d'attendre CHECKIN.
    Vrai si on vient de lui transmettre des commandes, s'il en reste à exécuter, ou si une commande s'est terminée
    tout récemment (pour enchaîner les suivantes). Sinon : repos (CHECKIN). L'inventaire d'un poste qui arrive, lui,
    est rendu instantané par le double contact (partiel puis complet), pas par cet intervalle."""
    if commands:
        return True
    if conn.execute("SELECT 1 FROM device_commands WHERE device_id=? AND state IN ('queued', 'sent', 'running') "
                    "LIMIT 1", (dev["id"],)).fetchone():
        return True
    recent = conn.execute("SELECT MAX(finished_at) FROM device_commands WHERE device_id=? AND finished_at <> ''",
                          (dev["id"],)).fetchone()[0]
    ago = _ago(recent) if recent else None
    return ago is not None and datetime.timedelta(0) <= ago < datetime.timedelta(seconds=ACTIVE_GRACE)


def queue(dev, action, params=None, user=None, run_after=""):
    """Ajoute une action (sans doublon d'une action identique déjà en attente) ; renvoie True si ajoutée.
    run_after non vide = commande transmise seulement à partir de cet instant (planification ponctuelle)."""
    from . import reservations
    if reservations.reboots(action, params) and not reservations.may_reboot(dev, user):
        # Poste réservé par un autre compte : jamais redémarré sans le mot de passe ; une mise à jour se fait sans.
        if action != "update":
            return False
        params = dict(params, reboot=False)
    params = json.dumps(params or {}, sort_keys=True)
    for c in pending(dev["id"]):
        if c["action"] == action and c["params"] == params and c["run_after"] == run_after:
            return False
    db().execute("INSERT INTO device_commands (device_id, action, params, created_at, created_by, run_after) "
                 "VALUES (?,?,?,?,?,?)",
                 (dev["id"], action, params, _now(), user if user is not None else g.user["username"], run_after))
    if action == "uninstall":
        db().execute("UPDATE devices SET state='removing' WHERE id=?", (dev["id"],))
    return True


# --------------------------------------------------------------------------- API de l'agent (postes)

def _json():
    if (request.content_length or 0) > MAX_BODY:
        abort(413)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    return data


def _text(value, limit=200):
    return str(value or "").replace("\x00", "")[:limit]


def _int(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _device():
    """Poste authentifié par « Authorization: Bearer UID.JETON » (jamais par son adresse)."""
    auth = request.headers.get("Authorization", "")
    uid, _, token = auth.removeprefix("Bearer ").partition(".")
    if not UID_RE.match(uid) or not token:
        abort(401)
    dev = db().execute("SELECT * FROM devices WHERE uid=?", (uid,)).fetchone()
    if dev is None or dev["state"] == "removed" or not hmac.compare_digest(dev["token_hash"], _hash(token)):
        abort(401)
    return dev


def enroll_proof(token_hash, uid, key):
    """Preuve qu'un agent qui se réinscrit détient le jeton actuel du poste, sans le présenter : HMAC de l'empreinte du
    jeton (ce que le serveur garde) sur l'identifiant et la clé d'inscription. Elle ne vaut donc que pour ce serveur, et
    jusqu'à la réinscription suivante, qui change le jeton."""
    return hmac.new(token_hash.encode(), f"loco-enroll-v1\n{uid}\n{key}".encode(), hashlib.sha256).hexdigest()


def _holds(row, uid, data):
    """Vrai si c'est bien l'agent de ce poste qui se réinscrit (agents 2.144.0 et plus). Un poste retiré n'a plus de
    jeton : personne ne reprend sa fiche."""
    proof = data.get("proof")
    return (bool(row["token_hash"]) and isinstance(proof, str)
            and hmac.compare_digest(enroll_proof(row["token_hash"], uid, str(data.get("key", ""))).encode(), proof.encode()))


def _client_ip():
    ip = request.remote_addr or ""
    try:
        addr = ipaddress.ip_address(ip)
        return str(getattr(addr, "ipv4_mapped", None) or addr)
    except ValueError:
        return ""


def _identity(data):
    os_info = data.get("os") if isinstance(data.get("os"), dict) else {}
    family = os_info.get("family") if os_info.get("family") in FAMILIES else ""
    addresses = [a for a in (data.get("addresses") or []) if isinstance(a, str)][:16]
    return {"hostname": _text(data.get("hostname"), 100), "os_family": family,
            "os_name": _text(os_info.get("name"), 120), "agent_version": _text(data.get("agent_version"), 20),
            "addresses": " ".join(_text(a, 45) for a in addresses), "net_info": wake.clean_info(data),
            "ifaces": ipam.clean(data)}


@app.route("/agent/api/enroll", methods=["POST"])
def agent_enroll():
    data = _json()
    group = key_group(data.get("key", ""))
    uid = str(data.get("uid", ""))
    if not UID_RE.match(uid):
        abort(400)
    ident = _identity(data)
    if not ident["os_family"]:
        abort(400)
    token = secrets.token_urlsafe(32)
    conn = db()
    row = conn.execute("SELECT id, hostname, token_hash FROM devices WHERE uid=?", (uid,)).fetchone()
    taken = ""
    if row and not _holds(row, uid, data):
        # Identifiant d'un poste déjà inscrit, présenté sans la preuve que l'agent détient son jeton (disque restauré,
        # clone, poste retiré… ou tentative d'en prendre la place) : la fiche et le jeton du poste restent intacts ;
        # celui qui s'inscrit reçoit une identité neuve, comme un nouveau poste. La clé d'inscription seule ne permet
        # donc jamais de reprendre un poste.
        taken, row, uid = row["hostname"] or uid[:8], None, secrets.token_hex(16)
    if row:
        # Réinscription (agent réinstallé, qui prouve qu'il détient le jeton du poste) : nouveau jeton, historique conservé.
        conn.execute("UPDATE devices SET token_hash=?, state='active', last_seen=?, ip=?, hostname=?, os_family=?, "
                     "os_name=?, agent_version=?, addresses=? WHERE id=?",
                     (_hash(token), _now(), _client_ip(), ident["hostname"], ident["os_family"], ident["os_name"],
                      ident["agent_version"], ident["addresses"], row["id"]))
        conn.execute("UPDATE device_commands SET state='cancelled', finished_at=? WHERE device_id=? AND "
                     "action='uninstall' AND state IN ('queued', 'sent', 'running')", (_now(), row["id"]))
        dev_id = row["id"]
    else:
        dev_id = conn.execute("INSERT INTO devices (uid, token_hash, enrolled_at, last_seen, ip, hostname, os_family, os_name, "
                              "agent_version, addresses) VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (uid, _hash(token), _now(), _now(), _client_ip(), ident["hostname"], ident["os_family"],
                               ident["os_name"], ident["agent_version"], ident["addresses"])).lastrowid
    if ident["net_info"] is not None:
        conn.execute("UPDATE devices SET net_info=? WHERE id=?", (ident["net_info"], dev_id))
    if ident["ifaces"] is not None:
        conn.execute("UPDATE devices SET ifaces=? WHERE id=?", (ident["ifaces"], dev_id))
    if ident["os_family"] == "android" and device_form(data) is not None:
        conn.execute("UPDATE devices SET form=? WHERE id=?", (device_form(data), dev_id))
    joined = ""
    if group:                                   # clé d'un groupe : le poste le rejoint (ses autres groupes restent)
        conn.execute("INSERT OR IGNORE INTO device_group_members (group_id, device_id) VALUES (?,?)", (group, dev_id))
        joined = ", groupe " + conn.execute("SELECT name FROM device_groups WHERE id=?", (group,)).fetchone()[0]
    conn.commit()
    renewed = f" ; identifiant de {taken} présenté sans son jeton : inscrit comme un nouveau poste" if taken else ""
    audit("parc.inscription", f"{ident['hostname']} ({FAMILIES[ident['os_family']]}, {_client_ip()}{joined}){renewed}", username="")
    # uid : l'identité retenue par le serveur (agents 2.144.0 et plus : ils la gardent). Le jeton la porte déjà.
    return {"token": f"{uid}.{token}", "uid": uid, "interval": CHECKIN}


def _store_inventory(dev, inv):
    from . import removal
    if inv.get("partial"):
        # Premier contact d'un poste : peupler tout de suite la fiche (paquets, caractéristiques) sans fixer last_scan
        # ni le comptage — le voyant reste « inventaire en cours » jusqu'à l'inventaire complet qui suit.
        _store_software(dev, inv)
        return []
    updates = [u for u in (inv.get("updates") or []) if isinstance(u, dict)][:500]
    apps = [a for a in (inv.get("apps") or []) if isinstance(a, dict)][:2000]
    clean = {
        "updates": [{"name": _text(u.get("name")), "version": _text(u.get("version"), 80),
                     "security": bool(u.get("security")), "driver": bool(u.get("driver")),
                     **({"id": _text(u.get("id"), 64)} if UPDATE_ID_RE.fullmatch(str(u.get("id") or "")) else {}),
                     # Windows (agents 2.228.2 et plus) : déjà installée, n'attend que le redémarrage — pas à installer.
                     **({"pending_reboot": True} if u.get("pending_reboot") is True else {})}
                    for u in updates],
        "apps": [{"name": _text(a.get("name")), "version": _text(a.get("version"), 80),
                  "publisher": _text(a.get("publisher"), 120),
                  # Android : numéro de version et application qui l'a installée (mises à jour proposées par loco).
                  **({"code": a["code"]} if isinstance(a.get("code"), int) and not isinstance(a.get("code"), bool) and a["code"] >= 0 else {}),
                  **({"installer": _text(a.get("installer"), 120)} if a.get("installer") else {}),
                  **removal.clean_app(dev, a, _text)} for a in apps],
        "flatpak": int(inv.get("flatpak") or 0) if str(inv.get("flatpak") or 0).isdigit() else 0,
        "error": _text(inv.get("error"), 500),
        "warning": _text(inv.get("warning"), 500),
    }
    if dev["os_family"] == "android" and isinstance(inv.get("rev"), str) and inv["rev"]:
        clean["rev"] = _text(inv["rev"], 64)        # empreinte de la liste : l'appareil ne la renvoie que si elle change
    release = _clean_release(inv.get("release"))
    if release:
        clean["release"] = release                  # nouvelle version majeure du système (agents 2.171.0 et plus)
    if dev["os_family"] == "windows" and isinstance(inv.get("store_apps"), list):
        clean["store_apps"] = removal.clean_store_apps(inv["store_apps"], _text)   # Microsoft Store (agents 2.229 et plus)
    if dev["os_family"] == "windows" and isinstance(inv.get("software"), list):
        # Logiciels hors catalogue (agents 2.175.0 et plus) : relevés par winget sur le poste, comparés ici à l'index
        # winget. Ceux du catalogue de loco suivent leur propre voie (app_updates).
        from . import winget
        skip = {r[0].lower() for r in db().execute("SELECT winget_id FROM win_apps WHERE winget_id != ''")}
        clean["software"] = winget.upgrades(inv["software"][:3000], skip)[:300]
        from . import software_failures
        software_failures.forget_resolved(db(), dev, clean["software"])
    if dev["os_family"] == "windows" and isinstance(inv.get("software_aside"), list):
        # Logiciels que l'agent a mis de côté, avec la raison (agents 2.214.0 et plus) : ils ne comptent pas comme
        # « à mettre à jour », mais la fiche du poste les montre et propose de les réparer.
        from . import winget
        clean["software_aside"] = [{"id": _text(a.get("id"), 128), "version": _text(a.get("version"), 60),
                                    "reason": _text(a.get("reason"), 300)}
                                   for a in inv["software_aside"][:100]
                                   if isinstance(a, dict) and winget.ID_RE.match(str(a.get("id") or ""))]
    if inv.get("software_note"):
        clean["software_note"] = _text(inv.get("software_note"), 300)
    from . import update_blocks
    total, security, blocked = update_blocks.counts(db(), dev, clean)
    soft, soft_blocked = update_blocks.software_counts(db(), dev, clean)
    db().execute("UPDATE devices SET inventory=?, inv_rev=?, last_scan=?, updates=?, security_updates=?, blocked_updates=?, "
                 "software_updates=?, reboot_required=? WHERE id=?",
                 (json.dumps(clean), time.time_ns(), _now(), total, security, blocked + soft_blocked, soft,
                  int(bool(inv.get("reboot_required"))), dev["id"]))
    _store_software(dev, inv)
    from . import sightings
    return sightings.note(db(), dev, clean)


def _android_system(system):
    """Ce qu'un appareil Android dit de lui-même : niveau d'API, processeurs pris en charge, droit d'installer des
    applications, batterie, veille et accès accordés. {} pour les autres systèmes."""
    if not system.get("sdk"):
        return {}
    out = {"sdk": _int(system.get("sdk")),
           "abis": [_text(a, 20) for a in system.get("abis") or [] if isinstance(a, str)][:8],
           "can_install": bool(system.get("can_install"))}
    battery, power = system.get("battery"), system.get("power")
    if isinstance(battery, dict) and isinstance(battery.get("percent"), (int, float)):
        out["battery"] = {"percent": max(0, min(100, _int(battery.get("percent")))), "charging": bool(battery.get("charging"))}
    # Application 2.200 et plus : veille d'Android (optimisation de la batterie levée ou non, mode « toujours joignable »,
    # processeur tenu éveillé en ce moment).
    if isinstance(power, dict):
        out["power"] = {"unrestricted": bool(power.get("unrestricted")),
                        "awake": "always" if power.get("awake") == "always" else "charging", "held": bool(power.get("held"))}
    # Application 2.223 et plus : contrôle à distance (service d'accessibilité) en marche, accès aux fichiers.
    out.update({key: bool(system[key]) for key in ("control", "files") if isinstance(system.get(key), bool)})
    return out


def _refresh_android_system(dev, system):
    """Contact allégé (application 2.234 et plus) : la liste des applications n'a pas changé et n'est pas renvoyée, mais la
    batterie, la veille et les accès le sont. Rien n'est écrit s'ils sont identiques."""
    clean = _android_system(system)
    data = software(dev)
    if not clean or not isinstance(data.get("system"), dict):
        return                      # aucun inventaire complet encore reçu : il apportera le tout
    merged = {k: v for k, v in data["system"].items() if k not in ("battery", "power", "control", "files")} | clean
    if merged != data["system"]:
        db().execute("UPDATE device_software SET data=?, updated_at=? WHERE device_id=?",
                     (json.dumps(dict(data, system=merged)), _now(), dev["id"]))


def _store_software(dev, inv):
    """Inventaire détaillé (paquets et Flatpak sous Linux, caractéristiques et matériel sous Linux et Windows) rangé à
    part : la liste du parc relit l'inventaire de chaque appareil et n'a pas à porter des milliers de paquets."""
    packages = [p for p in (inv.get("packages") or []) if isinstance(p, dict)][:10000]
    flatpaks = [f for f in (inv.get("flatpaks") or []) if isinstance(f, dict)][:500]
    system = inv.get("system") if isinstance(inv.get("system"), dict) else {}
    from . import removal
    snaps = removal.clean_snaps(inv.get("snaps"), _text)
    # Logiciels relevés par winget (Windows) : gardés pour savoir quels postes une nouvelle version concerne. Un relevé
    # rapide ne les porte pas : les précédents restent.
    winget_list = inv.get("software") if dev["os_family"] == "windows" and isinstance(inv.get("software"), list) else None
    if not packages and not flatpaks and not snaps and not system and winget_list is None:
        return
    clean = {
        "packages": [{"name": _text(p.get("name"), 120), "version": _text(p.get("version"), 80),
                      "arch": _text(p.get("arch"), 30), "manual": bool(p.get("manual")),
                      "size": _int(p.get("size"))} for p in packages],
        "flatpaks": [{"id": _text(f.get("id"), 200), "name": _text(f.get("name"), 120),
                      "version": _text(f.get("version"), 80), "branch": _text(f.get("branch"), 60),
                      "origin": _text(f.get("origin"), 60)} for f in flatpaks],
        "snaps": snaps,
        "system": {
            "kernel": _text(system.get("kernel"), 120), "arch": _text(system.get("arch"), 30),
            "cpu": _text(system.get("cpu"), 120), "virtualization": _text(system.get("virtualization"), 40),
            "cores": _int(system.get("cores")), "memory": _int(system.get("memory")),
            "memory_available": _int(system.get("memory_available")), "disk": _int(system.get("disk")),
            "disk_free": _int(system.get("disk_free")), "boot": _int(system.get("boot")),
            **_android_system(system),
        },
    }
    if winget_list is not None:
        clean["winget"] = {_text(s.get("id"), 128): _text(s.get("version"), 60)
                           for s in winget_list[:3000] if isinstance(s, dict) and s.get("id")}
    elif dev["os_family"] == "windows" and software(dev).get("winget"):
        clean["winget"] = software(dev)["winget"]
    hw = inv.get("hardware") if isinstance(inv.get("hardware"), dict) else None
    if hw:
        bios, board, cpu = (hw.get(k) if isinstance(hw.get(k), dict) else {} for k in ("bios", "board", "cpu"))
        clean["hardware"] = {
            "vendor": _text(hw.get("vendor"), 120), "model": _text(hw.get("model"), 120), "serial": _text(hw.get("serial"), 120),
            "bios": {k: _text(bios.get(k), 120) for k in ("vendor", "version", "date")},
            "board": {"vendor": _text(board.get("vendor"), 120), "name": _text(board.get("name"), 120)},
            "cpu": {"model": _text(cpu.get("model"), 120), "threads": _int(cpu.get("threads")), "sockets": _int(cpu.get("sockets")),
                    "cores": _int(cpu.get("cores"))},
            "memory_modules": [{"size": _text(m.get("size"), 30), "type": _text(m.get("type"), 20), "speed": _text(m.get("speed"), 30),
                                "vendor": _text(m.get("vendor"), 40), "part": _text(m.get("part"), 40), "slot": _text(m.get("slot"), 30)}
                               for m in (hw.get("memory_modules") or []) if isinstance(m, dict)][:64],
            # ssd : vrai, faux (disque mécanique) ou None quand le poste ne le sait pas (disque d'une machine virtuelle sous Windows).
            "disks": [{"name": _text(d.get("name"), 30), "model": _text(d.get("model"), 60), "size": _int(d.get("size")),
                       "ssd": d.get("ssd") if isinstance(d.get("ssd"), bool) else None}
                      for d in (hw.get("disks") or []) if isinstance(d, dict)][:64],
            "gpus": [{"name": _text(c.get("name"), 120), "vram": _int(c.get("vram")), "driver": _text(c.get("driver"), 60),
                      "pci": c["pci"].lower() if re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}", str(c.get("pci") or "")) else ""}
                     for c in (hw.get("gpus") or []) if isinstance(c, dict) and c.get("name")][:8]
        }
    db().execute("INSERT INTO device_software (device_id, data, updated_at) VALUES (?, ?, ?) "
                 "ON CONFLICT(device_id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                 (dev["id"], json.dumps(clean), _now()))


def gpu_driver_offers(dev):
    """Pilotes NVIDIA d'un poste Windows : installé, dernier publié, à mettre à jour (agents 2.192.0 et plus)."""
    if dev["os_family"] != "windows" or version_key(dev["agent_version"]) < (2, 192):
        return []
    from . import nvidia
    return nvidia.offers(dev, software(dev).get("hardware"))


def software(dev):
    row = db().execute("SELECT data FROM device_software WHERE device_id=?", (dev["id"],)).fetchone()
    try:
        data = json.loads(row["data"]) if row else {}
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def expire_commands(conn, dev_id=None):
    """Commandes envoyées restées sans réponse. Le fil de fond s'en charge aussi : un poste mort ne reviendrait jamais les solder."""
    limit = (datetime.datetime.now() - datetime.timedelta(hours=SENT_TIMEOUT_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE device_commands SET state='failed', finished_at=?, output='Pas de réponse du poste.' "
                 "WHERE state IN ('sent', 'running') AND action NOT IN ('wake', 'agent-update', 'os-upgrade') AND sent_at < ?" + (" AND device_id=?" if dev_id else ""),
                 (_now(), limit, *([dev_id] if dev_id else [])))
    longer = (datetime.datetime.now() - datetime.timedelta(hours=UPGRADE_TIMEOUT_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE device_commands SET state='failed', finished_at=?, output=? WHERE state IN ('sent', 'running') "
                 "AND action='os-upgrade' AND sent_at < ?" + (" AND device_id=?" if dev_id else ""),
                 (_now(), f"Pas de résultat du poste {UPGRADE_TIMEOUT_HOURS} h après le début de la mise à jour vers la nouvelle version.", longer,
                  *([dev_id] if dev_id else [])))
    wake.expire(conn, dev_id)
    expire_agent_updates(conn, dev_id)


def net_policy(data):
    """Réseaux de confiance annoncés par l'application Android : « wifi », « trusted:N », ou vide (actif partout)."""
    networks = data.get("networks")
    if not isinstance(networks, dict):
        return None                 # application d'avant : rien n'est annoncé, rien ne change
    count = networks.get("count")
    count = count if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 1000 else 0
    policy = {"wifi": "wifi", "trusted": f"trusted:{count}"}.get(networks.get("mode"), "")
    return policy + "+ts" if policy and networks.get("tailscale") is True else policy


def net_policy_text(dev):
    """Où l'appareil reste en contact, dit comme sur sa fiche ; vide s'il est actif partout."""
    policy = dev["net_policy"] or ""
    policy, ts = (policy[:-3], True) if policy.endswith("+ts") else (policy, False)
    if policy == "wifi":
        return _("actif hors données mobiles, et partout quand Tailscale est allumé") if ts else _("actif hors données mobiles seulement")
    if policy.startswith("trusted:"):
        count = int(policy[8:]) if policy[8:].isdigit() else 0
        if ts:
            return (_("actif sur 1 Wi-Fi approuvé, et partout quand Tailscale est allumé") if count == 1 else
                    _("actif sur %(n)s Wi-Fi approuvés, et partout quand Tailscale est allumé", n=count) if count
                    else _("actif seulement quand Tailscale est allumé (aucun Wi-Fi approuvé)"))
        return (_("actif sur 1 Wi-Fi approuvé seulement") if count == 1 else
                _("actif sur %(n)s Wi-Fi approuvés seulement", n=count) if count else _("en pause : aucun Wi-Fi approuvé"))
    return ""


# Journaux d'événements proposés sur la fiche d'un poste Windows, dans cet ordre : ceux que l'agent trouve sur le poste.
EVENT_LOGS = {
    "System": L_("Système"), "Application": L_("Application"), "Security": L_("Sécurité"), "Setup": L_("Installation"),
    "Microsoft-Windows-WindowsUpdateClient/Operational": L_("Windows Update"),
    "Microsoft-Windows-Windows Defender/Operational": L_("Microsoft Defender"),
    "Microsoft-Windows-Bits-Client/Operational": L_("Transferts BITS"),
    "Microsoft-Windows-TaskScheduler/Operational": L_("Planificateur de tâches"),
    "Microsoft-Windows-GroupPolicy/Operational": L_("Stratégies de groupe"),
    "Microsoft-Windows-PowerShell/Operational": L_("PowerShell"),
    "Microsoft-Windows-TerminalServices-LocalSessionManager/Operational": L_("Ouvertures de session"),
    "Microsoft-Windows-Kernel-PnP/Configuration": L_("Périphériques"),
}


def events_ready(dev):
    """L'observateur d'événements peut-il s'ouvrir sur la fiche de ce poste (Windows, agent récent, droit, actif) ?"""
    return (dev["os_family"] == "windows" and dev["state"] == "active" and version_key(dev["agent_version"]) >= EVENTS_AGENT
            and can("remote.events"))


def services_ready(dev):
    """L'onglet des services peut-il s'ouvrir sur la fiche de ce poste (Windows, agent récent, droit, actif) ?"""
    return (dev["os_family"] == "windows" and dev["state"] == "active" and version_key(dev["agent_version"]) >= SERVICES_AGENT
            and can("remote.services"))


def agent_outdated(dev):
    """L'agent du poste est-il plus ancien que ce serveur ?"""
    return version_key(dev["agent_version"]) < version_key(config.VERSION)


# Poste -> instant du premier report d'une action, le temps que son agent se mette à jour (mémoire du processus :
# au pire la fenêtre repart après un redémarrage du portail, ce qui ne fait que reporter un peu plus).
_AGENT_UPDATE_HOLD = {}
# Poste -> version que son agent n'a pas réussi à installer : inutile de lui faire attendre une mise à jour qui échoue.
_AGENT_UPDATE_FAILED = {}
# Ce qui attend le nouvel agent : la mise à jour du poste et toute installation de logiciel. Son code est celui qui
# change le plus d'une version à l'autre (installeurs, Windows Installer, Windows Update) : il passe d'abord.
HELD_FOR_AGENT = ("update", "os-upgrade", "install-app", "software-repair")
# Échecs passagers de la mise à jour de l'agent : Windows Installer occupé (1618), que l'agent libère et réessaie
# deux minutes plus tard, ou MSI encore en cours quand un agent d'avant la 2.216.0 disait « msiexec n'a rien écrit ».
# Ils ne lèvent pas l'attente : l'agent y arrive d'ordinaire au contact suivant (textes FR, EN et ES de l'agent).
_TRANSIENT_AGENT_FAILURE = re.compile(r"\b1618\b|rien écrit|wrote nothing|no escribió nada")


def agent_update_transient(failure):
    """L'échec annoncé par l'agent est-il passager (il réessaie seul sous peu) ?"""
    return bool(_TRANSIENT_AGENT_FAILURE.search(failure or ""))


# L'agent préfixe son échec de la version qu'il visait (« 2.216.1 : msiexec a rendu 1603 »).
_AGENT_FAILURE_VERSION = re.compile(r"\s*(\d+(?:\.\d+){1,3})\s*:")


def agent_update_stale(failure):
    """L'échec annoncé vise-t-il une version plus ancienne que celle du serveur ? Juste après une mise à jour de loco,
    l'agent remonte encore le résultat de son essai précédent : il n'a pas encore essayé la nouvelle version, et cet
    ancien échec ne doit ni solder « Mettre à jour l'agent » ni lever la retenue des mises à jour (vu en vrai : un
    agent 2.215.0 en échec vers la 2.216.1 a reçu sa mise à jour du poste avec l'ancien code, coupée une minute plus
    tard par son propre passage en 2.217.0)."""
    match = _AGENT_FAILURE_VERSION.match(failure or "")
    return bool(match) and version_key(match.group(1)) < version_key(config.VERSION)


def agent_update_waits(dev):
    """Une mise à jour ou une installation sur le poste doit-elle attendre que son agent se mette à jour ?

    Un poste resté éteint pendant une mise à jour de loco revient avec un agent ancien et une action en attente :
    il l'exécuterait avec le code d'avant, défauts corrigés compris. L'agent Windows installe son MSI dès qu'il lit
    la version du serveur, avant de traiter ses commandes ; l'action part donc au contact suivant. La fenêtre est
    bornée (AGENT_UPDATE_HOLD_MINUTES), et l'attente abandonnée dès que l'agent dit ne pas y arriver pour de bon :
    une action ne doit jamais rester bloquée. Un refus passager (Windows Installer occupé) ne lève pas l'attente.
    """
    if not agent_update_holding(dev):
        if dev["os_family"] != "windows" or not agent_outdated(dev):
            _AGENT_UPDATE_HOLD.pop(dev["id"], None)
        return False
    _AGENT_UPDATE_HOLD.setdefault(dev["id"], time.time())
    return True


def agent_update_holding(dev):
    """Comme agent_update_waits, sans ouvrir la fenêtre d'attente : pour l'affichage (« après la mise à jour de l'agent »)."""
    if dev["os_family"] != "windows" or not agent_outdated(dev):
        return False
    if _AGENT_UPDATE_FAILED.get(dev["id"]) == config.VERSION or not agent_msi()[0]:
        return False
    started = _AGENT_UPDATE_HOLD.get(dev["id"], time.time())
    return time.time() - started < AGENT_UPDATE_HOLD_MINUTES * 60


# Où regarder sur le poste quand son agent ne se met pas à jour.
AGENT_UPDATE_HINTS = {
    "windows": "Sur le poste : journal de l'agent et update.log dans %ProgramData%\\loco-client. Une installation restée "
               "ouverte dans Windows Installer (1618) bloque tout : script intégré « Libérer Windows Installer » ou redémarrage du poste.",
    "android": "L'application attend peut-être une confirmation sur l'appareil pour s'installer, ou la fonctionnalité « Appareils Android » est coupée.",
}


def settle_agent_updates(conn, dev, reported, failure=""):
    """« Mettre à jour l'agent » demandé depuis la fiche d'un poste. Un agent se met à jour seul dès qu'il lit la
    version du serveur dans la réponse à son contact : la demande n'est donc pas une commande pour lui (un agent ancien
    la dirait « non prise en charge »), loco la suit ici. Au contact du poste elle passe « en cours », et elle est
    soldée quand l'agent annonce la version du serveur.

    « failure » : l'agent (2.212.0 et plus) dit que sa dernière mise à jour n'a pas abouti, avec ce que msiexec en a
    écrit. On ne lui fait plus attendre une mise à jour qui échoue, et la demande en cours n'attend pas son délai.
    Un échec passager (Windows Installer occupé, que l'agent libère avant de réessayer) n'est pas un échec : la
    demande reste en cours et les mises à jour du poste continuent d'attendre le nouvel agent."""
    done = version_key(reported) >= version_key(config.VERSION)
    if failure and not done and (agent_update_transient(failure) or agent_update_stale(failure)):
        failure = ""
    if done:
        _AGENT_UPDATE_FAILED.pop(dev["id"], None)
    elif failure:
        _AGENT_UPDATE_FAILED[dev["id"]] = config.VERSION
    for c in conn.execute("SELECT id, state, params FROM device_commands WHERE device_id=? AND action='agent-update' "
                          "AND state IN ('queued', 'running')", (dev["id"],)).fetchall():
        before = json.loads(c["params"] or "{}").get("from") or ""
        if done:
            conn.execute("UPDATE device_commands SET state='success', finished_at=?, output=?, exit_code=0 WHERE id=?",
                         (_now(), f"Agent mis à jour : {before} → {reported}." if before and before != reported else f"Agent à jour ({reported}).", c["id"]))
        elif failure:
            hint = AGENT_UPDATE_HINTS.get(dev["os_family"], "")
            conn.execute("UPDATE device_commands SET state='failed', finished_at=?, output=? WHERE id=?",
                         (_now(), f"L'agent n'a pas pu installer la version {config.VERSION} : {failure} {hint}".strip(), c["id"]))
        elif c["state"] == "queued":
            conn.execute("UPDATE device_commands SET state='running', sent_at=?, params=? WHERE id=?",
                         (_now(), json.dumps({"from": reported}, sort_keys=True), c["id"]))


def expire_agent_updates(conn, dev_id=None):
    """Agent prévenu qui n'annonce toujours pas la version du serveur : l'échec dit où regarder."""
    limit = (datetime.datetime.now() - datetime.timedelta(minutes=AGENT_UPDATE_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
    for c in conn.execute("SELECT c.id, d.os_family, d.agent_version FROM device_commands c JOIN devices d ON d.id=c.device_id "
                          "WHERE c.action='agent-update' AND c.state='running' AND c.sent_at < ?" + (" AND c.device_id=?" if dev_id else ""),
                          (limit, *([dev_id] if dev_id else []))).fetchall():
        hint = AGENT_UPDATE_HINTS.get(c["os_family"], "Sur le poste : journalctl -u loco-client.")
        conn.execute("UPDATE device_commands SET state='failed', finished_at=?, output=? WHERE id=?",
                     (_now(), f"L'agent est resté en {c['agent_version'] or '?'} ({AGENT_UPDATE_MINUTES} min après avoir été prévenu de la "
                              f"version {config.VERSION}). {hint}", c["id"]))


def settle_lost(conn, dev, holding):
    """Les agents 2.146.2 et plus annoncent à chaque contact les actions reçues qu'ils traitent encore. Toute autre
    action « transmise » n'a jamais démarré (réponse perdue, agent arrêté ou poste redémarré avant de la lire) : elle
    repart tout de suite au lieu d'échouer après SENT_TIMEOUT_HOURS. Une action « en cours » que l'agent ne tient plus
    a été interrompue : elle est soldée sans attendre. Un résultat qui arriverait quand même reste pris en compte."""
    held = {h for h in holding[:500] if isinstance(h, int) and not isinstance(h, bool)}
    for c in conn.execute("SELECT id, state, attempts, progress FROM device_commands WHERE device_id=? AND state IN ('sent', 'running') "
                          "AND action NOT IN ('wake', 'agent-update')", (dev["id"],)).fetchall():
        if c["id"] in held:
            continue
        if c["state"] == "sent" and c["attempts"] < MAX_ATTEMPTS:
            conn.execute("UPDATE device_commands SET state='queued', sent_at='' WHERE id=?", (c["id"],))
        else:
            conn.execute("UPDATE device_commands SET state='failed', finished_at=?, output=? WHERE id=?",
                         (_now(), f"Le poste a reçu cette action {c['attempts']} fois sans jamais la démarrer." if c["state"] == "sent" else
                          lost_text(c["progress"]), c["id"]))


def lost_text(progress):
    """Action « en cours » dont le poste ne rend pas le résultat. Arrivée à sa dernière étape, elle a fini sur le poste
    et c'est son compte rendu qui s'est perdu (réseau coupé à ce moment-là) — l'inventaire qui suit dit ce qui reste ;
    sinon elle a été coupée en route. Les agents 2.225.0 et plus gardent l'action et son compte rendu sur le disque."""
    try:
        step = (json.loads(progress or "{}") or {}).get("step", "")
    except (ValueError, AttributeError):
        step = ""
    if step == "finish":
        return ("Résultat perdu : le poste a terminé l'action, mais son compte rendu n'est pas arrivé à loco (réseau coupé "
                "à ce moment-là, ou agent arrêté juste après). Son inventaire dit ce qui reste à installer.")
    return ("Action interrompue : le poste a repris contact sans en rendre le résultat (poste ou agent arrêté ou redémarré "
            "pendant l'action, ou réseau coupé au moment de le rendre)" + (f" ; dernière étape vue : {PROGRESS_STEPS[step]}" if step in PROGRESS_STEPS else "") + ".")


def reboot_held(dev, boot=0):
    """Vrai tant qu'un redémarrage annoncé par l'agent n'a pas eu lieu : il reste une minute avant l'arrêt du poste, et
    une action lancée dans cet intervalle serait coupée en plein travail. Levé dès que l'agent annonce un autre instant
    de démarrage (agents 2.146.2 et plus), sinon après REBOOT_HOLD."""
    stamp, _sep, before = (dev["reboot_pending"] or "").partition("|")
    ago = _ago(stamp) if stamp else None
    if ago is None or not datetime.timedelta(0) <= ago < datetime.timedelta(seconds=REBOOT_HOLD):
        return False
    if not boot:
        return True
    if before.isdigit() and int(before):
        return abs(boot - int(before)) <= 30            # même démarrage qu'à l'annonce : pas encore redémarré
    # Démarrage d'avant inconnu (agent qui ne le donnait pas encore) : redémarré si le poste a démarré après l'annonce
    # (une minute de marge pour l'écart d'horloge entre le poste et le serveur).
    try:
        announced = time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return True
    return boot < announced - 60


def deliverable(conn, dev, boot=0):
    """Peut-on transmettre des actions à ce poste maintenant ? Non tant qu'il a annoncé un redémarrage qui n'a pas eu
    lieu, ni tant qu'une action qui arrête l'agent ou redémarre le poste est chez lui sans résultat."""
    if reboot_held(dev, boot):
        return False
    return not any(_ends_batch(c) for c in conn.execute(
        "SELECT action, params FROM device_commands WHERE device_id=? AND state IN ('sent', 'running')", (dev["id"],)).fetchall())


def _ends_batch(cmd):
    """Action après laquelle rien d'autre ne part dans la même réponse : l'agent s'arrête là (retrait) ou redémarre le
    poste, et abandonnerait la suite sans rien en dire. Le reste part au contact suivant."""
    return (cmd["action"] in ("uninstall", "reboot", "os-upgrade")
            or cmd["action"] == "update" and bool(json.loads(cmd["params"] or "{}").get("reboot")))


WAIT = object()        # commande pas encore prête (fichier en cours de téléchargement sur loco) : elle attend


def update_params(reboot, system_only=False):
    """Paramètres d'une mise à jour demandée : redémarrage si nécessaire, et « système seulement » (sans les logiciels)."""
    return {"reboot": reboot, **({"system_only": True} if system_only else {})}


def queue_update(dev, reboot=False, scope="", apps=None):
    """Demande la mise à jour d'un poste : tout, « system » (sans les logiciels) ou « software » (Windows : catalogue de
    loco puis winget, sans Windows Update). Renvoie True si quelque chose a été ajouté. Les logiciels partent en deux
    actions : l'agent ne sait pas poser ceux du catalogue dans une mise à jour limitée à une sélection."""
    if scope != "software":
        return queue(dev, "update", update_params(reboot, scope == "system"))
    asked = bool(app_updates(dev, apps)) and queue(dev, "update", dict(update_params(reboot), software_only="catalog"))
    return bool(software_open(dev)) and queue(dev, "update", dict(update_params(reboot), software_only="winget")) or asked


def _software_plan(dev):
    """Logiciels hors catalogue à demander au poste, mis à jour par winget (agents 2.175.0 et plus ; les autres
    l'ignorent), et installeurs servis par loco. Téléchargement impossible depuis le poste : essais espacés, ou
    installeur servi par loco (agents 2.225.0 et plus)."""
    from . import software_failures, update_blocks
    ids = [s["id"] for s in update_blocks.annotate_software(db(), dev, inventory(dev).get("software") or []) if not s.get("blocked")]
    return software_failures.plan(db(), dev, ids)


def _payload(dev, cmd):
    """Action transmise à l'agent, avec ce qu'il lui faut (fichiers du catalogue vérifiés par SHA-256)."""
    params = json.loads(cmd["params"] or "{}")
    out = {"id": cmd["id"], "action": cmd["action"], "reboot": bool(params.get("reboot"))}
    if cmd["action"] == "update":
        from . import update_blocks                 # à l'envoi : un blocage posé depuis la demande s'applique
        out["blocks"] = update_blocks.patterns_for(db(), dev)
    served = {}
    if cmd["action"] == "update" and isinstance(params.get("only"), dict):
        out["only"] = update_blocks.trim(db(), dev, params["only"])   # mises à jour choisies une par une (agents 2.120.0 et plus)
        if dev["os_family"] == "windows":
            from . import software_failures
            out["software"], served = software_failures.plan(db(), dev, out["only"].get("software") or [], chosen=True)
    elif cmd["action"] == "update" and params.get("software_only"):
        if dev["os_family"] != "windows":
            return "Les logiciels seuls ne se mettent à jour que sous Windows : rien n'a été lancé."
        if params["software_only"] == "catalog":
            out["action"], out["apps"] = "install-app", [app_payload(a) for a in app_updates(dev)]     # sans Windows Update
        elif version_key(dev["agent_version"]) < SELECT_UPDATES:
            return "L'agent de ce poste est trop ancien pour mettre à jour les logiciels seuls : rien n'a été lancé."
        else:
            out["only"] = {"updates": []}            # sélection sans mise à jour Windows : Windows Update n'est pas consulté
            out["software"], served = _software_plan(dev)
    elif cmd["action"] == "update" and dev["os_family"] == "windows" and params.get("system_only"):
        out["apps"], out["software"] = [], []        # système seulement : Windows Update, rien d'autre
    elif cmd["action"] == "update" and dev["os_family"] == "windows":
        out["apps"] = [app_payload(a) for a in app_updates(dev)]
        out["software"], served = _software_plan(dev)
    if cmd["action"] == "update" and dev["os_family"] == "windows" and out.get("software"):
        # Repli à winget : pour les logiciels dont l'installeur du manifeste a été retiré par l'éditeur (HWiNFO), loco
        # résout l'installeur officiel courant ; l'agent le pose après vérification de signature (agents 2.180.0 et plus).
        # Celui que loco garde lui-même (téléchargement impossible depuis le poste) passe avant.
        from . import winget_fallback
        fallback = dict(winget_fallback.descriptors(out["software"]), **served)
        if fallback:
            out["software_fallback"] = fallback
    if cmd["action"] == "software-repair":
        # Réinstallation (désinstaller puis poser la nouvelle version) ou simple remise en jeu d'un logiciel mis de côté.
        out["software"] = params.get("software") or []
        out["mode"] = "retry" if params.get("mode") == "retry" else "reinstall"
    if cmd["action"] == "wake-relay":
        out["wake"] = {"broadcast": params.get("broadcast", ""), "macs": params.get("macs", [])}
    if cmd["action"] == "run-script":
        from . import scripts
        run = db().execute("SELECT * FROM script_runs WHERE id=?", (params.get("run_id"),)).fetchone()
        if run is None or not scripts.runs_on(run["platform"], dev["os_family"]):
            return None
        out["script"] = {"name": run["name"], "platform": run["platform"], "content": run["content"], "sha256": run["sha256"]}
        return out
    if cmd["action"] == "install-app":
        if dev["os_family"] != "windows":
            return None
        if params.get("app_snapshots"):
            from .deployments import _already_installed
            out["apps"] = [a for a in params["app_snapshots"] if params.get("force") or not _already_installed(dev, a)]
            return out
        a = db().execute("SELECT * FROM win_apps WHERE slug=? AND status='ready'", (params.get("slug", ""),)).fetchone()
        if a is None:
            return None
        out["apps"] = [app_payload(a)]
    if cmd["action"] == "install-apk":
        if dev["os_family"] != "android":
            return None
        from . import android_apps
        out["apps"] = []
        for item in params.get("apps") or []:
            if item.get("store") == "fdroid":
                state = android_apps.apk_state(item)
                if state == "pending":
                    return WAIT             # loco télécharge et vérifie l'APK : la commande partira au contact suivant
                if state != "ready":
                    return state
                item = {k: item[k] for k in ("store", "package", "name", "version", "code", "sha256", "size", "signer")}
                item["url"] = f"/agent/android/apk/{item['sha256']}"
            out["apps"].append(item)
        return out
    if cmd["action"] == "wazuh":
        from . import wazuh
        return wazuh.payload(dev, params, out)
    if cmd["action"] == "os-upgrade":
        if not upgrade_ready(dev):
            return WAIT             # l'agent se met à jour seul à ce contact : la mise à niveau part au suivant
        offer = release_offer(dev)
        if not offer or any(offer.get(k, "") != params.get(k, "") for k in ("kind", "version", "id")):
            return "La nouvelle version n'est plus proposée par le poste (refaites l'inventaire) : rien n'a été lancé."
        out["target"] = {k: offer[k] for k in ("kind", "version", "codename", "name", "id") if offer.get(k)}
        return out
    if cmd["action"] == "install-package":
        if dev["os_family"] not in ("debian", "rhel"):
            return None
        packages = [p for p in params.get("packages", []) if isinstance(p, str) and p]
        if not packages:
            return None
        out["packages"] = packages
    if cmd["action"] == "gpu-driver":
        from . import nvidia
        url, version = str(params.get("url", "")), str(params.get("version", ""))
        if dev["os_family"] != "windows" or not nvidia.URL_RE.match(url) or not nvidia.VERSION_RE.match(version):
            return None
        out.update(url=url, version=version, signer=nvidia.SIGNER, name=str(params.get("gpu", ""))[:120])
    if cmd["action"] == "remove-package":
        from . import removal
        return removal.agent_command(dev, params, out)
    return out


@app.route("/agent/api/checkin", methods=["POST"])
def agent_checkin():
    from . import sightings
    dev = _device()
    data = _json()
    ident = _identity(data)
    conn = db()
    if not isinstance(data.get("inventory"), dict):
        # Contact simple (présence, adresse, mesures) : l'agent renvoie tout cela au contact suivant, la validation
        # n'attend donc pas le disque. Un inventaire, lui, ne revient que toutes les quelques heures : il l'attend.
        relax(conn)
    # Le poste a pu changer d'adresse : elle est simplement mise à jour.
    conn.execute("UPDATE devices SET last_seen=?, ip=?, hostname=COALESCE(NULLIF(?, ''), hostname), "
                 "os_name=COALESCE(NULLIF(?, ''), os_name), agent_version=?, addresses=? WHERE id=?",
                 (_now(), _client_ip(), ident["hostname"], ident["os_name"], ident["agent_version"],
                  ident["addresses"], dev["id"]))
    if ident["net_info"] is not None:   # agents 2.134.0 et plus : cartes et réseaux, pour le réveil à distance
        conn.execute("UPDATE devices SET net_info=? WHERE id=?", (ident["net_info"], dev["id"]))
    if ident["ifaces"] is not None:     # agents 2.220.0 et plus : cartes et leurs adresses, pour les reconnaître
        conn.execute("UPDATE devices SET ifaces=? WHERE id=?", (ident["ifaces"], dev["id"]))
    wake.arrived(conn, dev["id"])
    # agents 2.212.0 et plus : « agent_update » dit pourquoi la dernière mise à jour de l'agent n'a pas abouti.
    settle_agent_updates(conn, dev, ident["agent_version"], _text(data.get("agent_update"), 300))
    if "servers" in data:           # agents 2.9.0 et plus : adresses du serveur qu'ils connaissent
        conn.execute("UPDATE devices SET servers=? WHERE id=?", (addresses.reported(data["servers"]), dev["id"]))
    reported_trust = data.get("trust") if isinstance(data.get("trust"), str) else None
    if reported_trust is not None:  # agents 2.84.0 et plus : empreinte du faisceau d'autorités épinglé
        conn.execute("UPDATE devices SET trust_sha256=? WHERE id=?", (reported_trust[:64].lower(), dev["id"]))
    fresh = []
    if isinstance(data.get("inventory"), dict):
        fresh = _store_inventory(dev, data["inventory"])
        if data["inventory"].get("partial"):
            # Premier contact : la fiche est peuplée (paquets, caractéristiques). L'agent refait tout de suite un contact
            # complet qui prendra les commandes ; on n'en envoie pas ici (il ignore cette réponse) et on reste vif.
            conn.commit()
            return {"interval": ACTIVE_INTERVAL, "scan_hours": SCAN_HOURS, "agent_version": config.VERSION, "commands": []}
        sightings.inventoried(conn, dev)
    if isinstance(data.get("metrics"), dict):           # agents 2.71.0 et plus : supervision
        from . import monitoring
        monitoring.record(conn, dev["id"], data["metrics"])
    if isinstance(data.get("wazuh"), dict):             # agents 2.166.0 et plus : état de l'agent Wazuh du poste
        from . import wazuh
        wazuh.record(conn, dev, data["wazuh"])
    if dev["os_family"] == "android":
        if isinstance(data.get("system"), dict) and not isinstance(data.get("inventory"), dict):
            _refresh_android_system(dev, data["system"])
        policy = net_policy(data)       # application 2.147.0 et plus : réseaux de confiance choisis sur l'appareil
        if policy is not None and policy != dev["net_policy"]:
            conn.execute("UPDATE devices SET net_policy=? WHERE id=?", (policy, dev["id"]))
        form = device_form(data)        # application 2.153.0 et plus : téléphone, tablette ou téléviseur
        if form is not None and form != dev["form"]:
            conn.execute("UPDATE devices SET form=? WHERE id=?", (form, dev["id"]))
    if dev["os_family"] == "android" and isinstance(data.get("adb"), dict):    # application 2.139.0 et plus
        from . import adb
        adb.record_report(conn, dev, data["adb"])
        system = data["inventory"].get("system") if isinstance(data.get("inventory"), dict) else data.get("system")
        power = system.get("power") if isinstance(system, dict) else None
        if isinstance(power, dict) and power.get("unrestricted") is False and adb.available():
            adb.battery_soon(dev, adb.link(dev, conn))     # Android peut le mettre en veille : levée par adb si appairé
    expire_commands(db(), dev["id"])
    if isinstance(data.get("holding"), list):
        settle_lost(conn, dev, data["holding"])
    boot = data.get("boot") if isinstance(data.get("boot"), int) and not isinstance(data.get("boot"), bool) and 0 < data.get("boot") < 1 << 40 else 0
    if boot and boot != dev["boot"]:    # agents 2.146.2 et plus : instant de démarrage du poste
        conn.execute("UPDATE devices SET boot=? WHERE id=?", (boot, dev["id"]))
    if dev["reboot_pending"] and not reboot_held(dev, boot):
        conn.execute("UPDATE devices SET reboot_pending='' WHERE id=?", (dev["id"],))
    # Ce qui suit engage : une commande notée « transmise » doit être sur le disque avant de partir dans la réponse (un
    # arrêt brutal ne doit ni la perdre ni la faire exécuter deux fois). Sans commande ni planification due, rien n'est
    # écrit et cette seconde validation ne coûte rien.
    conn.commit()
    sightings.share(conn, dev, fresh)   # versions que personne n'avait encore déclarées : les autres postes cherchent aussi
    durable(conn)
    dev = conn.execute("SELECT * FROM devices WHERE id=?", (dev["id"],)).fetchone()
    from . import schedules
    schedules.materialize(conn)       # planifications dues : commandes créées, occurrence suivante
    sightings.request(conn, dev)
    from . import update_blocks
    commands = []
    # Poste qui redémarre (action en cours ou redémarrage annoncé) : ses autres actions attendent son retour.
    # (La mise à jour de l'agent n'est pas une commande pour lui : voir settle_agent_updates.)
    for c in [] if not deliverable(conn, dev, boot) else conn.execute(
            "SELECT * FROM device_commands WHERE device_id=? AND state='queued' AND action != 'agent-update' "
            "AND (run_after='' OR run_after<=?) ORDER BY id", (dev["id"], _now())).fetchall():
        if (c["action"] == "install-app" and "windows_apps" in features.disabled(conn)
                or c["action"] == "run-script" and "scripts" in features.disabled(conn)
                or c["action"] == "install-apk" and "android" in features.disabled(conn)
                or c["action"] == "wazuh" and "wazuh" in features.disabled(conn)):
            continue                # fonctionnalité coupée : la commande attend sa réactivation
        actor = conn.execute("SELECT role,disabled,must_change,pending FROM users WHERE username=?", (c["created_by"],)).fetchone()
        grants = permissions.role_permissions(conn, actor["role"]) if actor and not actor["disabled"] and not actor["pending"] and not actor["must_change"] else frozenset()
        required = permissions.ACTION_PERMISSIONS.get(c["action"])
        params = json.loads(c["params"] or "{}")
        if c["action"] == "scan" and not c["created_by"]:
            grants = {required}     # recherche demandée par loco lui-même (voir sightings.py)
        if (required not in grants or params.get("reboot") and "fleet.reboot" not in grants
                or params.get("bulk_install") and "fleet.bulk_install" not in grants):
            conn.execute("UPDATE device_commands SET state='cancelled',finished_at=?,output=? WHERE id=?",
                         (_now(), "Droits insuffisants avant transmission à l'agent.", c["id"]))
            if c["action"] == "uninstall":
                conn.execute("UPDATE devices SET state='active' WHERE id=? AND state='removing'", (dev["id"],))
            continue
        if c["action"] == "update" and version_key(dev["agent_version"]) < update_blocks.AGENT_VERSION and update_blocks.for_device(conn, dev):
            continue                # agent trop ancien pour respecter un blocage : il se met à jour seul, la commande l'attend
        if c["action"] in HELD_FOR_AGENT and agent_update_waits(dev):
            continue                # l'agent se met à jour à ce contact même : la mise à jour du poste l'attend
        payload = _payload(dev, c)
        if payload is WAIT:
            continue
        if payload is None or isinstance(payload, str):
            conn.execute("UPDATE device_commands SET state='failed', finished_at=?, output=? WHERE id=?",
                         (_now(), payload if isinstance(payload, str) else
                          "Script indisponible ou incompatible avec ce système." if c["action"] == "run-script"
                          else "Logiciel absent du catalogue.", c["id"]))
            continue
        conn.execute("UPDATE device_commands SET state='sent', sent_at=?, attempts=attempts+1 WHERE id=?", (_now(), c["id"]))
        commands.append(payload)
        if _ends_batch(c):
            break                   # rien après le retrait de l'agent ni après un redémarrage : la suite au contact suivant
    conn.commit()
    answer = {"interval": CHECKIN, "scan_hours": SCAN_HOURS, "agent_version": config.VERSION, "commands": commands,
              "servers": addresses.servers(conn)}
    if _active_window(conn, dev, commands):
        answer["interval"] = min(answer["interval"], ACTIVE_INTERVAL)   # contacts adaptatifs : vif tant qu'il se passe quelque chose
    bundle = trust_pem()
    if bundle:
        # Faisceau d'autorités (loco + autorité d'entreprise éventuelle) livré par ce canal déjà épinglé, seulement à
        # l'agent qui ne l'a pas encore : il pourra suivre une bascule d'autorité sans perdre la connexion.
        sha = hashlib.sha256(bundle.encode()).hexdigest()
        answer["trust"] = {"sha256": sha, **({"pem": bundle} if reported_trust != sha else {})}
    from . import logforward
    forwarding = logforward.directive(conn, dev)
    if forwarding:
        answer["syslog"] = forwarding   # agents 2.124.0 et plus : remonter les journaux du poste
    if dev["wake_policy"]:
        answer["wake"] = {"enabled": dev["wake_policy"] == "on"}   # agents 2.135.0 et plus
    answer["update_blocks"] = {"patterns": update_blocks.patterns_for(conn, dev)}   # agents 2.137.0 et plus
    color, reason = status(dev)
    answer["indicator"] = {"color": color, "reason": reason}
    if dev["os_family"] == "android":
        if isinstance(data.get("inventory_rev"), str):
            # Application 2.234 et plus : la liste d'applications qu'elle décrit est-elle celle que loco a gardée ?
            # « ok » : elle ne la renvoie plus tant qu'elle ne change pas ; « full » (fiche refaite, sauvegarde
            # restaurée…) : elle la renvoie au contact suivant. Une application face à un serveur plus ancien, sans
            # cette réponse, envoie tout à chaque contact.
            known = inventory(dev).get("rev")
            answer["inventory"] = "ok" if known and known == data["inventory_rev"][:64] else "full"
        # Garde-fou : tant que l'écran est piloté par adb, l'agent l'affiche et contacte loco souvent pour suivre.
        from . import adb
        if adb.under_control(dev["id"]):
            answer["control"] = True
            answer["interval"] = min(answer["interval"], 3)
        else:
            answer["control"] = False
        link = adb.link(dev, conn)
        answer["adb"] = adb.directive(dev, link)        # applications 2.145.0 et plus : garder adb joignable si appairé
        from . import remote
        state = remote.channel(dev)
        if state and state["state"] == "silent":
            # Contact régulier reçu mais canal des sessions muet (fil arrêté, application gelée puis réveillée) : les
            # applications 2.225.0 et plus le relancent tout de suite, au lieu d'ignorer les sessions jusqu'au
            # redémarrage de leur service.
            answer["remote"] = "restart"
        adb.cpu_soon(dev, link)                          # processeur illisible pour l'application : lu par adb si appairé
    if dev["os_family"] == "android" and features.enabled("android") and version_key(dev["agent_version"]) < version_key(config.VERSION):
        path, sha = agent_apk()
        from . import adb
        if path and adb.can_update(dev, adb.link(dev, conn)):
            # Appareil appairé : loco installe la mise à jour par adb, sans confirmation ni analyse Play Protect sur
            # l'appareil. L'application ne la tente pas elle-même pendant ce temps ; si adb échoue, elle reprend la main.
            adb.update_soon(dev, adb.link(dev, conn), path)
        elif path:                  # applications 2.139.0 et plus : se mettent à jour seules depuis loco
            answer["agent_apk"] = {"version": config.VERSION, "sha256": sha}
        else:
            prefetch_apk()
    if dev["os_family"] == "debian":
        answer["apt_https_relay"] = apt_https_relay()       # agents 2.216.0 et plus : dépôts HTTPS injoignables en direct
    if dev["os_family"] == "windows":
        answer["wu_proxy"] = wu_proxy_directive()
        answer["windows_update"] = {"blocked": bool(dev["block_windows_update"])}
        path, _raw = agent_msi()
        data, sha = canonical_msi() if path else (None, "")
        if data:
            # Empreinte du MSI réellement servi par /agent/files/loco-client.msi (emplacements d'inscription vidés),
            # pas celle du fichier brut : sinon l'agent refuse chaque mise à jour (« empreinte du MSI incorrecte »).
            answer["agent_msi"] = {"version": config.VERSION, "sha256": sha}
        elif version_key(dev["agent_version"]) < version_key(config.VERSION):
            prefetch_msi()          # proposé au contact suivant, sans faire attendre l'agent
    return answer


PROGRESS_STEPS = {"download": L_("Téléchargement"), "verify": L_("Vérification de l'empreinte"), "install": L_("Installation"),
                  "signature": L_("Vérification de la signature"),
                  "windows_update": L_("Mises à jour Windows"), "updates": L_("Mises à jour du système"),
                  "flatpak": L_("Applications Flatpak"), "confirm": L_("En attente de confirmation sur l'appareil"),
                  "msi_wait": L_("En attente de Windows Installer (une autre installation en cours)"),
                  "os_upgrade": L_("Mise à jour vers une nouvelle version"),
                  # Action terminée, inventaire rapide en cours (agents 2.219.0 et plus) : le résultat suit en secondes.
                  "finish": L_("Vérification de ce qui reste à mettre à jour")}
# Phases d'une mise à jour du système (étape « updates ») : préparation, téléchargement puis installation.
UPDATE_PHASES = {"prepare": L_("Préparation"), "download": L_("Téléchargement"), "install": L_("Installation")}
# Phases d'une mise à niveau vers la version majeure suivante (étape « os_upgrade »).
UPGRADE_PHASES = {"prepare": L_("Mise à jour de la version actuelle"), "sources": L_("Dépôts de la nouvelle version"),
                  "download": L_("Téléchargement"), "install": L_("Installation"),
                  "reboot-first": L_("Redémarrage avant le changement de version"), "offline": L_("Installation au redémarrage")}


def _progress(value):
    """Étape remontée par l'agent, bornée : {step, phase, app, index, total, percent}."""
    if not isinstance(value, dict) or value.get("step") not in PROGRESS_STEPS:
        return None
    out = {"step": value["step"], "app": _text(value.get("app"), 100)}
    if value.get("phase") in (UPGRADE_PHASES if value["step"] == "os_upgrade" else UPDATE_PHASES):
        out["phase"] = value["phase"]
    for key, low, high in (("index", 1, 5000), ("total", 1, 5000), ("percent", 0, 100)):
        number = value.get(key)
        if isinstance(number, int) and not isinstance(number, bool) and low <= number <= high:
            out[key] = number
    items = value.get("items")
    if isinstance(items, list) and items:
        clean = [{"name": _text(it.get("name"), 120), "state": it["state"]}
                 for it in items[:120] if isinstance(it, dict) and it.get("state") in ("running", "ok", "failed") and it.get("name")]
        if clean:
            out["items"] = clean
    counts = value.get("counts")
    if isinstance(counts, dict):
        out["counts"] = {k: counts[k] for k in ("ok", "failed", "running", "total")
                         if isinstance(counts.get(k), int) and not isinstance(counts.get(k), bool) and 0 <= counts[k] <= 100000}
    return out


def progress_view(raw):
    """Étape lisible et part accomplie (0-100) d'une commande en cours, d'après la dernière remontée de l'agent."""
    try:
        p = json.loads(raw) if raw else None
    except ValueError:
        p = None
    if not isinstance(p, dict) or p.get("step") not in PROGRESS_STEPS:
        return None
    extra = {k: p[k] for k in ("items", "counts") if k in p}      # liste des paquets et compteurs (affichage en direct)
    if p["step"] == "finish":
        return {"label": str(PROGRESS_STEPS["finish"]), "percent": 99, "step": "finish", **extra}
    total, index = p.get("total") or 1, min(p.get("index") or 1, p.get("total") or 1)
    if p["step"] == "os_upgrade":
        phase = p.get("phase") if p.get("phase") in UPGRADE_PHASES else "install"
        label = str(UPGRADE_PHASES[phase]) + (f" · {p['app']}" if p.get("app") and phase in ("prepare", "install") else "")
        return {"label": label, "percent": max(1, min(99, p.get("percent") or 1)), "step": "os_upgrade", "app": p.get("app", ""),
                "phase": phase, **extra}
    if p["step"] in ("updates", "flatpak"):
        # Mises à jour du système : pourcentage de l'agent s'il le connaît, sinon la part des éléments traités.
        phase = p.get("phase", "install")
        percent = p["percent"] if "percent" in p else round(100 * (index - 1) / total)
        label = str(UPDATE_PHASES[phase]) if p["step"] == "updates" else str(PROGRESS_STEPS["flatpak"])
        if p.get("app"):
            label += f" · {p['app']}"
        if total > 1:
            label += f" · {index}/{total}"
        return {"label": label, "percent": max(1, min(99, percent)), "step": p["step"], "app": p.get("app", ""),
                "phase": phase, **extra}
    # Part de chaque logiciel : téléchargement 0-60 %, vérification 60-70 %, installation 70-100 %.
    within = {"download": 0.6 * (p.get("percent") or 0) / 100, "verify": 0.6, "signature": 0.6, "install": 0.7, "confirm": 0.8,
              "windows_update": 0.0, "msi_wait": 0.0}[p["step"]]
    overall = round(100 * ((index - 1) + within) / total)
    if p["step"] in ("confirm", "msi_wait"):
        label = str(PROGRESS_STEPS[p["step"]]) + (f" · {p['app']}" if p.get("app") else "")
    else:
        label = PROGRESS_STEPS[p["step"]] + (f" de {p['app']}" if p.get("app") else "")
    if p["step"] == "download" and "percent" in p:
        label += f" · {p['percent']} %"
    if total > 1 and p["step"] != "windows_update":
        label += f" · logiciel {index}/{total}"
    if p["step"] == "install" and isinstance(p.get("since"), int) and time.time() - p["since"] >= 120:
        # Installation longue : depuis quand, et la limite (l'agent arrête un installeur au bout de 30 min).
        label += f" · depuis {int((time.time() - p['since']) // 60)} min (arrêt au bout de 30)"
    return {"label": label, "percent": max(1, min(99, overall)), "step": p["step"]}


app.jinja_env.globals["progress_view"] = progress_view

# Déroulé global des mises à jour du parc : les mises à jour et les redémarrages qui les accompagnent.
ACTIVITY_FINISHED_HOURS = 24    # ensuite, seulement dans l'historique du poste
ACTIVITY_FINISHED_LIMIT = 100
FAILURE_LINE_RE = re.compile(r"^\s*(E:|Err:|dpkg: error|error\b|Error\b|ÉCHEC|FAILED|FALLO)")


def _activity_rows():
    """Commandes suivies par le déroulé, dans le parc du compte : (actives, terminées des dernières 24 h)."""
    base = ("SELECT c.*, d.hostname, d.os_family, d.os_name, d.form, d.state AS device_state, d.last_seen "
            "FROM device_commands c JOIN devices d ON d.id = c.device_id "
            "WHERE c.action IN ('update', 'reboot', 'os-upgrade') AND d.state != 'removed'" + scope.sql("d.id"))
    since = (datetime.datetime.now() - datetime.timedelta(hours=ACTIVITY_FINISHED_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    active = db().execute(base + " AND c.state IN ('queued', 'sent', 'running') ORDER BY c.id").fetchall()
    finished = db().execute(base + " AND c.state IN ('success', 'failed') AND c.finished_at >= ? "
                            "ORDER BY c.finished_at DESC, c.id DESC LIMIT ?", (since, ACTIVITY_FINISHED_LIMIT)).fetchall()
    return active, finished


def _command_online(c):
    return presence({"last_seen": c["last_seen"], "state": c["device_state"]})["online"]


def _activity_signature(active, finished):
    """Change quand une ligne change d'état ou qu'un poste en attente apparaît ou disparaît, et toutes les 5 min pour
    garder justes les « il y a … » ; pas à chaque paquet (les barres et les listes sont réécrites en place). Les tâches
    de Home Assistant et de Proxmox comptent aussi, avec leur dernière ligne."""
    systems = system_activity()
    return hashlib.sha256(json.dumps([[[c["id"], c["state"], _command_online(c)] for c in active],
                                      [[c["id"], c["state"]] for c in finished],
                                      [[r["id"], r["state"], r.get("step", "")] for part in systems.values() for r in part],
                                      int(time.time() // 300)]).encode()).hexdigest()[:16]


def _failure_reason(view, output):
    """Pourquoi une commande a échoué : les éléments en échec, sinon la ligne d'erreur du journal."""
    failed = [i["name"] for i in (view or {}).get("items", []) if i["state"] == "failed"]
    if failed:
        return ", ".join(failed[:3]) + ("…" if len(failed) > 3 else "")
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    line = next((line for line in reversed(lines) if FAILURE_LINE_RE.match(line)), lines[-1] if lines else "")
    return re.sub(r"^(ÉCHEC|FAILED|FALLO)\s*", "", line)[:160]         # la ligne affiche déjà « Échec »


def _success_summary(c, view):
    """Ce qu'une commande réussie a fait ; rien plutôt que la dernière ligne du journal, souvent sans rapport."""
    if c["action"] == "reboot":
        return (c["output"] or "").strip()[:160]
    if c["action"] == "os-upgrade":
        return upgrade_summary(c["output"])
    n = ((view or {}).get("counts") or {}).get("ok", 0)
    if not n:
        return ""
    if c["os_family"] == "windows":
        return _("%(n)s mise à jour installée", n=n) if n == 1 else _("%(n)s mises à jour installées", n=n)
    return _("%(n)s paquet installé", n=n) if n == 1 else _("%(n)s paquets installés", n=n)


UPGRADE_DONE_RE = re.compile(r"^(Passé à|Upgraded to|Actualizado a|Windows Update ?: (nouvelle version installée|new version installed|nueva versión instalada))\b")


def upgrade_summary(output):
    """Ligne du compte rendu d'une mise à niveau réussie qui dit la version atteinte (« Passé à Debian GNU/Linux 13 »)."""
    return next((line.strip()[:160] for line in (output or "").splitlines() if UPGRADE_DONE_RE.match(line.strip())), "")


SYSTEM_JOB_ACTIONS = {"homeassistant": ("update-core", "update-os", "update-supervisor", "update-addon", "update-hacs",
                                       "restart-core", "reboot-host"),
                      "proxmox": ("update", "reboot", "reboot-after", "reboot-wait", "reboot-needed", "lxc-agent", "lxc-start")}


def system_activity():
    """Tâches de Home Assistant et de Proxmox suivies par le déroulé avec celles des postes : mises à jour et
    redémarrages, en cours, en attente, terminés depuis 24 h — selon les droits du compte."""
    from . import homeassistant, proxmox_system
    since = (datetime.datetime.now() - datetime.timedelta(hours=ACTIVITY_FINISHED_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    sources = []
    if features.enabled("homeassistant") and can("homeassistant.view"):
        sources.append(("homeassistant", "homeassistant_jobs", "homeassistant_hosts", "Home Assistant", "ha",
                        "homeassistant_host", lambda j: str(homeassistant.ACTIONS.get(j["action"], ("",))[0])))
    if features.enabled("proxmox") and can("proxmox.view"):
        sources.append(("proxmox", "proxmox_system_jobs", "proxmox_hosts", "Proxmox VE", "server",
                        "proxmox_system_host", lambda j: str(proxmox_system.ACTIONS.get(j["action"], ""))))
    running, waiting, done = [], [], []
    for key, jobs, hosts, system, icon, endpoint, title in sources:
        marks = ",".join("?" * len(SYSTEM_JOB_ACTIONS[key]))
        for j in db().execute(f"SELECT j.*, h.name AS host_name FROM {jobs} j JOIN {hosts} h ON h.id=j.host_id "
                              f"WHERE j.action IN ({marks}) AND (j.state IN ('queued', 'running') OR j.finished_at>=?) "
                              f"ORDER BY j.id", (*SYSTEM_JOB_ACTIONS[key], since)).fetchall():
            lxc = key == "proxmox" and j["guest_vmid"] is not None
            if lxc and not scope.whole():
                continue
            label = title(j) + (f" · {j['label']}" if j["label"] and not lxc else "")
            lines = [line.strip() for line in (j["output"] or "").splitlines() if line.strip()]
            item = {"id": f"{icon}-{j['id']}", "href": url_for(endpoint, host_id=j["host_id"], _anchor=f"px-job-{j['id']}" if lxc else None), "icon": icon,
                    "hostname": j["guest_name"] if lxc else j["host_name"], "os_short": f"LXC {j['guest_vmid']}" if lxc else system,
                    "label": label, "state": j["state"],
                    "action": "system", "by": j["created_by"], "online": True, "progress": None}
            if j["state"] == "running":
                running.append(dict(item, step=lines[-1][:160] if lines else _("En cours"), since=ago_text(j["started_at"] or j["created_at"])))
            elif j["state"] == "queued":
                waiting.append(dict(item, tone="warn", status=_("En file"), detail=_("après la tâche en cours"), since=ago_text(j["created_at"])))
            else:
                done.append(dict(item, ok=j["state"] == "success", view=None, detail=lines[-1][:160] if lines else "",
                                 since=ago_text(j["finished_at"] or j["created_at"]), finished=j["finished_at"] or ""))
    done.sort(key=lambda r: r["finished"], reverse=True)
    return {"running": running, "waiting": waiting, "done": done}


def update_activity(active, finished):
    """Lignes du déroulé : en cours (avancement), en attente (ce qu'elles attendent vraiment), terminées (échecs d'abord)."""
    running, waiting, done = [], [], []
    now = _now()

    def line(c):
        return {"id": c["id"], "dev_id": c["device_id"], "hostname": c["hostname"] or str(c["device_id"]),
                "os_short": short_os(c["os_name"]), "os_family": c["os_family"], "form": c["form"], "action": c["action"], "label": action_label(c), "state": c["state"],
                "by": c["created_by"]}
    for c in active:
        item, online = line(c), _command_online(c)
        item["online"] = online
        if c["state"] == "running":
            item["progress"] = progress_view(c["progress"]) if c["action"] in ("update", "os-upgrade") else None
            item["since"] = ago_text(c["sent_at"] or c["created_at"])
            item["seen"] = ago_text(c["last_seen"])
            running.append(item)
            continue
        item["since"] = ago_text(c["created_at"])
        if c["run_after"] and c["run_after"] > now:
            item.update(tone="", status=_("Planifiée"), detail=_("le %(date)s", date=date_fr(c["run_after"][:16])))
        elif not online and c["state"] == "sent":       # déjà remise à l'agent : plus rien à attendre de ce côté
            item.update(tone="warn", status=_("Sans réponse du poste"), detail=_("vu %(seen)s", seen=ago_text(c["last_seen"])))
        elif not online:
            item.update(tone="", status=_("Poste hors ligne"),
                        detail=_("vu %(seen)s · partira à son retour", seen=ago_text(c["last_seen"])))
        elif c["state"] == "sent":
            item.update(tone="warn", status=_("Transmise à l'agent"), detail=_("démarrage imminent"))
        else:
            item.update(tone="warn", status=_("Au prochain contact"), detail=_("moins de %(v)s min", v=CHECKIN // 60))
        waiting.append(item)
    waiting.sort(key=lambda r: not r["online"])         # d'abord ce qui va partir
    for c in finished:
        item, view = line(c), progress_view(c["progress"]) if c["action"] in ("update", "os-upgrade") else None
        item.update(ok=c["state"] == "success", view=view, since=ago_text(c["finished_at"]))
        item["detail"] = _success_summary(c, view) if item["ok"] else _failure_reason(view, c["output"])
        done.append(item)
    done.sort(key=lambda r: r["ok"])                    # tri stable : les échecs d'abord, puis du plus récent au plus ancien
    systems = system_activity()
    running += systems["running"]
    waiting += systems["waiting"]
    done = sorted(done + systems["done"], key=lambda r: r["ok"])     # les échecs d'abord, l'ordre de chacun gardé
    return {"running": running, "waiting": waiting, "done": done,
            "offline": sum(1 for r in waiting if not r["online"]), "failures": sum(1 for r in done if not r["ok"])}


def updating_count():
    """Pastille de navigation : ce qui bouge vraiment, sans les postes hors ligne ni les planifications à venir."""
    now = datetime.datetime.now()
    alive = (now - datetime.timedelta(seconds=ONLINE_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        n = db().execute("SELECT COUNT(*) FROM device_commands c JOIN devices d ON d.id = c.device_id "
                         "WHERE c.action IN ('update', 'reboot', 'os-upgrade') AND c.state IN ('queued', 'sent', 'running') "
                         "AND d.state != 'removed' AND d.last_seen >= ? AND (c.run_after = '' OR c.run_after <= ?)"
                         + scope.sql("d.id"), (alive, _now())).fetchone()[0]
        # Home Assistant et Proxmox : leurs mises à jour et redémarrages en cours, comme dans le déroulé.
        for key, table in (("homeassistant", "homeassistant_jobs"), ("proxmox", "proxmox_system_jobs")):
            if features.enabled(key) and can(key + ".view"):
                marks = ",".join("?" * len(SYSTEM_JOB_ACTIONS[key]))
                n += db().execute(f"SELECT COUNT(*) FROM {table} WHERE state IN ('queued', 'running') AND action IN ({marks})",
                                  SYSTEM_JOB_ACTIONS[key]).fetchone()[0]
        return n
    except Exception:  # noqa: BLE001 - une pastille de navigation ne doit jamais faire tomber une page
        return 0


def failed_updates_count():
    """Postes dont une mise à jour a échoué depuis 24 h, sans réussite depuis."""
    since = (datetime.datetime.now() - datetime.timedelta(hours=ACTIVITY_FINISHED_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    return db().execute("SELECT COUNT(DISTINCT c.device_id) FROM device_commands c JOIN devices d ON d.id = c.device_id "
                        "WHERE c.action = 'update' AND c.state = 'failed' AND c.finished_at >= ? AND d.state != 'removed' "
                        "AND NOT EXISTS (SELECT 1 FROM device_commands n WHERE n.device_id = c.device_id "
                        "AND n.action = 'update' AND n.state = 'success' AND n.id > c.id)" + scope.sql("d.id"),
                        (since,)).fetchone()[0]


@app.route("/agent/api/result", methods=["POST"])
def agent_result():
    from . import sightings
    dev = _device()
    data = _json()
    try:
        cmd_id = int(data.get("id"))
    except (TypeError, ValueError):
        abort(400)
    state = data.get("state")
    if state not in ("running", "success", "failed", "deferred", "interrupted"):
        abort(400)
    conn = db()
    cmd = conn.execute("SELECT * FROM device_commands WHERE id=? AND device_id=?", (cmd_id, dev["id"])).fetchone()
    if cmd is None:
        abort(404)
    output = _text(data.get("output"), 65536)
    code = data.get("exit_code") if isinstance(data.get("exit_code"), int) else None
    if state == "running":
        conn.execute("UPDATE device_commands SET state='running' WHERE id=? AND state='sent'", (cmd_id,))
        progress = _progress(data.get("progress"))
        if progress:
            # Début de l'étape en cours (même étape, même logiciel : on garde son début) : une installation longue dit
            # depuis quand elle tourne.
            try:
                before = json.loads(cmd["progress"] or "{}")
            except ValueError:
                before = {}
            same = all(before.get(k) == progress.get(k) for k in ("step", "app", "index"))
            progress["since"] = before.get("since") if same and isinstance(before.get("since"), int) else int(time.time())
            conn.execute("UPDATE device_commands SET progress=? WHERE id=? AND state='running'", (json.dumps(progress), cmd_id))
    elif state == "interrupted":
        # Agents 2.225.0 et plus : l'action notée « en cours » sur le disque n'a pas fini — poste redémarré (Windows Update,
        # quelqu'un, coupure), agent mis à jour ou arrêté. L'agent le dit à son retour, avec la cause qu'il a trouvée.
        # Coupure prévue (redémarrage demandé, mise à jour de l'agent) : une mise à jour ou une installation repart seule,
        # une fois ; sinon (plantage, coupure de courant), elle est en échec, avec la cause.
        note = _text(data.get("output"), 2000) or "Action interrompue."
        if data.get("planned") is True and cmd["action"] in RESUMABLE and cmd["state"] in ("sent", "running") and cmd["attempts"] < MAX_ATTEMPTS:
            conn.execute("UPDATE device_commands SET state='queued', sent_at='', progress='', output=? WHERE id=?",
                         ((cmd["output"] + "\n" if cmd["output"] else "") + note + " Reprise automatique.", cmd_id))
        elif cmd["state"] in ("sent", "running", "failed"):
            conn.execute("UPDATE device_commands SET state='failed', finished_at=?, output=? WHERE id=?",
                         (_now(), (cmd["output"] + "\n" if cmd["output"] else "") + note, cmd_id))
    elif state == "deferred":
        # Agents 2.216.0 et plus : une série d'installations s'est arrêtée entre deux éléments parce qu'une nouvelle
        # version de l'agent est proposée. L'action repart en file (sans compter cet envoi) et attend le nouvel agent.
        # Ce qui a déjà été fait est gardé : le compte rendu final du nouvel agent s'y ajoute.
        conn.execute("UPDATE device_commands SET state='queued', sent_at='', progress='', attempts=MAX(attempts-1, 0), output=? "
                     "WHERE id=? AND state IN ('sent', 'running')", (output, cmd_id))
        _AGENT_UPDATE_HOLD.setdefault(dev["id"], time.time())
    else:
        if cmd["output"] and cmd["state"] in ("sent", "running"):
            # Première partie, faite avant la mise à jour de l'agent : c'est elle qui cède si le tout dépasse la limite.
            output = (cmd["output"][:max(0, 65535 - len(output))] + "\n" + output)[:65536]
        conn.execute("UPDATE device_commands SET state=?, finished_at=?, output=?, exit_code=? WHERE id=?",
                     (state, _now(), output, code, cmd_id))
        if cmd["action"] == "update" and dev["os_family"] == "windows":
            # Échecs des logiciels hors catalogue : classés (réseau, droits, paquet) ; un téléchargement impossible
            # espace les essais et fait récupérer l'installeur par loco (voir software_failures).
            from . import software_failures
            software_failures.record(conn, dev, output)
    fresh = _store_inventory(dev, data["inventory"]) if isinstance(data.get("inventory"), dict) else []
    if state == "success" and (cmd["action"] in ("reboot", "os-upgrade") or cmd["action"] == "update" and json.loads(cmd["params"] or "{}").get("reboot")
                               and isinstance(data.get("inventory"), dict) and data["inventory"].get("reboot_required")):
        # L'agent redémarre le poste (tout de suite pour « Redémarrer », une minute après une mise à jour) : ses autres
        # actions attendent son retour, constaté dès qu'il annonce un autre instant de démarrage.
        conn.execute("UPDATE devices SET reboot_pending=? WHERE id=?", (f"{_now()}|{dev['boot']}", dev["id"]))
    if cmd["action"] == "uninstall" and state == "success":
        conn.execute("UPDATE devices SET state='removed', token_hash='' WHERE id=?", (dev["id"],))
    unenroll = None
    if cmd["action"] == "wazuh" and state == "success":  # agent Wazuh retiré : son entrée du manager aussi (état gardé AVANT ce compte rendu)
        from . import wazuh
        unenroll = wazuh.removed(conn, dev, cmd, data.get("wazuh"))
    if isinstance(data.get("wazuh"), dict):             # état de l'agent Wazuh après une installation ou un retrait
        from . import wazuh
        wazuh.record(conn, dev, data["wazuh"])
    if state in ("success", "failed"):
        from .deployments import cleanup_artifacts
        cleanup_artifacts(conn)
    record_contact(dev, conn)
    conn.commit()
    sightings.share(conn, dev, fresh)
    if unenroll:
        wazuh.unenroll_soon(unenroll)
    dev = conn.execute("SELECT * FROM devices WHERE id=?", (dev["id"],)).fetchone()
    color, reason = status(dev)
    answer = {"ok": True, "indicator": {"color": color, "reason": reason}}
    if dev["os_family"] == "windows" and agent_outdated(dev) and agent_msi()[0]:
        # Nouvelle version de loco pendant l'action : l'agent (2.216.0 et plus) le voit à son prochain avancement et se
        # met à jour avant l'élément suivant de la série. Le MSI et son empreinte viennent du contact qui suit.
        answer["agent_msi"] = {"version": config.VERSION}
    return answer


PEM_CERT_RE = re.compile(r"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", re.S)


def trust_pem():
    """Faisceau d'autorités que les agents épinglent : l'autorité loco en tête, puis l'autorité d'entreprise choisie
    (trust.pem, tenu à jour par l'agent root) ; sinon l'autorité loco seule. Vide : certificat fourni à l'installation
    (--tls-cert), les agents s'en remettent au magasin du système."""
    for name in ("trust.pem", "ca.crt"):
        try:
            with open(os.path.join(config.TLS_DIR, name)) as f:
                text = f.read()
        except OSError:
            continue
        if PEM_CERT_RE.search(text):
            return text
    return ""


def _ca_pem():
    return trust_pem().strip()


def _agent_source(name):
    with open(os.path.join(AGENT_DIR, name), encoding="utf-8") as f:
        source = f.read().replace("@VERSION@", config.VERSION)
    for mark, template in (("@APT_DETECT@", "apt-proxy.sh"), ("@DNF_PLUGIN@", "dnf-loco.py")):
        if mark in source:
            from .clients import raw_template
            source = source.replace(mark, base64.b64encode(raw_template(template).encode()).decode())
    if "@CONSOLE_LIB@" in source:
        # Un seul fichier autonome à installer/mettre à jour, avec les sources et licences embarquées.
        from pathlib import Path
        folder = Path(AGENT_DIR, "console")
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(folder.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                    entry = zipfile.ZipInfo(path.relative_to(folder).as_posix())
                    entry.compress_type = zipfile.ZIP_DEFLATED
                    archive.writestr(entry, path.read_bytes())
        source = source.replace("@CONSOLE_LIB@", base64.b64encode(output.getvalue()).decode())
    return source


# Agent Windows : MSI joint à la release GitHub de cette version de loco (construit par la CI, windows/client/),
# ou déposé à côté du portail (serveur hors ligne, essais). Téléchargé à la première demande, empreinte vérifiée.
RELEASES = "https://github.com/ShaNouhAr/loco/releases/download"
_MSI_LOCK = threading.Lock()


def _msi_cache():
    return os.path.join(config.DATA, "agents", f"loco-client-{config.VERSION}.msi")


_PREFETCH = {"last": 0.0}


def prefetch_msi():
    """Télécharge en arrière-plan le MSI de cette version (au plus une tentative toutes les dix minutes).
    Sans lui, les agents Windows plus anciens ne se voient proposer aucune mise à jour après celle du serveur."""
    if time.time() - _PREFETCH["last"] < 600:
        return
    _PREFETCH["last"] = time.time()
    threading.Thread(target=agent_msi, kwargs={"fetch": True}, name="loco-msi", daemon=True).start()


def agent_msi(fetch=False):
    """(chemin, sha256) du MSI de l'agent Windows de cette version, ou (None, raison)."""
    for path in (os.path.join(AGENT_DIR, "loco-client.msi"), _msi_cache()):
        if os.path.isfile(path):
            return path, _file_sha256(path)
    if not fetch:
        return None, "absent"
    with _MSI_LOCK:
        if os.path.isfile(_msi_cache()):
            return _msi_cache(), _file_sha256(_msi_cache())
        name = f"loco-client-{config.VERSION}.msi"
        try:
            sums = _get_url(f"{RELEASES}/v{config.VERSION}/SHA256SUMS", 65536).decode()
            expected = next((line.split()[0].lower() for line in sums.splitlines()
                             if len(line.split()) == 2 and line.split()[1].lstrip("*") == name), "")
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                return None, f"{name} absent de la version publiée {config.VERSION}"
            data = _get_url(f"{RELEASES}/v{config.VERSION}/{name}", 64 * 1024 * 1024)
        except OSError as e:
            return None, f"téléchargement depuis GitHub impossible : {e}"
        if hashlib.sha256(data).hexdigest() != expected:
            return None, "empreinte SHA-256 du MSI incorrecte"
        os.makedirs(os.path.dirname(_msi_cache()), exist_ok=True)
        # Nom temporaire unique : plusieurs processus du portail peuvent télécharger en même temps.
        fd, tmp = tempfile.mkstemp(prefix=".msi-", dir=os.path.dirname(_msi_cache()))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, _msi_cache())
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        _SHA.pop(_msi_cache(), None)
        return _msi_cache(), expected


# Applications Android : l'agent (loco-agent) et le portail d'administration en application (loco-admin), joints à la
# release GitHub de cette version (android/client/), ou déposés à côté du portail (serveur hors ligne, essais).
# Génériques : chaque route les préconfigure pour ce serveur à l'envoi (voir apksign).
APK_NAMES = ("loco-agent", "loco-admin")
_APK_LOCK = threading.Lock()


def _apk_cache(name="loco-agent"):
    return os.path.join(config.DATA, "agents", f"{name}-{config.VERSION}.apk")


_APK_PREFETCH = {}


def prefetch_apk(name="loco-agent"):
    """Télécharge en arrière-plan l'APK de cette version (au plus une tentative toutes les dix minutes par APK)."""
    if time.time() - _APK_PREFETCH.get(name, 0.0) < 600:
        return
    _APK_PREFETCH[name] = time.time()
    threading.Thread(target=release_apk, args=(name,), kwargs={"fetch": True}, name=f"{name}-apk", daemon=True).start()


def agent_apk(fetch=False):
    """(chemin, sha256) de l'APK de l'agent Android de cette version, ou (None, raison)."""
    return release_apk("loco-agent", fetch)


def release_apk(name, fetch=False):
    """(chemin, sha256) de l'APK `name` (APK_NAMES) de cette version, ou (None, raison) : déposé à côté du portail,
    sinon en cache, sinon téléchargé depuis la release GitHub de cette version (si fetch) et vérifié par SHA256SUMS."""
    if name not in APK_NAMES:
        raise ValueError(name)
    cache = _apk_cache(name)
    for path in (os.path.join(AGENT_DIR, f"{name}.apk"), cache):
        if os.path.isfile(path):
            return path, _file_sha256(path)
    if not fetch:
        return None, "absent"
    with _APK_LOCK:
        if os.path.isfile(cache):
            return cache, _file_sha256(cache)
        asset = f"{name}-{config.VERSION}.apk"
        try:
            sums = _get_url(f"{RELEASES}/v{config.VERSION}/SHA256SUMS", 65536).decode()
            expected = next((line.split()[0].lower() for line in sums.splitlines()
                             if len(line.split()) == 2 and line.split()[1].lstrip("*") == asset), "")
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                return None, f"{asset} absent de la version publiée {config.VERSION}"
            data = _get_url(f"{RELEASES}/v{config.VERSION}/{asset}", 64 * 1024 * 1024)
        except OSError as e:
            return None, f"téléchargement depuis GitHub impossible : {e}"
        if hashlib.sha256(data).hexdigest() != expected:
            return None, "empreinte SHA-256 de l'APK incorrecte"
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".apk-", dir=os.path.dirname(cache))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, cache)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        _SHA.pop(cache, None)
        return cache, expected


# Emplacements gravés dans le MSI (mêmes chaînes et longueurs que windows/client/loco-client.wxs).
_MSI_FIELDS = (
    (b"@LOCO_PROVISION_SERVER@" + b"." * 137, "server"),
    (b"@LOCO_PROVISION_KEY@" + b"." * 76, "key"),
    (b"@LOCO_PROVISION_CA@" + b"." * 109, "ca"),
)


def msi_servers(servers):
    """Valeur SERVER du MSI : les adresses à essayer, séparées par des virgules, autant qu'en tient l'emplacement."""
    room = len(_MSI_FIELDS[0][0])
    out = []
    for url in servers:
        if len(",".join(out + [url]).encode()) <= room:
            out.append(url)
    return ",".join(out)


def _stamp_msi(data, server="", key="", ca=""):
    """Grave l'adresse, la clé d'inscription et l'empreinte de l'autorité dans les emplacements du MSI (complétés
    d'espaces, que l'agent rogne). Valeurs vides = emplacements vidés (MSI générique pour ps1/GPO). Un MSI sans
    emplacement (ancienne version) est renvoyé inchangé."""
    values = {"server": server, "key": key, "ca": ca}
    out = bytearray(data)
    for placeholder, field in _MSI_FIELDS:
        encoded = values[field].encode()
        if len(encoded) > len(placeholder):
            raise ValueError(f"{field} trop long pour le MSI")
        index = out.find(placeholder)
        if index >= 0:
            out[index:index + len(placeholder)] = encoded.ljust(len(placeholder), b" ")
    return bytes(out)


_CANON = {}


def canonical_msi():
    """MSI servi par défaut (ps1, GPO) : emplacements d'inscription vidés. Déterministe → empreinte SHA-256 stable."""
    path, reason = agent_msi(fetch=True)
    if path is None:
        return None, reason
    raw = _file_sha256(path)
    if _CANON.get("raw") != raw:
        with open(path, "rb") as f:
            data = _stamp_msi(f.read())
        _CANON.clear()
        _CANON.update(raw=raw, data=data, sha=hashlib.sha256(data).hexdigest())
    return _CANON["data"], _CANON["sha"]


_SHA = {}


def _file_sha256(path):
    st = os.stat(path)
    key = (st.st_size, st.st_mtime_ns)
    if _SHA.get(path, (None,))[0] != key:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _SHA[path] = (key, h.hexdigest())
    return _SHA[path][1]


def _get_url(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise OSError("fichier trop volumineux")
    return data


def _ca_fingerprint():
    """Empreinte épinglée à l'installation des agents : celle de l'autorité loco, en tête du faisceau."""
    m = PEM_CERT_RE.search(_ca_pem())
    return hashlib.sha256(base64.b64decode("".join(m.group(1).split()))).hexdigest() if m else ""


def served_pins():
    """Empreintes SHA-256 des certificats que le portail présente en HTTPS (le sien, et ceux importés ou d'une autorité
    d'entreprise), puis celle de l'autorité loco. La commande d'enrôlement Windows les reconnaît : elle fonctionne sur
    un poste qui n'a pas encore l'autorité de loco, sans accepter pour autant n'importe quel certificat."""
    pins = []
    for name in ("server.crt", "imported.crt", "enterprise.crt"):
        try:
            with open(os.path.join(config.TLS_DIR, name), encoding="ascii", errors="replace") as f:
                found = PEM_CERT_RE.search(f.read())
        except OSError:
            continue
        if found:
            try:
                pins.append(hashlib.sha256(base64.b64decode("".join(found.group(1).split()))).hexdigest())
            except ValueError:
                continue
    return list(dict.fromkeys(p for p in pins + [_ca_fingerprint()] if p))


# Contrôle du certificat pour la commande d'enrôlement Windows : compilé à la volée, car Windows PowerShell vérifie le
# certificat sur un autre fil d'exécution, où un bloc de script PowerShell ne peut pas s'exécuter (« aucune instance
# d'exécution disponible sur ce thread »). Accepte un certificat déjà reconnu par Windows, ou l'un de ceux de loco.
WINDOWS_PIN = ("Add-Type 'using System.Net;using System.Net.Security;public static class LocoPin{static string[] p;"
               "public static void On(string[] pins){p=pins;ServicePointManager.SecurityProtocol|=(SecurityProtocolType)3072;"
               "ServicePointManager.ServerCertificateValidationCallback=(s,c,h,e)=>e==SslPolicyErrors.None||(c!=null&&"
               "System.Array.IndexOf(p,System.BitConverter.ToString(System.Security.Cryptography.SHA256.Create()"
               ".ComputeHash(c.GetRawCertData())).Replace(\"-\",\"\"))>=0);}}';")


def windows_command(base, key):
    """Commande d'enrôlement Windows (Windows PowerShell, administrateur). Le certificat de loco est reconnu par son
    empreinte : rien à importer avant, et un autre certificat (interception) reste refusé. Un certificat déjà reconnu par
    le poste (autorité d'entreprise) passe comme d'habitude. base : une adresse, ou la liste des adresses à essayer dans
    l'ordre (nom DNS puis IP) — l'erreur montrée est celle de la dernière."""
    bases = [base] if isinstance(base, str) else list(base)
    path = f"/agent/windows.ps1?key={key}"
    pins = served_pins() if bases[0].startswith("https://") else []
    listed = ",".join("'" + p.upper() + "'" for p in pins)
    prefix = f"{WINDOWS_PIN}[LocoPin]::On(@({listed}));" if pins else ""
    if len(bases) == 1:
        return f"{prefix}irm '{bases[0]}{path}' | iex"
    first = ",".join(f"'{b}'" for b in bases[:-1])
    return (f"{prefix}$s=$null;foreach($u in @({first})){{try{{$s=irm \"$u{path}\";break}}catch{{}}}};"
            f"if(-not $s){{$s=irm '{bases[-1]}{path}'}};$s|iex")


def linux_fetch(bases, path, output=""):
    """curl d'une ressource de loco, essayée à chaque adresse dans l'ordre (nom DNS puis IP) ; seule l'erreur de la
    dernière est montrée. output : fichier où l'écrire (sinon la sortie standard)."""
    opt = f"-fsSLo {output}" if output else "-fsSL"
    tries = [f"curl {opt} '{b}{path}'" for b in bases]
    if len(tries) == 1:
        return tries[0]
    return "{ " + " || ".join(t + " 2>/dev/null" for t in tries[:-1]) + " || " + tries[-1] + "; }"


def _check_key():
    """Clé du serveur ou d'un groupe (403 sinon), reprise telle quelle dans le script ou le paquet servi."""
    key_group(request.args.get("key", ""))
    return request.args["key"]


@app.route("/agent/linux.sh")
def agent_linux_installer():
    return Response(_linux_script(_check_key()), mimetype="text/x-shellscript")


def linux_installer():
    """Installeur de l'agent Linux avec la clé du serveur, tel que /agent/linux.sh le sert : loco le pose lui-même dans
    les conteneurs LXC d'un Proxmox relié."""
    return _linux_script(enroll_key())


def _linux_script(key):
    """Script d'installation de l'agent Linux pour ce serveur : agent, autorité épinglée, adresses (essayées dans
    l'ordre à l'inscription) et clé."""
    from .addresses import enroll_servers
    servers = enroll_servers()
    return render_template("agent-linux.sh", server=servers[0], servers=",".join(servers), key=key, ca=_ca_pem(),
                           version=config.VERSION, agent=_agent_source("loco-client.py"))


def repos_available(kind):
    """Le paquet « agent et dépôts » suppose la fonctionnalité correspondante active sur ce serveur."""
    return features.enabled("apt") if kind == "deb" else config.RPM_ENABLED and features.enabled("rpm")


def _repos_script(kind):
    """Configuration des dépôts embarquée dans le paquet : adresse HTTPS, le paquet confiant l'autorité au système."""
    if not repos_available(kind):
        abort(404)
    if kind == "deb":
        from .clients import apt_detect
        return render_template("setup.sh", **apt_detect(config.HTTPS_URL))
    return render_template("rpm-setup.sh", base=config.HTTPS_URL, https_url=config.HTTPS_URL, upstreams=config.RPM_UPSTREAMS)


def _agent_package(kind):
    key = _check_key()
    repos = _repos_script(kind) if request.args.get("depots") == "1" else None
    build, name, mime = {"deb": (agentpkg.build_deb, agentpkg.deb_name, "application/vnd.debian.binary-package"),
                         "rpm": (agentpkg.build_rpm, agentpkg.rpm_name, "application/x-rpm")}[kind]
    data = build(_linux_script(key), config.VERSION, config.HTTPS_URL, repos=repos, ca=_ca_pem() if repos else "")
    return Response(data, mimetype=mime,
                    headers={"Content-Disposition": f'attachment; filename="{name(config.VERSION, bool(repos))}"'})


@app.route("/agent/loco-client.deb")
def agent_deb():
    """Paquet Debian / Ubuntu de l'agent (clé d'inscription incluse) ; avec depots=1, configure aussi APT."""
    return _agent_package("deb")


@app.route("/agent/loco-client.rpm")
def agent_rpm():
    """Paquet Rocky Linux / AlmaLinux / RHEL de l'agent ; avec depots=1, configure aussi DNF."""
    return _agent_package("rpm")


@app.route("/agent/wu.pac")
def agent_wu_pac():
    """Configuration automatique du proxy (PAC) que l'agent pose sur les postes Windows 11 pour Windows Update.

    Vu chez un collègue (Windows 11 25H2, moteur 1511) : Windows Update cherche ses services (tas02.sls…) par le proxy
    automatique de Windows et ignore le proxy WinHTTP ; derrière un pare-feu qui coupe Windows Update en direct, la
    recherche échouait en 0x80072EFE. Ce PAC n'envoie au proxy de loco QUE les domaines de Windows Update, avec repli
    direct (« PROXY …; DIRECT ») ; tout le reste — la navigation des utilisateurs comprise — part en direct. Hors du
    réseau de loco, le PAC est injoignable et Windows sort en direct : un portable en déplacement se met à jour chez
    Microsoft. Public comme les scripts d'amorçage : il ne contient que l'adresse du proxy et des domaines publics."""
    from . import wupdate
    directive = wu_proxy_directive()
    lines = ["// loco : proxy de Windows Update (le reste en direct).", "function FindProxyForURL(url, host) {"]
    if directive:
        route = f"PROXY {directive['host']}:{directive['port']}; DIRECT"
        lines += [f"  var wu = {json.dumps(wupdate.proxy_domains())};",
                  "  host = host.toLowerCase();",
                  "  for (var i = 0; i < wu.length; i++)",
                  f"    if (host == wu[i] || dnsDomainIs(host, \".\" + wu[i])) return {json.dumps(route)};"]
    lines += ['  return "DIRECT";', "}", ""]
    response = Response("\n".join(lines), mimetype="application/x-ns-proxy-autoconfig")
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/agent/windows.ps1")
def agent_windows_installer():
    """Script d'amorçage : télécharge le MSI depuis loco (empreinte vérifiée) et l'installe avec les réglages."""
    key = _check_key()
    data, sha = canonical_msi()
    if data is None:
        reason = sha.replace("'", "''")
        script = f"Write-Warning 'Agent Windows indisponible sur le serveur loco : {reason}.'\n"
    else:
        from .addresses import enroll_servers
        from .clients import client_base
        servers = enroll_servers()
        script = render_template("agent-windows.ps1", server=servers[0], servers=",".join(servers), key=key, ca_sha256=_ca_fingerprint(),
                                 version=config.VERSION, msi_url=client_base() + "/agent/files/loco-client.msi",
                                 msi_sha256=sha)
    return Response(script.replace("\r\n", "\n").replace("\n", "\r\n"), mimetype="text/plain")


@app.route("/agent/files/<name>")
def agent_file(name):
    """Agent des postes (installation et mise à jour automatique de l'agent) ; sans secret."""
    if name == "loco-client.py":
        return Response(_agent_source(name), mimetype="text/plain")
    if name == "loco-client.msi":
        data, reason = canonical_msi()
        if data is None:
            # Indisponible pour l'instant (GitHub injoignable…) : le dire au lieu d'un 404 muet.
            current_app.logger.warning("MSI de l'agent %s indisponible : %s", config.VERSION, reason)
            return Response(f"loco-client.msi {config.VERSION} indisponible : {reason}. Réessayez dans un instant.\n",
                            status=503, mimetype="text/plain", headers={"Retry-After": "30"})
        return Response(data, mimetype="application/x-msi",
                        headers={"Content-Disposition": "attachment; filename=loco-client.msi"})
    if name == "loco-agent.apk":
        if not features.enabled("android"):
            abort(404)
        path, reason = agent_apk(fetch=True)
        if path is None:
            current_app.logger.warning("APK de l'agent %s indisponible : %s", config.VERSION, reason)
            return Response(f"loco-agent.apk {config.VERSION} indisponible : {reason}. Reessayez dans un instant.\n",
                            status=503, mimetype="text/plain", headers={"Retry-After": "30"})
        with open(path, "rb") as f:
            data = f.read()
        return Response(data, mimetype="application/vnd.android.package-archive",
                        headers={"Content-Disposition": "attachment; filename=loco-agent.apk"})
    abort(404)


@app.route("/agent/ca.pem")
def agent_ca():
    """Autorité (CA) de loco, publique : l'application Android la récupère à l'inscription, puis en fait confirmer
    l'empreinte par la personne avant de l'épingler. Un certificat d'autorité n'est pas un secret."""
    pem = trust_pem()
    if not pem:
        abort(404)
    return Response(pem, mimetype="application/x-pem-file",
                    headers={"Content-Disposition": "attachment; filename=loco-ca.pem"})


@app.route("/agent/windows/enroll.msi")
@login_required
def agent_enroll_msi():
    """MSI prêt pour ce serveur : un double-clic installe le service ET inscrit le poste (adresse, clé et empreinte
    de l'autorité gravées dans le MSI). Réservé aux comptes autorisés à enrôler (voir permissions.ENDPOINTS).
    Avec « groupe », la clé de ce groupe : le poste le rejoint à l'inscription."""
    group = enrollment_group(request.args.get("groupe", ""))
    path, reason = agent_msi(fetch=True)
    if path is None:
        current_app.logger.warning("MSI de l'agent %s indisponible : %s", config.VERSION, reason)
        return Response(f"loco-client.msi {config.VERSION} indisponible : {reason}. Réessayez dans un instant.\n",
                        status=503, mimetype="text/plain", headers={"Retry-After": "30"})
    from .addresses import enroll_servers
    with open(path, "rb") as f:
        data = _stamp_msi(f.read(), server=msi_servers(enroll_servers()), key=group_key(group["id"]) if group else enroll_key(),
                          ca=_ca_fingerprint())
    return Response(data, mimetype="application/x-msi",
                    headers={"Content-Disposition": "attachment; filename=loco-client.msi"})


@app.route("/agent/android/enroll.apk")
@login_required
def agent_enroll_apk():
    """APK prêt pour ce serveur : une fois installé et ouvert, il inscrit l'appareil tout seul, sans rien saisir.
    L'adresse, la clé d'inscription et l'empreinte de l'autorité sont gravées dans le bloc de signature de l'APK
    (voir apksign) — sa signature reste valable, aucune re-signature. Réservé aux comptes autorisés à enrôler (voir
    permissions.ENDPOINTS) ; avec « groupe », la clé de ce groupe. L'empreinte étant transmise ici, l'appareil
    épingle l'autorité sans demander de confirmation ; l'APK générique (saisie manuelle) reste proposé à côté."""
    if not features.enabled("android"):
        abort(404)
    group = enrollment_group(request.args.get("groupe", ""))
    return _stamped_apk(group["id"] if group else None)


def _stamped_apk(group_id):
    """L'APK de cette version, avec l'adresse, la clé d'inscription (du serveur ou du groupe) et l'empreinte de
    l'autorité gravées dans son bloc de signature."""
    path, reason = agent_apk(fetch=True)
    if path is None:
        current_app.logger.warning("APK de l'agent %s indisponible : %s", config.VERSION, reason)
        return Response(f"loco-agent.apk {config.VERSION} indisponible : {reason}. Reessayez dans un instant.\n",
                        status=503, mimetype="text/plain", headers={"Retry-After": "30"})
    from .addresses import enroll_servers
    servers = enroll_servers()
    cfg = json.dumps({"server": servers[0], "servers": servers, "key": group_key(group_id) if group_id else enroll_key(),
                      "ca": _ca_fingerprint()}, separators=(",", ":")).encode()
    try:
        with open(path, "rb") as f:
            data = apksign.stamp(f.read(), cfg)
    except apksign.ApkError as e:
        current_app.logger.warning("APK de l'agent non tamponnable (%s) : %s", config.VERSION, e)
        return Response(f"loco-agent.apk {config.VERSION} non preconfigurable : {e}.\n",
                        status=503, mimetype="text/plain", headers={"Retry-After": "30"})
    return Response(data, mimetype="application/vnd.android.package-archive",
                    headers={"Content-Disposition": "attachment; filename=loco-agent.apk", "Cache-Control": "no-store"})


# QR code de la page Enrôlement : un lien temporaire vers l'APK préconfiguré, que l'appareil photo du téléphone ouvre
# sans compte ni saisie. Il porte la clé d'inscription (comme l'APK lui-même) : valable QR_TTL, gardé tant qu'il reste
# QR_REUSE (une page rechargée montre le même), au plus QR_MAX à la fois. Servi sous /agent/ : ouvert aux réseaux des
# postes, et en HTTP quand il est actif (le téléphone ne connaît pas encore l'autorité de loco).
QR_SETTING = "android_qr_links"
QR_TTL, QR_REUSE, QR_MAX = 30 * 60, 10 * 60, 20
QR_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{24,64}")


def _qr_links():
    try:
        links = json.loads(setting(QR_SETTING) or "[]")
    except (TypeError, ValueError):
        links = []
    now = time.time()
    return [link for link in links if isinstance(link, dict) and isinstance(link.get("t"), str) and link.get("exp", 0) > now]


def android_qr_link(group_id):
    """{url, expires} du lien à mettre dans le QR code, pour la clé du serveur (group_id None) ou celle d'un groupe."""
    links, now = _qr_links(), time.time()
    link = next((x for x in links if x.get("g") == group_id and x["exp"] - now > QR_REUSE), None)
    if link is None:
        link = {"t": secrets.token_urlsafe(24), "exp": now + QR_TTL, "g": group_id}
        links = (links + [link])[-QR_MAX:]
        set_setting(QR_SETTING, json.dumps(links))
    base = config.HTTP_URL or config.HTTPS_URL
    return {"url": f"{base}/agent/android/{link['t']}.apk", "expires": link["exp"], "http": bool(config.HTTP_URL)}


@app.route("/agent/android/<token>.apk")
def agent_android_qr(token):
    """APK préconfiguré par le lien temporaire d'un QR code (voir android_qr_link) : sans compte, l'appareil s'inscrit
    ensuite tout seul. 404 pour un lien inconnu ou expiré."""
    if not features.enabled("android") or not QR_TOKEN_RE.fullmatch(token):
        abort(404)
    link = next((x for x in _qr_links() if hmac.compare_digest(x["t"].encode(), token.encode())), None)
    if link is None:
        abort(404)
    if link.get("g") and db().execute("SELECT 1 FROM device_groups WHERE id=?", (link["g"],)).fetchone() is None:
        abort(404)
    audit("parc.android.qr", f"APK préconfiguré téléchargé par le QR code depuis {_client_ip()}", username="")
    return _stamped_apk(link.get("g"))


def enrollment_groups():
    """Groupes où le compte peut inscrire des postes : tous pour tout le parc ; sinon ceux attribués à son profil
    (un poste inscrit ailleurs, ou sans groupe, sortirait de son parc)."""
    from . import groups
    rows = groups.listing("device")
    if scope.whole():
        return rows
    _whole, declared, _devices = scope.declared(db(), g.user["role"])
    return [r for r in rows if r["id"] in declared]


def enrollment_group(value):
    """Groupe d'inscription (paramètre « groupe ») : sans choix, aucun pour tout le parc et le premier de ses groupes
    pour un profil limité ; 404 pour un groupe hors de sa portée, 403 si un profil limité n'a aucun groupe."""
    choices = enrollment_groups()
    if value:
        group = next((c for c in choices if str(c["id"]) == str(value)), None)
        if group is None:
            abort(404)
        return group
    if scope.whole():
        return None
    if not choices:
        abort(403)
    return choices[0]


@app.route("/fleet/groups/<int:group_id>/enroll-key", methods=["POST"])
@login_required
def fleet_group_rotate_key(group_id):
    """Nouvelle clé pour un groupe : MSI, paquets et commandes déjà distribués pour ce groupe cessent d'inscrire."""
    conn = db()
    row = conn.execute("SELECT name FROM device_groups WHERE id=?", (group_id,)).fetchone()
    if row is None:
        abort(404)
    conn.execute("UPDATE device_groups SET enroll_key=? WHERE id=?", (secrets.token_urlsafe(18), group_id))
    audit("parc.cle-groupe", row["name"], commit=False)
    conn.commit()
    flash(_("Nouvelle clé d'inscription pour le groupe %(name)s : les fichiers et commandes précédents de ce groupe "
            "n'inscrivent plus de poste.", name=row["name"]), "ok")
    return redirect(url_for("enrollment", groupe=group_id))


# --------------------------------------------------------------------------- portail

def _rows(apps=None):
    apps = catalog() if apps is None else apps
    out = []
    # Actions en cours de tous les postes en une requête (index des seules actions en cours), plutôt qu'une par poste.
    waiting = {}
    for c in db().execute("SELECT * FROM device_commands INDEXED BY device_commands_active "
                          "WHERE state IN ('queued', 'sent', 'running') ORDER BY id"):
        waiting.setdefault(c["device_id"], []).append(c)
    # Sans la colonne « inventory » : ce que la liste en tire est gardé en mémoire (_digest), l'inventaire n'est relu
    # que pour un poste dont il a changé.
    last_results()
    for d in db().execute(f"SELECT {list_columns()} FROM devices WHERE state != 'removed'" + scope.sql() + " ORDER BY hostname COLLATE NOCASE"):
        color, reason = status(d, apps)
        cmds = waiting.get(d["id"], [])
        # Mise à jour ou redémarrage déjà lancés : montrés comme tels, et plus proposés tant qu'ils ne sont pas finis.
        out.append(dict({"d": d, "color": color, "reason": reason, "apps": len(app_updates(d, apps)) + software_open(d),
                         "apps_held": len(software_held(d)), "pending": cmds, "needs_update": needs_update(d, apps)},
                        **in_progress(d, cmds)))
    return out


def _commands(key):
    from .addresses import enroll_servers
    bases, http = enroll_servers(), config.HTTP_URL
    ca = _ca_fingerprint()
    server = msi_servers(bases)
    commands = {
        "servers": bases,
        "windows": windows_command(bases, key),
        "windows_http": f"irm '{http}/agent/windows.ps1?key={key}' | iex" if http else "",
        # MSI téléchargé à la main : sans ces paramètres, il installe le service sans l'inscrire. Plusieurs adresses :
        # l'agent les essaie dans l'ordre à l'inscription.
        "msi_server": server,
        "msiexec": (f'msiexec /i "%USERPROFILE%\\Downloads\\loco-client.msi" SERVER={server} KEY={key}'
                    + (f" CA_SHA256={ca}" if ca else "") + " /qb"),
        "msi_urls": [u + "/agent/files/loco-client.msi" for u in bases + ([http] if http else [])],
        "linux": f"{linux_fetch(bases, f'/agent/linux.sh?key={key}')} | sudo sh",
        "linux_http": f"curl -fsSL '{http}/agent/linux.sh?key={key}' | sudo sh" if http else "",
    }
    # Paquets de l'agent, seuls ou avec les dépôts (« _full ») : téléchargés depuis le portail puis copiés sur le
    # poste, ou récupérés directement par le poste.
    for kind, tool, name in (("deb", "apt", agentpkg.deb_name), ("rpm", "dnf", agentpkg.rpm_name)):
        for full in (False, True):
            tag, file = kind + ("_full" if full else ""), name(config.VERSION, full)
            path = f"/agent/loco-client.{kind}?key={key}" + ("&depots=1" if full else "")
            commands.update({f"{tag}_path": path, f"{tag}_install": f"sudo {tool} install ./{file}",
                             f"{tag}_fetch": f"{linux_fetch(bases, path, file)} && sudo {tool} install ./{file}",
                             f"{tag}_fetch_http": f"curl -fsSLo {file} '{http}{path}' && sudo {tool} install ./{file}"
                             if http else ""})
    return commands


SEVERITY = {"red": 0, "orange": 1, "grey": 2, "green": 3}
PAGE_SIZE = 50


def main_address(dev):
    """Adresse à afficher : celle par laquelle loco voit le poste s'il la déclare, sinon la plus utile qu'il déclare
    (IPv4 du réseau local avant Tailscale, un VPN ou l'IPv6 ; jamais un pont Docker ni une IPv6 temporaire). L'ordre
    seul ne suffit pas : le pont d'un poste qui a Docker peut passer devant sa carte réseau, et un téléphone relayé par
    Tailscale annonce d'abord ses IPv6."""
    return ipam.main_address(dev) or ""


# Version de Windows d'après son numéro de build, pour un agent d'avant 2.223 qui ne la donne pas encore (les suivants
# la lisent dans le registre, comme les Paramètres de Windows : une version récente y figure sans attendre ce tableau).
WINDOWS_RELEASES = {19041: "2004", 19042: "20H2", 19043: "21H1", 19044: "21H2", 19045: "22H2",
                    22000: "21H2", 22621: "22H2", 22631: "23H2", 26100: "24H2", 26200: "25H2", 26300: "26H2"}


def short_os(name):
    """Système sans l'éditeur, pour la liste du parc : « Windows 11 Professionnel 25H2 », « Windows Server 2025 Standard
    · 26100.4349 », « Debian 13.2 (trixie) » (le nom complet reste en infobulle). La version de Windows (25H2…) y reste :
    sans elle, « Mettre à jour vers 26H2 » ne disait pas d'où le poste partait ; Windows Server, nommé par son année,
    garde son build et sa révision (le mois de ses correctifs)."""
    name = re.sub(r"^Microsoft\s+", "", name or "")
    build = re.search(r"\(\d+\.\d+\.(\d+)(?:\.(\d+))?\)$", name)
    name = re.sub(r"\s*\(\d+(\.\d+){1,3}\)$", "", name)
    if build and name.startswith("Windows"):
        if "Server" in name:
            name += " · " + build.group(1) + ("." + build.group(2) if build.group(2) and build.group(2) != "0" else "")
        elif not re.search(r"\b(\d{2}H\d|\d{4})$", name):
            release = WINDOWS_RELEASES.get(int(build.group(1)))
            if release:
                name += " " + release
    return name.replace(" GNU/Linux", "").strip()


def os_version(dev):
    """Version du système pour le filtre « Système » : « 25H2 » (Windows 10 et 11), « 13 » (Debian), « 24.04 »
    (Ubuntu), « 16 » (Android) ; "" quand il n'y en a pas (Windows Server, nommé par son année)."""
    return _os_version(dev["os_family"], dev["os_name"])


@functools.lru_cache(maxsize=512)
def _os_version(family, name):
    if family == "windows":
        found = re.search(r"\b(\d{2}H\d)$", short_os(name))
        return found.group(1) if found else ""
    if family == "android":
        found = re.match(r"Android (\d+)", name or "")
        return found.group(1) if found else ""
    found = re.search(r"(?:^|\s)(\d+(?:\.\d+)?)", (name or "").replace(" GNU/Linux", ""))
    if not found:
        return ""
    version = found.group(1)
    # Ubuntu se désigne par année et mois (24.04) ; les autres par leur version majeure (Debian 13, Rocky 9).
    return version if re.match(r"(?i)ubuntu\b", name or "") else version.split(".")[0]


# Filtre « Système » de la liste : la famille, puis la distribution — pas la version.
SYSTEM_FAMILIES = (("windows", L_("Windows")), ("linux", L_("Linux")), ("android", L_("Android")))


def system_family(dev):
    return dev["os_family"] if dev["os_family"] in ("windows", "android") else "linux"


@functools.lru_cache(maxsize=512)
def _distribution(family, name):
    name = re.sub(r"^Microsoft\s+", "", name or "").strip()
    if family == "android":
        return "Android"
    if family == "windows":
        found = re.match(r"Windows(?: Server)? \d+(?: R2)?", name)        # Windows 10, Windows 11, Windows Server 2025
        return found.group(0) if found else "Windows"
    words = []
    for word in name.replace(" GNU/Linux", "").split():
        if re.search(r"\d", word) or word.startswith("("):
            break
        words.append(word)
    return " ".join(words) or "Linux"


def distribution(dev):
    """Distribution d'un poste, sans version ni édition : « Windows 11 », « Windows Server 2025 », « Debian », « Ubuntu »,
    « Rocky Linux », « Android »."""
    return _distribution(dev["os_family"], dev["os_name"])


def _slug(label):
    return re.sub(r"[^a-z0-9]+", "-", _fold(label)).strip("-")


def _systems(rows):
    """Familles et distributions présentes dans ces lignes, avec le nombre de postes de chacune, et pour chaque
    distribution ses versions (« Windows 11 » : 25H2, 26H2). Windows et Linux sont toujours proposés ; Android seulement
    s'il y en a."""
    found = {}
    for r in rows:
        label = distribution(r["d"])
        item = found.setdefault(system_family(r["d"]), {}).setdefault(_slug(label), {"key": _slug(label), "label": label, "count": 0, "versions": {}})
        item["count"] += 1
        version = os_version(r["d"])
        if version:
            slot = item["versions"].setdefault(version, {"key": item["key"] + "--" + _slug(version), "label": version, "count": 0})
            slot["count"] += 1
    out = []
    for key, label in SYSTEM_FAMILIES:
        dists = sorted(found.get(key, {}).values(), key=lambda d: d["label"].lower())
        for d in dists:
            d["versions"] = sorted(d["versions"].values(), key=lambda v: _version_order(v["label"]))
        if dists or key != "android":
            out.append({"key": key, "label": str(label), "count": sum(d["count"] for d in dists), "dists": dists})
    return out


def _version_order(label):
    """25H2 après 24H2, 13 après 12, 24.04 après 22.04."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", label.lower())]


def _group_names():
    names = {}
    for r in db().execute("SELECT m.device_id, g.id, g.name FROM device_group_members m JOIN device_groups g ON g.id=m.group_id "
                          "ORDER BY g.name COLLATE NOCASE"):
        names.setdefault(r[0], []).append({"id": r[1], "name": r[2]})
    return names


def _urgency(row):
    return SEVERITY.get(row["color"], 9), (row["d"]["label"] or row["d"]["hostname"] or "").lower()


def _enrich(rows, names=None):
    """Colonnes de la liste : adresse du poste, compteurs, groupes, contact en clair ; postes à traiter d'abord."""
    from . import remote
    names = _group_names() if names is None else names
    relays = ipam.routers() if rows else {}
    for r in rows:
        d = r["d"]
        own = (d["addresses"] or "").split()
        via = d["ip"] if d["ip"] and own and d["ip"] not in own else ""
        r.update(label=status_label(d, r["color"]), presence=presence(d), address=main_address(d),
                 os_short=short_os(d["os_name"]) or FAMILIES.get(d["os_family"], ""),
                 via=f"Tailscale · {relays[via]}" if via in relays else via,
                 system=d["updates"], security=d["security_updates"],
                 linux=d["os_family"] != "windows", seen=ago_text(d["last_seen"]), groups=names.get(d["id"], []),
                 release=release_offer(d), channel=remote.channel(d) if d["os_family"] == "android" else None)
    rows.sort(key=_urgency)
    return rows


def _fleet_view(rows, view):
    """Filtre « Hors ligne », « Redémarrage nécessaire » ou « Mise à jour vers une nouvelle version » : (lignes gardées,
    filtre reconnu, nombre de postes de chacun)."""
    tests = {"hors-ligne": lambda r: not is_online(r["d"]), "redemarrage": lambda r: reboot_needed(r["d"]),
             "nouvelle-version": lambda r: bool(release_offer(r["d"])),
             # Système et logiciels, chacun de son côté (un serveur à jour de Windows Update dont un logiciel traîne).
             "systeme": lambda r: r["d"]["state"] == "active" and r["d"]["updates"] > 0,
             "logiciels": lambda r: r["d"]["state"] == "active" and (r["apps"] > 0 or r.get("apps_held", 0) > 0)}
    extras = {key: sum(1 for r in rows if test(r)) for key, test in tests.items()}
    if view not in tests:
        return rows, "", extras
    return [r for r in rows if tests[view](r)], view, extras


def _fold(text):
    return "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c)).casefold()


def _search(rows, query, names):
    """Postes dont le nom, le système, une adresse ou un groupe contient tous les mots recherchés."""
    terms = _fold(query).split()
    if not terms:
        return rows
    found = []
    for r in rows:
        d = r["d"]
        text = _fold(" ".join([d["label"] or "", d["hostname"] or "", d["os_name"] or "", d["addresses"] or "", d["ip"] or ""]
                              + [g["name"] for g in names.get(d["id"], [])]))
        if all(term in text for term in terms):
            found.append(r)
    return found


# Home Assistant, Proxmox et équipements réseau : lignes de Mon parc à côté des postes, filtrées et comptées comme eux.
# Ils ne sont membres d'aucun groupe, n'ont pas de distribution ; leur famille de système est la leur.
EXTRA_FAMILIES = (("homeassistant", "Home Assistant"), ("proxmox", "Proxmox VE"), ("lxc", "LXC"), ("network", L_("Équipements réseau")))


def _extra_items(extras):
    """(genre, famille, ligne, texte cherchable) de chaque ligne hors postes."""
    for kind, family, base in (("ha", "homeassistant", "Home Assistant"), ("px", "proxmox", "Proxmox VE"),
                               ("lxc", "lxc", "Proxmox"), ("nd", "network", "")):
        for x in extras[kind]:
            words = [str(x.get(k) or "") for k in ("name", "host", "hostname", "node", "address", "version", "system", "model", "family")]
            yield kind, family, x, _fold(" ".join(words + [base]))


def _keep_extras(extras, test):
    kept = {key: [] for key in extras}
    for kind, family, x, text in _extra_items(extras):
        if test(family, x, text):
            kept[kind].append(x)
    return kept


def _extra_count(extras, test=lambda family, x: True):
    return sum(1 for _kind, family, x, _text in _extra_items(extras) if test(family, x))


EXTRA_VIEWS = {"hors-ligne": lambda x: not x["online"], "redemarrage": lambda x: bool(x.get("reboot_required")) and x["online"],
               "nouvelle-version": lambda x: False, "systeme": lambda x: bool(x.get("updates")), "logiciels": lambda x: False}


def _ha_fleet_rows():
    try:
        from . import homeassistant
        return homeassistant.fleet_rows()
    except Exception:
        return []


def _px_fleet_rows():
    try:
        from . import proxmox_system
        return proxmox_system.fleet_rows()
    except Exception:
        return []


def _net_fleet_rows():
    try:
        from . import network
        return network.fleet_rows()
    except Exception:
        return []


@app.route("/fleet")
@login_required
def fleet():
    rows = _rows()
    from . import groups, proxmox_system
    group_id = request.args.get("group", "")
    selected_group = None
    if group_id:
        group_id = groups.identifiers([group_id])[0]
        selected_group = groups._group("device", group_id)
        member_ids = {r[0] for r in db().execute("SELECT device_id FROM device_group_members WHERE group_id=?", (group_id,))}
        rows = [r for r in rows if r["d"]["id"] in member_ids]
    others = {"ha": [], "px": [], "nd": [], "lxc": []}
    if not selected_group:
        others = {"ha": _ha_fleet_rows(), "px": _px_fleet_rows(), "nd": _net_fleet_rows(), "lxc": proxmox_system.lxc_rows()}
    elif scope.whole():
        for key, kind, load in (("ha", "homeassistant", _ha_fleet_rows), ("px", "proxmox", _px_fleet_rows)):
            hosts = {r[0] for r in db().execute(f"SELECT host_id FROM {kind}_group_members WHERE group_id=?", (group_id,))}
            if hosts:
                others[key] = [row for row in load() if row["id"] in hosts]
    devices_total = len(rows)
    managed = {"ha": bool(others["ha"]), "px": bool(others["px"])}     # avant les filtres : pour les textes des fenêtres
    # Ce que « Tout mettre à jour » fera vraiment : tout le groupe ou le parc, quels que soient les filtres affichés —
    # sans les postes dont la mise à jour est déjà demandée, comptés à part (« en cours ») ; Home Assistant et Proxmox
    # compris, chacun selon son droit.
    to_update_devices = sum(1 for r in rows if r["needs_update"] and not r["updating"])
    to_update = to_update_devices + (0 if selected_group else
        sum(1 for x in others["ha"] if x["updates"] and not x["busy"] and can("homeassistant.update"))
        + sum(1 for x in others["px"] if x["updates"] and x["ssh"] and not x["busy"] and not x["blocked"] and can("proxmox.update")))
    updating = sum(1 for r in rows if r["updating"]) + (0 if selected_group else
               sum(1 for k in ("ha", "px", "lxc") for x in others[k] if x["busy"]))
    names = _group_names()
    query = request.args.get("q", "").strip()[:100]
    rows = _search(rows, query, names)
    terms = _fold(query).split()
    others = _keep_extras(others, lambda family, x, text: all(term in text for term in terms))
    counts = {c: sum(1 for r in rows if r["color"] == c) + _extra_count(others, lambda f, x, c=c: x["color"] == c)
              for c in ("green", "orange", "red", "grey")}
    systems = _systems(rows) + [{"key": key, "label": str(label), "count": n, "dists": []} for key, label in EXTRA_FAMILIES
                                if (n := _extra_count(others, lambda f, x, key=key: f == key))]
    total = len(rows) + _extra_count(others)
    state = request.args.get("statut", "")
    system, dist = request.args.get("os", ""), request.args.get("dist", "")
    if state in counts:
        rows = [r for r in rows if r["color"] == state]
        others = _keep_extras(others, lambda family, x, text: x["color"] == state)
    # Une distribution (ou une de ses versions) choisie l'emporte sur la famille (et dit laquelle c'est) ; une valeur
    # inconnue ne filtre rien.
    families = {d["key"]: f["key"] for f in systems for d in f["dists"]}
    versions = {v["key"]: (f["key"], d, v) for f in systems for d in f["dists"] for v in d["versions"]}
    dist_choice = None
    if dist in versions:
        system, chosen_dist, chosen = versions[dist]
        dist_choice = {"label": f"{chosen_dist['label']} {chosen['label']}", "count": chosen["count"]}
        rows = [r for r in rows if _slug(distribution(r["d"])) == chosen_dist["key"] and os_version(r["d"]) == chosen["label"]]
        others = _keep_extras(others, lambda family, x, text: False)
    elif dist in families:
        system = families[dist]
        rows = [r for r in rows if _slug(distribution(r["d"])) == dist]
        others = _keep_extras(others, lambda family, x, text: False)
    else:
        dist = ""
        if system in {f["key"] for f in systems}:
            rows = [r for r in rows if system_family(r["d"]) == system]
            others = _keep_extras(others, lambda family, x, text: family == system)
        else:
            system = ""
    rows, view, extras = _fleet_view(rows, request.args.get("voir", ""))
    for key, test in EXTRA_VIEWS.items():
        extras[key] += _extra_count(others, lambda f, x, test=test: test(x))
    if view:
        others = _keep_extras(others, lambda family, x, text: EXTRA_VIEWS[view](x))
    rows.sort(key=_urgency)
    shown = len(rows)
    pages = max(1, (shown + PAGE_SIZE - 1) // PAGE_SIZE)
    try:
        page = min(pages, max(1, int(request.args.get("page", "1"))))
    except ValueError:
        page = 1
    rows = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    lxc = proxmox_system.lxc_links({r["d"]["id"] for r in rows}) if rows else {}
    # Sans l'heure du dernier contact : elle changeait à chaque minute et refaisait toute la liste pour rien (« vu il y a »
    # avance seul dans le navigateur) ; les jauges de ressources suivent au plus toutes les QUIET_EVERY secondes.
    from . import remote
    signature = hashlib.sha256(json.dumps([int(time.time() // QUIET_EVERY), [[r["d"]["id"], r["color"], r["reason"],
                                             is_online(r["d"]), [c["state"] for c in r["pending"]], r["rebooting"],
                                             (remote.channel(r["d"]) or {}).get("state") if r["d"]["os_family"] == "android" else None]
                                            for r in rows],
                                           counts, [[f["key"], f["count"], [[d["key"], d["count"], [[v["key"], v["count"]] for v in d["versions"]]] for d in f["dists"]]] for f in systems],
                                           extras, shown, to_update, updating,
                                           [[i, c["running"], c["starting"], c["startable"]] for i, c in sorted(lxc.items())],
                                           [[k, x["id"], x["color"], x["label"], x["busy"], x["online"], x.get("updates"),
                                             x.get("reboot_required"), x.get("ready"), x.get("job_id")] for k in others for x in others[k]]]).encode()).hexdigest()[:16]
    if request.headers.get("X-Requested-With") == "fetch":
        return {"signature": signature, "seen": seen_map(r["d"] for r in rows), "now": time.time()}
    rows = _enrich(rows, names)
    from . import monitoring, reservations
    held = reservations.owners()
    for r in rows:
        r["mon"] = monitoring.latest(r["d"])
        r["reserved_by"] = held.get(r["d"]["id"])
        r["lxc"] = lxc.get(r["d"]["id"])
        # Conteneur LXC arrêté : démarré par son nœud Proxmox. Le réveil d'un poste par le réseau est sur sa fiche.
        r["start"] = bool(r["lxc"] and r["lxc"]["startable"] and can("fleet.wake") and r["d"]["state"] == "active" and not is_online(r["d"]))
    from .auth import scope_summary
    limit = None if scope.whole() else scope_summary(db(), *scope.declared(db(), g.user["role"]))
    return render_template("fleet.html", device_groups=groups.listing("device", include_hosts=True), selected_group=selected_group, rows=rows,
                           scan_hours=SCAN_HOURS,
                           fleet_limit=limit, query=query, page=page, pages=pages, shown=shown, view=view, extras=extras,
                           counts=counts, systems=systems, total=total, state=state, system=system, dist_key=dist, dist_choice=dist_choice, fleet_scope=status_scope(),
                           signature=signature, families=FAMILIES, actions=ACTIONS, to_update=to_update, updating=updating,
                           to_update_devices=to_update_devices, devices_total=devices_total, managed=managed,
                           checkin=CHECKIN, online_minutes=ONLINE_SECONDS // 60, red_threshold=red_threshold(),
                           ha_rows=others["ha"], px_rows=others["px"], lxc_rows=others["lxc"], net_rows=others["nd"])


@app.route("/fleet/search.json")
@login_required
def fleet_search():
    """Postes du parc pour la palette de recherche (Ctrl+K) : nom, système et adresse, lien vers la fiche."""
    devices = []
    for d in db().execute("SELECT id, hostname, os_name, os_family, ip, addresses FROM devices "
                          "WHERE state != 'removed'" + scope.sql() + " ORDER BY hostname COLLATE NOCASE"):
        sub = " · ".join(p for p in (d["os_name"] or d["os_family"], main_address(d)) if p)
        devices.append({"title": d["hostname"] or _("Poste sans nom"),
                        "sub": sub, "href": url_for("fleet_device", dev_id=d["id"])})
    for x in _ha_fleet_rows():
        devices.append({"title": x["name"], "sub": " · ".join(p for p in ("Home Assistant", x["address"]) if p),
                        "href": url_for("homeassistant_host", host_id=x["id"])})
    for x in _px_fleet_rows():
        devices.append({"title": x["name"], "sub": " · ".join(p for p in ("Proxmox VE", x["address"]) if p),
                        "href": url_for("proxmox_system_host", host_id=x["id"])})
    return {"devices": devices}


@app.route("/fleet/settings")
@login_required
def fleet_settings():
    return render_template("fleet_settings.html", red_threshold=red_threshold(), status_scope=status_scope(), checkin=CHECKIN,
                           server_coverage=addresses.coverage(db()), enroll_key=enroll_key())


@app.route("/fleet/addresses", methods=["POST"])
@login_required
def fleet_server_address():
    """Annonce (ou retrait) d'une future adresse du serveur, transmise aux agents avant le changement."""
    conn = db()
    url = request.form.get("url", "")
    try:
        if request.form.get("action") == "forget":
            if addresses.forget(conn, url):
                audit("parc.adresse-retiree", url, commit=False)
                flash(_("%(url)s n'est plus annoncée aux agents.", url=url), "ok")
        else:
            url = addresses.announce(conn, url)
            audit("parc.adresse-annoncee", url, commit=False)
            flash(_("%(url)s annoncée : chaque agent la reçoit à son prochain contact (moins de %(v)s min). Changez l'adresse du serveur quand tous les postes sont prévenus.", url=url, v=CHECKIN // 60), "ok")
        conn.commit()
    except ValueError as e:
        flash(_('Adresse refusée : %(e)s.', e=e), "error")
    return back("fleet_settings")


@app.route("/fleet/threshold", methods=["POST"])
@login_required
def fleet_threshold():
    try:
        value = int(request.form.get("threshold", ""))
        if not 2 <= value <= 10000:
            raise ValueError
    except ValueError:
        flash(_('Le seuil rouge doit être compris entre 2 et 10000 mises à jour.'), "error")
        return back("fleet_settings")
    scope = request.form.get("scope", "all")
    if scope not in STATUS_SCOPES:
        scope = "all"
    set_setting("fleet_red_threshold", str(value))
    set_setting("fleet_status_scope", scope)
    audit("parc.seuil", f"rouge à partir de {value} mises à jour ({'système seul' if scope == 'system' else 'système et logiciels'})")
    flash(_('Pastille rouge à partir de %(value)s mises à jour du système.', value=value) if scope == "system"
          else _('Pastille rouge à partir de %(value)s mises à jour (système et logiciels).', value=value), "ok")
    return back("fleet_settings")


def _failures_view(dev):
    """Échecs des logiciels hors catalogue de ce poste, pour sa fiche : classe, serveur en cause, nouvel essai, installeur
    servi par loco."""
    if dev["os_family"] != "windows":
        return {}
    from . import software_failures
    now, out = _now(), {}
    for pid, row in software_failures.failures(db(), dev).items():
        view = dict(row)
        view["due"] = not row["retry_at"] or row["retry_at"] <= now
        view["served"] = (row["kind"] == "network" and version_key(dev["agent_version"]) >= software_failures.CACHE_AGENT
                          and software_failures.descriptor(pid, row["version"]) is not None)
        out[pid] = view
    return out


SCOPE_WORDS = {"all": "système et logiciels", "system": "système seulement", "": "comme le parc"}


@app.route("/fleet/<int:dev_id>/status-scope", methods=["POST"])
@login_required
def fleet_status_scope(dev_id):
    """Ce que veut dire « à jour » pour ce poste : comme ses groupes ou le parc (vide), système et logiciels, ou le
    système seul (serveur dont un logiciel bloqué ne doit pas faire croire que Windows Update est en retard)."""
    dev = _get(dev_id)
    scope = request.form.get("scope", "")
    if scope not in STATUS_SCOPES:
        scope = ""
    db().execute("UPDATE devices SET status_scope=? WHERE id=?", (scope, dev_id))
    audit("parc.pastille", f"{dev['hostname']} : {SCOPE_WORDS[scope]}", commit=False)
    db().commit()
    flash(_("Pastille de %(name)s : %(scope)s.", name=dev["label"] or dev["hostname"],
            scope={"all": _("système et logiciels"), "system": _("système seulement"), "": _("comme ses groupes ou le parc")}[scope]), "ok")
    return _back_to_origin(dev_id)


@app.route("/fleet/groups/<int:group_id>/status-scope", methods=["POST"])
@login_required
def fleet_group_status_scope(group_id):
    """Même réglage pour tous les postes d'un groupe (un poste réglé lui-même garde son réglage)."""
    from . import groups
    group = groups._group("device", group_id)
    scope = request.form.get("scope", "")
    if scope not in STATUS_SCOPES:
        scope = ""
    db().execute("UPDATE device_groups SET status_scope=? WHERE id=?", (scope, group_id))
    audit("parc.pastille", f"groupe {group['name']} : {SCOPE_WORDS[scope]}", commit=False)
    db().commit()
    flash(_("Pastille des postes du groupe %(name)s : %(scope)s.", name=group["name"],
            scope={"all": _("système et logiciels"), "system": _("système seulement"), "": _("comme le parc")}[scope]), "ok")
    return back("fleet_groups")


QUIET_EVERY = 300               # secondes : jauges et chiffres qui bougent sans cesse, relus au plus à ce rythme
LAZY_TABS = ("paquets", "logiciels")


def epoch(stamp):
    """« 2026-12-09 17:41:36 » (heure du serveur) -> secondes depuis 1970 ; None si illisible."""
    try:
        return datetime.datetime.fromisoformat(str(stamp)[:19]).timestamp()
    except (TypeError, ValueError):
        return None


@app.template_global()
def live_ago(stamp, pattern="%(seen)s", device=None):
    """« vu il y a 3 min » qui avance seul dans le navigateur (data-ago) au lieu de rester figé jusqu'à l'actualisation
    suivante. pattern : la phrase, avec %(seen)s à la place de la durée ; device : le poste, dont le relevé de la page
    apporte le dernier contact (seen_map) sans refaire la page."""
    from markupsafe import Markup, escape
    from .i18n import gettext
    pattern = gettext(pattern)                       # traduite ici : _() mettrait en forme « %(seen)s » tout de suite
    text = pattern.replace("%(seen)s", ago_text(stamp))
    at = epoch(stamp)
    if at is None:
        return escape(text)
    owner = Markup(' data-ago-dev="%s"') % device if device is not None else ""
    return Markup('<span data-ago="%d"%s data-ago-pattern="%s">%s</span>') % (int(at), owner, pattern, text)


def seen_map(devices):
    """{id : dernier contact en secondes} des postes d'une page, joint à sa signature : « vu il y a » suit chaque contact
    sans que la page soit refaite (la signature ne contient plus l'heure du dernier contact)."""
    out = {}
    for d in devices:
        at = epoch(d["last_seen"])
        if at is not None:
            out[str(d["id"])] = int(at)
    return out


def ago_text(stamp):
    """« à l'instant », « il y a 5 min », « il y a 3 h », sinon la date : plus parlant qu'un horodatage brut."""
    delta = _ago(stamp)
    if delta is None:
        return _("jamais")
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return _("à l'instant")
    if minutes < 60:
        return _("il y a %(n)s min", n=minutes)
    if minutes < 24 * 60:
        return _("il y a %(n)s h", n=minutes // 60)
    return _("le %(date)s", date=date_fr(stamp[:16]))


def _get(dev_id):
    """Poste du parc du compte courant (404 sinon : un poste hors parc n'existe pas pour lui)."""
    dev = db().execute("SELECT * FROM devices WHERE id=? AND state != 'removed'", (dev_id,)).fetchone()
    if dev is None or not scope.allows(dev["id"]):
        abort(404)
    return dev


@app.route("/fleet/<int:dev_id>/live")
@login_required
def fleet_device_live(dev_id):
    """Supervision en direct : la page signale qu'elle regarde (l'agent passe à un relevé toutes les 2 s) et reçoit
    les relevés arrivés depuis « since »."""
    from . import monitoring
    dev = _get(dev_id)
    conn = db()
    monitoring.watch(conn, dev["id"])
    conn.commit()
    try:
        since = float(request.args.get("since", 0))
    except ValueError:
        since = 0.0
    return ({"points": monitoring.live_points(conn, dev["id"], since), "interval": monitoring.LIVE_INTERVAL,
             "now": time.time()}, 200, {"Cache-Control": "no-store"})


@app.route("/fleet/<int:dev_id>")
@login_required
def fleet_device(dev_id):
    dev = _get(dev_id)
    from . import remote
    remote.watch(dev["id"])                  # fiche ouverte : l'agent se tient prêt, terminal et bureau s'ouvrent sans attente
    inv = inventory(dev)
    color, reason = status(dev)
    availability = presence(dev)
    history = db().execute("SELECT * FROM device_commands WHERE device_id=? ORDER BY id DESC LIMIT 30",
                           (dev_id,)).fetchall()
    waiting = pending(dev_id)
    busy = in_progress(dev, waiting)
    from . import proxmox_system, removal
    lxc = proxmox_system.lxc_links({dev_id}).get(dev_id) if dev["lxc_vmid"] else None
    signature = hashlib.sha256(json.dumps([int(time.time() // QUIET_EVERY), dev["last_scan"], availability["online"], busy,
                                           [(c["id"], c["state"]) for c in history], lxc]).encode()).hexdigest()[:16]
    if request.headers.get("X-Requested-With") == "fetch":
        return {"signature": signature, "seen": seen_map([dev]), "now": time.time()}
    apps = catalog_state(inv) if dev["os_family"] == "windows" else []
    from . import update_blocks
    updates = inv["updates"] = update_blocks.annotate(db(), dev, inv.get("updates") or [])
    inv["software"] = update_blocks.annotate_software(db(), dev, inv.get("software") or [])
    soft = software(dev)            # Windows : caractéristiques et matériel seulement (agents 2.191.0 et plus), ni paquets ni Flatpak
    pkg_updates = {u.get("name"): u.get("version") for u in updates if u.get("name")}
    pkgs = soft.get("packages") or []
    pkg_stats = {"total": len(pkgs), "manual": sum(1 for p in pkgs if p.get("manual")),
                 "outdated": sum(1 for p in pkgs if p.get("name") in pkg_updates)}
    boot = (soft.get("system") or {}).get("boot")
    try:
        boot_text = ago_text(datetime.datetime.fromtimestamp(boot).strftime("%Y-%m-%d %H:%M:%S")) if boot else ""
    except (OverflowError, OSError, ValueError):                              # horodatage de démarrage incohérent
        boot_text = ""
    summary = {"updates": dev["updates"], "security": dev["security_updates"], "blocked": dev["blocked_updates"],
               "apps": sum(1 for _, _, outdated in apps if outdated) + software_count(dev), "seen": ago_text(dev["last_seen"]),
               "scanned": ago_text(dev["last_scan"]), "enrolled": ago_text(dev["enrolled_at"])}
    from . import groups, schedules
    from . import monitoring
    mon = monitoring.view(db(), dev, request.args.get("periode", "24h"))
    android_view = adb_view = None
    if dev["os_family"] == "android" and features.enabled("android") and can("android.view"):
        from . import android_apps
        android_view = android_apps.device_view(dev)
    if dev["os_family"] == "android" and features.enabled("android") and features.enabled("remote") and can("remote.adb"):
        from . import adb
        adb_view = adb.view(dev)
    from . import reservations
    ipv = ipam.device_view(dev)
    # Onglets lourds (paquets d'un Linux, logiciels d'un Windows : des centaines de lignes) : envoyés à leur ouverture
    # seulement (zone « lazy-… » demandée par la page), sauf l'onglet ouvert d'emblée.
    asked = set(request.headers.get("X-Loco-Zones", "").split(","))
    lazy_tabs = {t for t in LAZY_TABS if "lazy-" + t not in asked} - ({"logiciels"} if dev["os_family"] == "android" else set())
    from . import relay
    relayed = relay.connected(dev["id"])
    next_contact = ""
    seen_at = epoch(dev["last_seen"])
    if availability["online"] and not relayed and seen_at and seen_at + CHECKIN > time.time():
        next_contact = time.strftime("%H:%M", time.localtime(seen_at + CHECKIN))
    from . import remote
    return render_template("fleet_device.html", software_aside=_aside_view(dev, inv), android_view=android_view, adb_view=adb_view, address=ipv["main"], ipv=ipv, mon=mon, lxc=lxc,
                           remote_channel=remote.channel(dev), inherited_scope=device_scope(dict(dev, status_scope="")),
                           soft_failures=_failures_view(dev), today=time.strftime("%Y-%m-%d"),
                           lazy_tabs=lazy_tabs, relayed=relayed, next_contact=next_contact,
                           reservation=reservations.view(dev), min_password=config.MIN_PASSWORD, device_groups=groups.listing("device"), memberships=groups.memberships("device", dev_id), dev=dev, inv=inv, color=color, reason=reason, history=history,
                           wake_offer=wake.offer(dev, wake.context()), net=wake.info(dev), wake_controls=wake.controls(dev),
                           remote_ready=version_key(dev["agent_version"]) >= (2, 4),
                           consent_ready=version_key(dev["agent_version"]) >= CONSENT_VERSION,
                           consent_version=".".join(map(str, CONSENT_VERSION)),
                           files_ready=version_key(dev["agent_version"]) >= (2, 23) and can("remote.files"),
                           events_ready=events_ready(dev), event_logs={k: str(v) for k, v in EVENT_LOGS.items()},
                           services_ready=services_ready(dev),
                           # Agents Linux (familles debian, rhel) et Windows : l'agent Android ne mesure pas l'espace disque.
                           disk_usage=version_key(dev["agent_version"]) >= (2, 186) and dev["os_family"] != "android",
                           gpu_offers=gpu_driver_offers(dev), gpu_busy=any(c["action"] == "gpu-driver" for c in waiting),
                           repairing=any(c["action"] == "software-repair" for c in waiting),
                           remove_pkg=can("fleet.remove") and version_key(dev["agent_version"]) >= (2, 187) and dev["os_family"] in ("debian", "rhel"),
                           removable=removal.capabilities(dev) if can("fleet.remove") else {}, removing=removal.in_progress(dev_id),
                           followups=removal.followups(dev, history) if can("fleet.remove") else [],
                           needs_confirmation=removal.needs_confirmation,
                           action_label=action_label, agent_outdated=agent_outdated(dev), server_version=config.VERSION,
                           held_for_agent=HELD_FOR_AGENT if agent_update_holding(dev) else (),
                           wazuh=_wazuh_panel(dev),
                           net_policy=net_policy_text(dev),
                           apps=apps, families=FAMILIES, actions=ACTIONS, signature=signature,
                           soft=soft, pkg_updates=pkg_updates, pkg_stats=pkg_stats, boot_text=boot_text,
                           needs_update=needs_update(dev), pending=waiting, updating=busy["updating"], rebooting=busy["rebooting"], scanning=busy["scanning"], summary=summary,
                           release=release_offer(dev), upgrading=busy["upgrading"], upgrade_ready=upgrade_ready(dev),
                           upgrading_name=next((json.loads(c["params"] or "{}").get("name", "") for c in waiting if c["action"] == "os-upgrade"), ""),
                           upgrade_blocked=dev["os_family"] != "windows" and bool(update_blocks.patterns_for(db(), dev)),
                           selectable=selectable(dev) and can("fleet.update") and dev["state"] == "active",
                           select_version=".".join(map(str, SELECT_UPDATES)),
                           label=status_label(dev, color), presence=availability,
                           planned=schedules.covering(db(), dev_id))


def _aside_view(dev, inv):
    """Logiciels que l'agent a mis de côté (agents 2.214.0 et plus) : identifiant, nom lisible, version installée et la
    raison, pour que la fiche du poste le dise au lieu de laisser le logiciel disparaître de la liste."""
    rows = [a for a in (inv.get("software_aside") or []) if isinstance(a, dict) and a.get("id")]
    if not rows or dev["os_family"] != "windows":
        return []
    from . import winget
    found = winget.names([a["id"] for a in rows])
    return sorted(({"id": a["id"], "name": found.get(a["id"], a["id"]), "version": a.get("version") or "",
                    "reason": a.get("reason") or ""} for a in rows), key=lambda a: a["name"].lower())


def _wazuh_panel(dev):
    from . import wazuh
    return wazuh.device_panel(dev)


@app.route("/fleet/<int:dev_id>/progress")
@login_required
def fleet_device_progress(dev_id):
    """Actions en attente ou en cours d'un poste et leur avancement, relus toutes les 2 s par sa fiche."""
    _get(dev_id)
    out = []
    for c in pending(dev_id):
        live = progress_view(c["progress"]) if c["state"] == "running" else None
        out.append({"id": c["id"], "state": c["state"], "label": live["label"] if live else "",
                    "percent": live["percent"] if live else 0, "app": live.get("app", "") if live else "",
                    "items": live.get("items", []) if live else [], "counts": live.get("counts") if live else None})
    return {"commands": out}, 200, {"Cache-Control": "no-store"}


@app.route("/fleet/updates")
@login_required
def fleet_updates():
    """Déroulé global des mises à jour du parc : en cours (avancement en direct), en attente, terminées."""
    require("fleet.view")
    active, finished = _activity_rows()
    signature = _activity_signature(active, finished)
    if request.headers.get("X-Requested-With") == "fetch":
        # Barres et listes réécrites en place ; la page ne se recharge que si l'ensemble change (signature).
        live = []
        for c in active:
            if c["state"] == "running":
                view = (progress_view(c["progress"]) if c["action"] in ("update", "os-upgrade") else None) or {}
                live.append({"id": c["id"], "percent": view.get("percent", 0), "label": view.get("label", ""),
                             "items": view.get("items", []), "counts": view.get("counts")})
        return {"signature": signature, "running": live}, 200, {"Cache-Control": "no-store"}
    return render_template("fleet_updates.html", signature=signature, finished_hours=ACTIVITY_FINISHED_HOURS,
                           **update_activity(active, finished))


def _back_to_origin(dev_id):
    """Depuis une liste (Mon parc, déroulé), y rester avec un message ; sinon aller à la fiche du poste."""
    dest = request.form.get("return", "")
    if dest:
        target = safe_next(dest)
        return {"redirect": target} if request.headers.get("X-Requested-With") == "fetch" else redirect(target)
    return back("fleet_device", dev_id=dev_id)


@app.route("/fleet/<int:dev_id>/action", methods=["POST"])
@login_required
def fleet_action(dev_id):
    dev = _get(dev_id)
    action = request.form.get("action", "")
    if action not in permissions.ACTION_PERMISSIONS:
        abort(400)
    require(permissions.ACTION_PERMISSIONS[action])
    if request.form.get("reboot") == "1":
        require("fleet.reboot")
    if action in ("forget", "uninstall") and dev["lxc_host"] is not None:
        from . import proxmox_system
        proxmox_system.forget_choice(db(), dev, g.user["username"])     # conteneur : loco ne réinstalle pas l'agent
    if action == "forget":
        db().execute("DELETE FROM devices WHERE id=?", (dev_id,))
        db().commit()
        audit("parc.oubli", dev["hostname"])
        flash(_("%(dev)s retiré de la liste (l'agent éventuel n'est plus accepté).", dev=dev['hostname']), "ok")
        return back("fleet")
    if action not in ACTIONS or action == "wake-relay" or dev["state"] != "active":
        abort(400)
    if action == "wake":
        from . import proxmox_system
        started, skipped, _others = proxmox_system.start_devices([dev])
        if started or skipped:            # conteneur LXC : démarré par son nœud Proxmox, pas réveillé par le réseau
            flash(_("Démarrage du conteneur %(dev)s lancé : son agent reprend contact dans la minute.", dev=dev["hostname"]) if started
                  else _("loco ne peut pas démarrer ce conteneur : son nœud Proxmox doit être relié par SSH, ou un démarrage est déjà en cours."),
                  "ok" if started else "error")
            audit("parc.wake", dev["hostname"] + (" (conteneur LXC)" if started else " (conteneur LXC non démarré)"))
            return _back_to_origin(dev_id)
        result = wake.wake([dev])
        _report_wake(result)
        audit("parc.wake", dev["hostname"] + (f" ({result['skipped'][0][1]})" if result["skipped"] else ""))
        return _back_to_origin(dev_id)
    if action == "agent-update":
        # L'agent se met à jour seul à son prochain contact ; cette demande le fait venir tout de suite et suit le résultat.
        if not agent_outdated(dev):
            flash(_("L'agent de %(dev)s est déjà à jour (%(v)s).", dev=dev["hostname"], v=dev["agent_version"]), "ok")
        elif queue(dev, action, {"from": dev["agent_version"]}):
            db().commit()
            audit("parc.agent-update", f"{dev['hostname']} : {dev['agent_version'] or '?'} → {config.VERSION}")
            flash(_("Mise à jour de l'agent demandée sur %(dev)s : il passe en %(v)s à son prochain contact.", dev=dev["hostname"], v=config.VERSION), "ok")
        else:
            flash(_('Action déjà en attente sur ce poste.'), "error")
        return _back_to_origin(dev_id)
    if action == "os-upgrade":
        return _queue_os_upgrade(dev)
    params = {}
    if action == "update":
        params["reboot"] = request.form.get("reboot") == "1"
        scope = request.form.get("scope", "")
        if scope == "selection":
            params["only"] = update_selection(dev, request.form)
        elif scope == "system":
            params = update_params(params["reboot"], True)
    from . import reservations
    if reservations.reboots(action, params) and not reservations.may_reboot(dev):
        row = reservations.get(dev_id)
        audit("parc.reservation.refus", f"{dev['hostname']} (réservé par {row['owner']}) : {action} sans mot de passe")
        flash(reservations.reboot_message(row), "error")
        return _back_to_origin(dev_id)
    if action == "install-app":
        slug = request.form.get("slug", "")
        if not config.SLUG_RE.match(slug) or dev["os_family"] != "windows" or not db().execute(
                "SELECT 1 FROM win_apps WHERE slug=? AND status='ready'", (slug,)).fetchone():
            abort(400)
        params["slug"] = slug
    if action == "gpu-driver":
        # Pilote NVIDIA (agents Windows 2.192.0 et plus) : version et adresse viennent du relevé de NVIDIA fait par le
        # serveur, jamais du formulaire ; seulement si la carte a un pilote plus ancien que le dernier publié.
        offer = next((o for o in gpu_driver_offers(dev) if o["name"] == request.form.get("gpu", "") and o["outdated"]), None)
        if offer is None:
            flash(_("Aucun pilote plus récent à installer pour cette carte : actualisez l'inventaire du poste."), "error")
            return _back_to_origin(dev_id)
        params.update(url=offer["latest"]["url"], version=offer["latest"]["version"], gpu=offer["name"],
                      label=f"{offer['name']} {offer['installed']} → {offer['latest']['version']}")
    if action == "software-repair":
        # Logiciel mis de côté par l'agent : « Réinstaller » (désinstallation puis pose de la nouvelle version) ou
        # « Réessayer ». L'identifiant vient de l'inventaire du poste, jamais du formulaire seul.
        pid = request.form.get("software", "").strip()
        aside = {str(a.get("id")): a for a in (inventory(dev).get("software_aside") or []) if isinstance(a, dict)}
        if dev["os_family"] != "windows" or pid not in aside:
            abort(400)
        params["software"] = [pid]
        params["mode"] = "retry" if request.form.get("mode") == "retry" else "reinstall"
        params["label"] = pid
    if action == "remove-package":
        # N'importe quel logiciel de l'inventaire (paquet, programme, application) : voir removal.py.
        from . import removal
        try:
            params = removal.request_params(dev, request.form)
        except removal.Refused as e:
            if e.malformed:
                abort(400)
            flash(str(e), "error")
            return _back_to_origin(dev_id)
        if removal.submit(dev, params):
            db().commit()
            audit("parc.remove-package", f"{dev['hostname']} : {params['label']}{' (avec ce qui en dépend)' if params.get('cascade') else ''}")
            flash(_("Désinstallation de %(name)s demandée sur %(dev)s.", name=params["label"], dev=dev["hostname"])
                  + (" " + _("Elle part au prochain contact de l'agent (moins de %(v)s min).", v=CHECKIN // 60)
                     if not (params["kind"] == "app" and removal.adb_ready(dev)) else ""), "ok")
        else:
            flash(_("Cette désinstallation est déjà en attente sur ce poste."), "error")
        return _back_to_origin(dev_id)
    # Déjà lancé sur ce poste (même demandé autrement : avec ou sans redémarrage, autre sélection) : pas de doublon.
    busy = in_progress(dev, pending(dev_id))
    if action == "update" and busy["updating"]:
        flash(_("Une mise à jour est déjà en cours sur %(dev)s.", dev=dev["hostname"]), "error")
        return _back_to_origin(dev_id)
    if action == "reboot" and busy["rebooting"]:
        flash(_("Le redémarrage de %(dev)s est déjà en cours.", dev=dev["hostname"]), "error")
        return _back_to_origin(dev_id)
    software = action == "update" and request.form.get("scope") == "software"
    if software and not app_updates(dev) and not software_open(dev):
        flash(_("Aucun logiciel à mettre à jour sur %(dev)s.", dev=dev["hostname"]), "ok")
        return _back_to_origin(dev_id)
    if queue_update(dev, params["reboot"], "software") if software else queue(dev, action, params):
        db().commit()
        detail = params.get("slug") or params.get("label") or ("système seulement" if params.get("system_only") else "logiciels seulement" if software else "")
        audit(f"parc.{action}", f"{dev['hostname']}{' : ' + detail if detail else ''}")
        flash(_('%(ACTIONS)s en attente sur %(dev)s : lancement au prochain contact (moins de %(v)s min).', ACTIONS=ACTIONS[action], dev=dev['hostname'], v=CHECKIN // 60), "ok")
    else:
        flash(_('Action déjà en attente sur ce poste.'), "error")
    return _back_to_origin(dev_id)


def _queue_os_upgrade(dev):
    """Passage du poste à la version majeure suivante, annoncée par son inventaire. Elle finit par un redémarrage."""
    require("fleet.reboot")
    offer = release_offer(dev)
    if not offer:
        abort(400)
    busy = in_progress(dev, pending(dev["id"]))
    if busy["updating"] or busy["rebooting"]:
        flash(_("Une mise à jour ou un redémarrage est déjà en cours sur %(dev)s : la mise à jour vers la nouvelle version se demande après.", dev=dev["hostname"]), "error")
        return _back_to_origin(dev["id"])
    params = {"reboot": True, "kind": offer["kind"], "version": offer["version"], "name": offer["name"],
              **({"id": offer["id"]} if offer.get("id") else {})}
    from . import reservations
    if not reservations.may_reboot(dev):
        row = reservations.get(dev["id"])
        audit("parc.reservation.refus", f"{dev['hostname']} (réservé par {row['owner']}) : os-upgrade sans mot de passe")
        flash(reservations.reboot_message(row), "error")
        return _back_to_origin(dev["id"])
    if queue(dev, "os-upgrade", params):
        db().commit()
        audit("parc.os-upgrade", f"{dev['hostname']} : {dev['os_name'] or '?'} → {offer['name']}")
        flash(_("Mise à jour vers %(name)s demandée sur %(dev)s : elle commence au prochain contact. Comptez de 20 minutes à plus d'une heure ; le poste redémarre à la fin.",
                name=offer["name"], dev=dev["hostname"]), "ok")
    else:
        flash(_('Action déjà en attente sur ce poste.'), "error")
    return _back_to_origin(dev["id"])


@app.route("/fleet/<int:dev_id>/rename", methods=["POST"])
@login_required
def fleet_rename(dev_id):
    dev = _get(dev_id)
    label = " ".join(request.form.get("label", "").split())[:80]     # un nom sur une ligne, espaces normalisés
    if label != dev["label"]:
        db().execute("UPDATE devices SET label=? WHERE id=?", (label, dev_id))
        db().commit()
        base = dev["hostname"] or dev["uid"][:8]
        audit("parc.renommage", f"{base} → {label}" if label else f"{base} : nom personnalisé retiré")
    flash(_("Nom personnalisé enregistré.") if label else _("Nom personnalisé retiré."), "ok")
    return _back_to_origin(dev_id)


@app.route("/fleet/<int:dev_id>/windows-update", methods=["POST"])
@login_required
def fleet_windows_update(dev_id):
    require("fleet.update")
    dev = _get(dev_id)
    if dev["os_family"] != "windows":
        abort(400)
    blocked = request.form.get("block") == "1"
    db().execute("UPDATE devices SET block_windows_update=? WHERE id=?", (1 if blocked else 0, dev_id))
    db().commit()
    audit("parc.windows-update", f"{dev['hostname']} : {'bloquées' if blocked else 'rendues à Windows'}")
    flash(_("Mises à jour Windows bloquées sur %(dev)s : appliqué au prochain contact (moins de %(v)s min).", dev=dev["hostname"], v=CHECKIN // 60)
          if blocked else _("Mises à jour Windows rendues à %(dev)s : appliqué au prochain contact.", dev=dev["hostname"]), "ok")
    return back("fleet_device", dev_id=dev_id, _anchor="maj")


@app.route("/fleet/<int:dev_id>/cancel/<int:cmd_id>", methods=["POST"])
@login_required
def fleet_cancel_command(dev_id, cmd_id):
    dev = _get(dev_id)
    cmd = db().execute("SELECT * FROM device_commands WHERE id=? AND device_id=?", (cmd_id, dev_id)).fetchone()
    if cmd is None or cmd["state"] != "queued":
        abort(404)                              # déjà transmise à l'agent ou terminée : plus annulable ici
    require(permissions.ACTION_PERMISSIONS.get(cmd["action"], "fleet.view"))
    db().execute("UPDATE device_commands SET state='cancelled', finished_at=?, output=? WHERE id=?",
                 (_now(), "Annulée avant transmission à l'agent.", cmd_id))
    if cmd["action"] == "uninstall":
        db().execute("UPDATE devices SET state='active' WHERE id=? AND state='removing'", (dev_id,))
    db().commit()
    audit(f"parc.{cmd['action']}.annulation", dev["hostname"])
    flash(_('Action planifiée annulée.'), "ok")
    return _back_to_origin(dev_id)


@app.route("/fleet/update-all", methods=["POST"])
@login_required
def fleet_update_all():
    apps = catalog()
    from . import groups
    group_id = request.form.get("group", "")
    member_ids = None
    if group_id:
        group_id = groups.identifiers([group_id])[0]
        group = groups._group("device", group_id)
        member_ids = {r[0] for r in db().execute("SELECT device_id FROM device_group_members WHERE group_id=?", (group_id,))}
    reboot = request.form.get("reboot") == "1"
    if reboot:
        require("fleet.reboot")
    # « Système seulement » : Windows Update, APT, DNF et Flatpak, sans les logiciels (catalogue de loco, winget) ; les
    # postes qui n'ont que des logiciels en retard ne sont pas concernés.
    system_only = request.form.get("system_only") == "1"
    wanted = (lambda r: r["d"]["updates"] > 0) if system_only else (lambda r: r["needs_update"])
    from . import reservations
    if request.form.get("mode") == "waves":
        from .deployments import start_update_rollout
        devices = [r["d"] for r in _rows(apps) if wanted(r) and r["d"]["state"] == "active" and not r["updating"]
                   and (member_ids is None or r["d"]["id"] in member_ids)]
        if not devices:
            flash(_("Aucun poste à mettre à jour."), "ok")
            return back("fleet", **({"group": group_id} if group_id else {}))
        try:
            deployment_id = start_update_rollout(db(), devices, request.form, reboot, group["name"] if group_id else "", system_only)
        except ValueError as e:
            db().rollback()
            flash(str(e), "error")
            return back("fleet", **({"group": group_id} if group_id else {}))
        db().commit()
        # Les vagues partent plus tard : un poste réservé par un autre compte n'y redémarre jamais (mot de passe ou non).
        _report_reserved(sum(1 for d in devices if not reservations.may_reboot(d, g.user["username"])) if reboot else 0)
        if member_ids is None:
            _extras_to_update(reboot=reboot)              # Home Assistant et Proxmox : avec la première vague
        return back("deployment_detail", deployment_id=deployment_id)
    count, kept = 0, 0
    blocked = reservations.blocked_ids() if reboot else set()
    for r in _rows(apps):
        if member_ids is not None and r["d"]["id"] not in member_ids:
            continue
        if wanted(r) and r["d"]["state"] == "active" and not r["updating"] and queue(r["d"], "update", update_params(reboot, system_only)):
            count += 1
            kept += r["d"]["id"] in blocked
    db().commit()
    _report_reserved(kept)
    if member_ids is None:
        count += _extras_to_update(reboot=reboot)
    audit("parc.tout-mettre-a-jour", f"{counted(count, 'poste')}{', système seulement' if system_only else ''}"
                                     f"{', avec redémarrage' if reboot else ''}{_kept_text(kept)}")
    flash((n_('Mise à jour demandée sur %(num)s poste.', 'Mise à jour demandée sur %(num)s postes.', count) if count else _('Aucun poste à mettre à jour.')), "ok")
    # S'il y a quelque chose à suivre, aller au déroulé des mises à jour ; sinon rester sur la liste.
    return back("fleet_updates") if count else back("fleet", **({"group": group_id} if group_id else {}))


@app.route("/fleet/groups/<int:group_id>/windows-update", methods=["POST"])
@login_required
def fleet_group_windows_update(group_id):
    """Gèle (ou rend) les mises à jour Windows sur tous les postes Windows d'un groupe, en une fois."""
    require("fleet.update")
    from . import groups
    group = groups._group("device", group_id)
    blocked = request.form.get("block") == "1"
    cur = db().execute("UPDATE devices SET block_windows_update=? WHERE os_family='windows' AND state!='removed' "
                       "AND id IN (SELECT device_id FROM device_group_members WHERE group_id=?)" + scope.sql(),
                       (1 if blocked else 0, group_id))
    db().commit()
    n = cur.rowcount
    audit("parc.windows-update-groupe", f"{group['name']} : {counted(n, 'poste')}, {'Windows Update bloqué' if blocked else 'Windows Update rendu'}")
    if not n:
        flash(_("Aucun poste Windows dans le groupe %(name)s.", name=group["name"]), "error")
    elif blocked:
        flash(n_("Mises à jour Windows bloquées sur %(num)s poste du groupe %(name)s : appliqué au prochain contact.", "Mises à jour Windows bloquées sur %(num)s postes du groupe %(name)s : appliqué au prochain contact.", n, name=group["name"]), "ok")
    else:
        flash(n_("Mises à jour Windows rendues à %(num)s poste du groupe %(name)s : appliqué au prochain contact.", "Mises à jour Windows rendues à %(num)s postes du groupe %(name)s : appliqué au prochain contact.", n, name=group["name"]), "ok")
    return back("fleet_groups", _anchor=f"group-{group_id}")


def _split_selection(raw_ids):
    """Sépare la sélection de Mon parc : ids de postes (entiers), d'instances Home Assistant (« ha-<id> ») et de serveurs
    Proxmox (« px-<id> »), et de conteneurs (« lxc-<hôte>-<vmid> »)."""
    devices, ha, px, lxc = set(), set(), set(), set()
    for i in raw_ids:
        text = str(i)
        if text.startswith("lxc-"):
            match = re.fullmatch(r"lxc-([0-9]{1,18})-([0-9]{3,9})", text)
            if match:
                lxc.add((int(match[1]), int(match[2])))
            continue
        target, text = (ha, text[3:]) if text.startswith("ha-") else (px, text[3:]) if text.startswith("px-") else (devices, text)
        try:
            target.add(int(text))
        except (ValueError, TypeError):
            pass
    return devices, ha, px, lxc


def _px_bulk(px_ids, what="update", reboot=False):
    """Mise à jour (« update », suivie si demandé d'un redémarrage s'il devient nécessaire), redémarrage (« reboot ») ou
    recherche des mises à jour (« check ») des serveurs Proxmox cochés, selon les droits du compte. Comme un poste, mais
    un hyperviseur s'arrête avec toutes ses machines : il attend d'abord la fin des mises à jour en cours sur les postes
    du parc (une heure au plus). Renvoie le nombre de tâches lancées."""
    needed = "proxmox.restart" if what == "reboot" else "proxmox.update"
    if not px_ids or not features.enabled("proxmox") or not can(needed):
        return 0
    from . import proxmox_system
    reboot = reboot and can("proxmox.restart")
    count = 0
    for hid in px_ids:
        try:
            count += bool(proxmox_system.update_host(hid, reboot) if what == "update" else proxmox_system.check_host(hid)
                          if what == "check" else proxmox_system.reboot_host(hid))
        except Exception:                                     # un serveur injoignable ne doit pas faire échouer le lot
            pass
    return count


def _ha_bulk(ha_ids, what):
    """Mises à jour disponibles (« update », avec une sauvegarde avant comme sur sa page) ou redémarrage du système
    (« reboot ») des instances Home Assistant cochées, selon les droits du compte. Renvoie le nombre de tâches lancées."""
    needed = "homeassistant.update" if what == "update" else "homeassistant.restart"
    if not ha_ids or not features.enabled("homeassistant") or not can(needed):
        return 0
    from . import homeassistant
    count = 0
    for hid in ha_ids:
        try:
            count += bool(homeassistant.update_host(hid) if what == "update" else homeassistant.reboot_host(hid))
        except Exception:                                     # une instance injoignable ne doit pas faire échouer le lot
            pass
    return count


def _extras_to_update(conn=None, reboot=False, user=None, allowed=None):
    """Home Assistant et Proxmox qui ont des mises à jour, mis à jour avec le parc (« Tout mettre à jour », planification
    du parc) : chacun selon son droit (allowed(droit), le compte courant par défaut). Renvoie le nombre de tâches lancées."""
    from . import homeassistant, proxmox_system
    allowed = allowed or can
    off, count = features.disabled(conn) if conn is not None else features.disabled(), 0
    if "homeassistant" not in off and allowed("homeassistant.update"):
        for hid in homeassistant.pending_updates(conn):
            try:
                count += bool(homeassistant.update_host(hid, conn=conn, user=user))
            except Exception:
                pass
    if "proxmox" not in off and allowed("proxmox.update"):
        for hid in proxmox_system.pending_updates(conn):
            try:
                count += bool(proxmox_system.update_host(hid, reboot and allowed("proxmox.restart"), conn=conn, user=user))
            except Exception:
                pass
    return count


@app.route("/fleet/update-selected", methods=["POST"])
@login_required
def fleet_update_selected():
    """Met à jour les postes cochés dans la liste (ids). Mêmes droits qu'une mise à jour de poste ; les instances Home
    Assistant cochées (« ha-<id> ») lancent leurs mises à jour disponibles, si le compte peut les gérer."""
    require("fleet.update")
    raw = request.form.getlist("ids")
    if not raw or len(raw) > 5000:
        abort(400)
    ids, ha_ids, px_ids, _lxc_ids = _split_selection(raw)     # conteneurs sans agent : rien à mettre à jour d'ici
    reboot = request.form.get("reboot") == "1"
    if reboot:
        require("fleet.reboot")
    # « system » : sans les logiciels ; « software » : les logiciels seuls (Windows).
    only = request.form.get("scope", "")
    if only not in ("", "system", "software"):
        abort(400)
    apps = catalog()
    rows = {r["d"]["id"]: r for r in _rows(apps) if r["d"]["id"] in ids}
    count, kept = 0, 0
    from . import reservations
    blocked = reservations.blocked_ids() if reboot else set()
    for dev_id in ids:
        r = rows.get(dev_id)
        if (r and r["d"]["state"] == "active" and not r["updating"] and (only != "system" or r["d"]["updates"])
                and queue_update(r["d"], reboot, only, apps)):
            count += 1
            kept += dev_id in blocked
    _report_reserved(kept)
    if only != "software":                                  # Home Assistant et Proxmox n'ont pas de « logiciels » à part
        count += _ha_bulk(ha_ids, "update") + _px_bulk(px_ids, "update", reboot)
    db().commit()
    if not count:
        flash(_("Aucun poste à mettre à jour."), "ok")
    audit("parc.mise-a-jour-selection", f"{counted(count, 'poste')}{', système seulement' if only == 'system' else ', logiciels seulement' if only == 'software' else ''}"
                                        f"{', avec redémarrage' if reboot else ''}{_kept_text(kept)}")
    return {"ok": True, "count": count}


@app.route("/fleet/scan-selected", methods=["POST"])
@login_required
def fleet_scan_selected():
    """Fait chercher tout de suite les mises à jour aux postes cochés (leur agent le fait de lui-même toutes les
    SCAN_HOURS heures et après chaque action) ; les serveurs Proxmox cochés relisent leurs dépôts. Les appareils Android
    et les postes retirés sont laissés et comptés."""
    require("fleet.scan")
    raw = request.form.getlist("ids")
    if not raw or len(raw) > 5000:
        abort(400)
    ids, _ha_ids, px_ids, _lxc_ids = _split_selection(raw)
    rows = {r["d"]["id"]: r for r in _rows() if r["d"]["id"] in ids}
    count = 0
    for dev_id in ids:
        r = rows.get(dev_id)
        if r and r["d"]["state"] == "active" and r["d"]["os_family"] != "android" and queue(r["d"], "scan", {}):
            count += 1
    count += _px_bulk(px_ids, "check")
    db().commit()
    total = len(ids) + len(px_ids)
    audit("parc.recherche-selection", f"{counted(count, 'poste')} sur {counted(total, 'sélectionné')}")
    if count:
        flash(n_("Recherche des mises à jour demandée sur %(num)s poste : faite à son prochain contact.",
                 "Recherche des mises à jour demandée sur %(num)s postes : faite au prochain contact de chacun.", count), "ok")
    if total > count:
        flash(n_("%(num)s poste laissé tel quel : recherche déjà demandée, appareil Android, poste retiré ou sans droit.",
                 "%(num)s postes laissés tels quels : recherche déjà demandée, appareils Android, postes retirés ou sans droit.",
                 total - count), "error")
    return {"ok": True, "count": count, "skipped": total - count}


@app.route("/fleet/reboot-selected", methods=["POST"])
@login_required
def fleet_reboot_selected():
    """Redémarre les postes cochés dans la liste. Mêmes droits qu'un redémarrage de poste ; ceux qui redémarrent déjà,
    qui changent de version du système, ou les appareils Android, sont laissés et comptés."""
    require("fleet.reboot")
    raw = request.form.getlist("ids")
    if not raw or len(raw) > 5000:
        abort(400)
    ids, ha_ids, px_ids, _lxc_ids = _split_selection(raw)
    rows = {r["d"]["id"]: r for r in _rows() if r["d"]["id"] in ids}
    count = 0
    from . import reservations
    blocked = reservations.blocked_ids()
    held = sum(1 for dev_id in ids if dev_id in blocked and dev_id in rows)
    for dev_id in ids:
        r = rows.get(dev_id)
        if (r and dev_id not in blocked and r["d"]["state"] == "active" and r["d"]["os_family"] != "android"
                and not r["rebooting"] and not r["upgrading"] and queue(r["d"], "reboot", {})):
            count += 1
    if held:
        flash(n_("%(num)s poste réservé par un autre compte n'est pas redémarré : son mot de passe se saisit sur sa fiche.",
                 "%(num)s postes réservés par d'autres comptes ne sont pas redémarrés : leur mot de passe se saisit sur leur fiche.",
                 held), "error")
    count += _ha_bulk(ha_ids, "reboot") + _px_bulk(px_ids, "reboot")
    db().commit()
    total = len(ids) + len(ha_ids) + len(px_ids)
    note = f" ; réservés par d'autres comptes : {held}" if held else ""
    audit("parc.redemarrage-selection", f"{counted(count, 'poste')} sur {counted(total, 'sélectionné')}{note}")
    if count:
        flash(n_("Redémarrage demandé sur %(num)s poste : il redémarre une minute après son prochain contact.",
                 "Redémarrage demandé sur %(num)s postes : chacun redémarre une minute après son prochain contact.", count), "ok")
    if total > count + held:                              # les postes réservés ont leur propre message
        flash(n_("%(num)s poste laissé tel quel : redémarrage déjà en cours, mise à jour de version en cours, appareil Android ou poste retiré.",
                 "%(num)s postes laissés tels quels : redémarrage déjà en cours, mise à jour de version en cours, appareils Android ou postes retirés.",
                 total - count - held), "error")
    if px_ids and can("proxmox.restart"):
        flash(_("Proxmox redémarre dès que les mises à jour en cours sur les postes du parc sont finies (une heure au plus), avec toutes ses machines."), "ok")
    return {"ok": True, "count": count, "skipped": total - count}


def _kept_text(kept):
    """Fin du message du journal : postes réservés par d'autres comptes, mis à jour sans redémarrer."""
    return f", dont {counted(kept, 'réservé')} sans redémarrage" if kept else ""


def _report_reserved(kept):
    """Mise à jour avec redémarrage : les postes réservés par d'autres comptes sont mis à jour sans redémarrer."""
    if kept:
        flash(n_("%(num)s poste réservé par un autre compte est mis à jour sans redémarrer : son redémarrage demande le mot de passe de sa réservation.",
                 "%(num)s postes réservés par d'autres comptes sont mis à jour sans redémarrer : leur redémarrage demande le mot de passe de leur réservation.",
                 kept), "error")


def _report_wake(result):
    for name in result["direct"]:
        flash(_("Réveil de %(dev)s envoyé : il devrait reprendre contact d'ici quelques minutes.", dev=name), "ok")
    for name, relay in result["relayed"]:
        flash(_("Réveil de %(dev)s confié à %(relay)s : envoyé à son prochain contact (moins de %(v)s min).", dev=name, relay=relay, v=CHECKIN // 60), "ok")
    for name, reason in result["skipped"]:
        flash(_("%(dev)s n'a pas été réveillé : %(reason)s", dev=name, reason=reason), "error")


@app.route("/fleet/<int:dev_id>/wake-policy", methods=["POST"])
@login_required
def fleet_wake_policy(dev_id):
    """Demande à l'agent d'activer le réveil sur ses cartes Ethernet, et de le maintenir ; ou de l'arrêter."""
    require("fleet.wake")
    dev = _get(dev_id)
    enabled = request.form.get("enabled") == "1"
    allowed = wake.controls(dev)
    if not (allowed["enable"] if enabled else allowed["disable"]):
        abort(400)
    wake.set_policy(db(), [dev_id], enabled)
    db().commit()
    audit("parc.wake-reglage", f"{dev['hostname']} : {'activé' if enabled else 'désactivé'}")
    flash(_("Réveil demandé sur %(dev)s : l'agent l'active à son prochain contact (moins de %(v)s min), puis le maintient. Il doit aussi être autorisé dans le BIOS du poste.", dev=dev["hostname"], v=CHECKIN // 60) if enabled
          else _("Réveil coupé sur %(dev)s à son prochain contact (moins de %(v)s min).", dev=dev["hostname"], v=CHECKIN // 60), "ok")
    return _back_to_origin(dev_id)


@app.route("/fleet/wake-policy-selected", methods=["POST"])
@login_required
def fleet_wake_policy_selected():
    """Active le réveil sur les postes sélectionnés dont l'agent en est capable ; les autres sont comptés."""
    require("fleet.wake")
    ids = _split_selection(request.form.getlist("ids"))[0]      # Home Assistant et Proxmox cochés : sans objet ici
    if not ids or len(ids) > 5000:
        abort(400)
    devices = [d for d in db().execute("SELECT * FROM devices WHERE state='active'" + scope.sql()).fetchall() if d["id"] in ids]
    chosen = [d["id"] for d in devices if wake.controls(d)["enable"]]
    wake.set_policy(db(), chosen, True)
    db().commit()
    audit("parc.wake-reglage", f"{counted(len(chosen), 'poste')} sur {counted(len(ids), 'sélectionné')} : activé")
    if chosen:
        flash(n_("Réveil demandé sur %(num)s poste : l'agent l'active à son prochain contact, puis le maintient. Il doit aussi être autorisé dans le BIOS.", "Réveil demandé sur %(num)s postes : les agents l'activent à leur prochain contact, puis le maintiennent. Il doit aussi être autorisé dans le BIOS.", len(chosen)), "ok")
    if len(ids) > len(chosen):
        flash(n_("%(num)s poste laissé tel quel : réveil déjà actif, carte Ethernet absente ou sans réveil, ou agent trop ancien.", "%(num)s postes laissés tels quels : réveil déjà actif, carte Ethernet absente ou sans réveil, ou agent trop ancien.", len(ids) - len(chosen)), "error")
    return {"ok": True, "count": len(chosen), "skipped": len(ids) - len(chosen)}


@app.route("/fleet/wake-selected", methods=["POST"])
@login_required
def fleet_wake_selected():
    """Réveille les postes sélectionnés ; ceux qui ne peuvent pas l'être sont comptés, sans bloquer les autres."""
    require("fleet.wake")
    ids = _split_selection(request.form.getlist("ids"))[0]      # Home Assistant et Proxmox cochés : sans objet ici
    if not ids or len(ids) > 5000:
        abort(400)
    devices = [d for d in db().execute("SELECT * FROM devices WHERE state='active'" + scope.sql()).fetchall() if d["id"] in ids]
    from . import proxmox_system
    started, kept, devices = proxmox_system.start_devices(devices)      # conteneurs LXC : démarrés par leur nœud
    result = wake.wake(devices)
    done = len(result["direct"]) + len(result["relayed"])
    skipped = len(result["skipped"]) + kept
    audit("parc.wake", f"{counted(done + started, 'poste')} sur {counted(len(ids), 'sélectionné')}")
    if done:
        flash(n_("Réveil envoyé à %(num)s poste : il devrait reprendre contact d'ici quelques minutes.", "Réveil envoyé à %(num)s postes : ils devraient reprendre contact d'ici quelques minutes.", done), "ok")
    if started:
        flash(n_("Démarrage lancé pour %(num)s conteneur LXC : son agent reprend contact dans la minute.", "Démarrage lancé pour %(num)s conteneurs LXC : leurs agents reprennent contact dans la minute.", started), "ok")
    if skipped:
        flash(n_("%(num)s poste n'a pas été réveillé : déjà allumé, ou pas branché en Ethernet sur un réseau joignable.", "%(num)s postes n'ont pas été réveillés : déjà allumés, ou pas branchés en Ethernet sur un réseau joignable.", skipped), "error")
    return {"ok": True, "count": done + started, "skipped": skipped}


@app.route("/fleet/key", methods=["POST"])
@login_required
def fleet_rotate_key():
    set_setting("enroll_key", secrets.token_urlsafe(18))
    audit("parc.cle", "nouvelle clé d'inscription")
    flash(_("Nouvelle clé d'inscription : les postes déjà inscrits ne sont pas concernés."), "ok")
    return redirect(url_for("fleet_settings"))


@app.route("/fleet/key/choose", methods=["POST"])
@login_required
def fleet_set_key():
    """Clé d'inscription choisie (12 à 64 lettres, chiffres, - ou _), plus simple à saisir sur un appareil Android."""
    key = request.form.get("key", "").strip()
    if not CUSTOM_KEY_RE.fullmatch(key) or GROUP_KEY_RE.fullmatch(key):
        flash(_("Clé refusée : 12 à 64 caractères, lettres sans accent, chiffres, tiret ou tiret bas (et pas la forme g<numéro>-… des clés de groupe)."), "error")
        return redirect(url_for("fleet_settings"))
    set_setting("enroll_key", key)
    audit("parc.cle", "clé d'inscription choisie")
    flash(_("Clé d'inscription enregistrée : les commandes de la page Enrôlement la reprennent ; les postes déjà inscrits ne sont pas concernés."), "ok")
    return redirect(url_for("fleet_settings"))
