"""Configuration lue dans l'environnement (unité systemd ou supervisord, générés par install.sh)."""

import os
import re

VERSION = "2.218.0"

DATA = os.environ.get("LOCO_DATA", "/srv/loco")
STATE = os.environ.get("LOCO_STATE", "/var/lib/loco")
ETC = os.environ.get("LOCO_ETC", "/etc/loco")
HOST = os.environ.get("LOCO_HOST", "localhost")
ACNG_PORT = os.environ.get("LOCO_ACNG_PORT", "3142")
WU_PROXY_PORT = os.environ.get("LOCO_WU_PROXY_PORT", "3128")
# Relais à connexions persistantes des sessions distantes (loco/relay.py) : port local que nginx sert sous /agent/relay
# et /fleet/session/<id>/ws. 0 : relais coupé, tout passe par allers-retours HTTPS.
RELAY_PORT = int(os.environ.get("LOCO_RELAY_PORT", "8090") or 0)
# Proxy-cache Windows Update (Squid) réellement installé : posé par install.sh avec le cache WU, absent sous Windows.
WU_PROXY = os.environ.get("LOCO_WU_PROXY", "0") == "1"
# Image Docker : supervisord à la place de systemd (voir docker/).
CONTAINER = os.environ.get("LOCO_RUNTIME") == "container"
# Serveur Windows natif : service Windows, nginx et waitress (voir windows/).
WINDOWS = os.name == "nt" or os.environ.get("LOCO_RUNTIME") == "windows"
# Appliance Alpine (ISO) : OpenRC lance supervisord ; mises à jour et configuration depuis le portail.
ALPINE = os.environ.get("LOCO_RUNTIME") == "alpine"
APPLIANCE = ALPINE
# Serveur Linux installé par install.sh (systemd ou OpenRC) : l'agent root loco-agent met le système à jour depuis
# le portail. L'image Docker se met à jour par l'image, le serveur Windows par Windows Update.
SERVER_UPDATES = not CONTAINER and not WINDOWS
# Cache APT servi par nginx (pas d'apt-cacher-ng) : Windows et Alpine.
APT_NGINX = WINDOWS or ALPINE
GPG = os.environ.get("LOCO_GPG", "gpg")

# Adresse HTTPS des agents et de l'enrôlement (postes qui font confiance à l'autorité locale). Celle des navigateurs : portal_url().
HTTPS_URL = os.environ.get("LOCO_ADMIN_URL", "https://localhost:8443").rstrip("/")
_portal = {"stamp": None, "url": ""}


def portal_url():
    """Adresse du portail pour les navigateurs (retour du SSO, liens affichés). PORTAL_URL de loco.conf, relu quand le
    fichier change : la changer ne demande ni réinstallation ni redémarrage. Par défaut, l'adresse des agents."""
    path = os.path.join(ETC, "loco.conf")
    try:
        status = os.stat(path)
        stamp = (status.st_mtime_ns, status.st_size, status.st_ino)
    except OSError:
        stamp = None
    if stamp != _portal["stamp"]:
        found = None
        try:
            with open(path, encoding="utf-8") as f:
                found = re.search(r'^PORTAL_URL="?(https://[A-Za-z0-9.\[\]:-]+)/?"?$', f.read(), re.M)
        except (OSError, ValueError):
            pass
        _portal.update(stamp=stamp, url=found.group(1) if found else "")
    return _portal["url"] or os.environ.get("LOCO_PORTAL_URL", "").rstrip("/") or HTTPS_URL


# Adresse HTTP des postes clients ; vide si le HTTP est désactivé (--no-http).
HTTP_URL = os.environ.get("LOCO_PUBLIC_URL", "").rstrip("/")

TLS_DIR = os.environ.get("LOCO_TLS_DIR", os.path.join(ETC, "tls"))
SECRETS_PATH = os.environ.get("LOCO_SECRETS", os.path.join(ETC, "portal.secret"))
WU_LOG = os.environ.get("LOCO_WU_LOG", "/var/log/nginx/loco-wu.log")
GNUPGHOME = os.environ.get("LOCO_GNUPGHOME", os.path.join(STATE, "gnupg"))
BACKUP_DIR = os.environ.get("LOCO_BACKUP_DIR", "/var/backups/loco")

APT_DIR = os.path.join(DATA, "apt")
POOL_DIR = os.path.join(APT_DIR, "pool")
APT_REPOSITORIES_DIR = os.path.join(APT_DIR, "repositories")
APT_SUITE_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
APT_DISTRIBUTIONS = {"debian": "Debian", "ubuntu": "Ubuntu"}
# Dépôts Debian/Ubuntu créés d'office (comme el8/el9/el10 côté Red Hat) : (distribution, nom de code, version affichée).
APT_DEFAULT_REPOSITORIES = (("debian", "bookworm", "12"), ("debian", "trixie", "13"),
                            ("ubuntu", "jammy", "22.04"), ("ubuntu", "noble", "24.04"))
WIN_DIR = os.path.join(DATA, "win")
TMP_DIR = os.path.join(DATA, ".tmp")
# Journal des versions, livré à la racine de l'installation (/opt/loco) à côté de portal/, consultable depuis le portail.
CHANGELOG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "CHANGELOG.md")
DB_PATH = os.path.join(STATE, "portal.db")
STATS_PATH = os.path.join(STATE, "stats.json")
WU_DOMAINS_PATH = os.path.join(STATE, "wu-domains.txt")
NGINX_MAP_DIR = os.path.join(STATE, "nginx")
FLATPAK_ENABLED = os.environ.get("LOCO_FLATPAK", "1") == "1"
# Dépôt Flatpak local : ostree n'existe pas sous Windows ; le cache Flathub y fonctionne.
FLATPAK_LOCAL = FLATPAK_ENABLED and not WINDOWS
FLATPAK_REPO = os.path.join(DATA, "flatpak", "repo")
FLATHUB_URL = "https://dl.flathub.org/repo/"

# Famille Red Hat (RHEL, Rocky Linux, AlmaLinux…) : dépôts RPM locaux par version majeure (el8, el9…)
# et cache des miroirs officiels. RHEL lui-même exige un abonnement : ses dépôts ne passent pas par le cache.
RPM_ENABLED = os.environ.get("LOCO_RPM", "1") == "1"
RPM_DIR = os.path.join(DATA, "rpm")
RPM_REPOSITORY_RE = re.compile(r"^el([1-9][0-9]?)$")
RPM_DEFAULT_REPOSITORIES = ("el8", "el9", "el10")
RPM_UPSTREAMS = {
    "rocky": ("Rocky Linux", "https://dl.rockylinux.org/pub/rocky/"),
    "almalinux": ("AlmaLinux", "https://repo.almalinux.org/almalinux/"),
    "epel": ("EPEL", "https://dl.fedoraproject.org/pub/epel/"),
}

# Domaines redirigés vers le cache. Les deux adresses de test de connexion de Windows en font partie : un poste
# qui ne peut pas les joindre se croit hors ligne, et Windows Update renonce alors sans même sortir sur le réseau.
DEFAULT_WU_DOMAINS = ["windowsupdate.com", "dl.delivery.mp.microsoft.com",
                      "www.msftconnecttest.com", "www.msftncsi.com"]
# Ajoutés à la liste déjà en place lors d'une mise à jour (une seule fois, réglage « wu_domains_filled »).
WU_DOMAINS_TO_ADD = ["www.msftconnecttest.com", "www.msftncsi.com"]
# Dossier des morceaux de configuration de squid écrits par le portail (destinations relayées).
SQUID_DIR = os.path.join(STATE, "squid")
# Portée du proxy poussé aux postes : « wu » (seul Windows Update est relayé, par défaut), « all » (tout le trafic,
# comme avant la 2.212.0) ou « off » (aucun proxy sur les postes).
WU_PROXY_MODES = ("wu", "all", "off")
# Services dont Windows Update a besoin EN PLUS des domaines du cache : recherche des mises à jour, distribution,
# révocation des certificats. Relayés par le proxy, jamais mis en cache (HTTPS, ou contenu non immuable).
# Liste fermée : ce qui n'est pas là passe en direct du poste (ou reçoit un refus du proxy, en mode « wu »).
# Un poste qui passe par le proxy n'a plus d'autre chemin : ce qui n'est pas relayé ne part pas en direct. Tout ce
# dont Windows a besoin pour se mettre à jour doit donc être ici, y compris ce qui lui sert à savoir s'il est en ligne.
WU_PROXY_SERVICES = [
    "update.microsoft.com",             # sls, fe2cr, fe3cr : quelles mises à jour installer
    "delivery.mp.microsoft.com",        # contenu des mises à jour (aussi dans le cache)
    "do.dsp.mp.microsoft.com",          # Delivery Optimization : choix des sources
    "tsfe.trafficshaping.dsp.mp.microsoft.com",   # Delivery Optimization : fenêtres de téléchargement
    "download.microsoft.com",           # fichiers servis hors CDN Windows Update (Defender, redistribuables)
    "emdl.ws.microsoft.com",            # téléchargements de Windows Update servis par ce domaine
    "go.microsoft.com",                 # redirections officielles vers les fichiers ci-dessus
    "settings-win.data.microsoft.com",  # réglages en ligne que le client Windows Update consulte
    "msftconnecttest.com",              # test de connexion de Windows : sans lui, le poste se croit hors ligne
    "msftncsi.com",                     # même test, ancienne adresse
    "www.microsoft.com",                # point d'entrée officiel de certains téléchargements (Defender)
    # Révocation des certificats : une vérification qui n'aboutit pas fait traîner ou échouer une installation
    # signée. Ce sont des noms frères, pas des sous-domaines : chacun doit être listé.
    "crl.microsoft.com", "crl2.microsoft.com", "crl3.microsoft.com", "crl4.microsoft.com",
    "oneocsp.microsoft.com", "ocsp.msocsp.com",
    "ocsp.digicert.com", "crl3.digicert.com", "crl4.digicert.com",
]

# Arguments silencieux proposés par défaut selon le type de fichier.
DEFAULT_ARGS = {"msi": "/qn /norestart", "msu": "/quiet /norestart", "exe": "", "ps1": "", "file": ""}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")
FLATPAK_REF_RE = re.compile(r"^(app|runtime)/[A-Za-z0-9_][A-Za-z0-9_.-]{2,254}/[a-z0-9_]{1,16}/[A-Za-z0-9_.-]{1,64}$")
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
USER_AGENT = f"loco/{VERSION}"

# Comptes et sessions
MIN_PASSWORD = 12
SESSION_IDLE_HOURS = 8
SESSION_MAX_HOURS = 7 * 24      # durée maximale d'une session, même utilisée sans arrêt
LOGIN_WINDOW = 15 * 60          # fenêtre d'observation des échecs (s)
LOGIN_MAX_PER_USER = 5          # échecs avant blocage temporaire du compte
LOGIN_MAX_PER_IP = 20           # échecs avant blocage temporaire de l'adresse
