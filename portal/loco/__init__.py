"""loco : portail du dépôt local (paquets Linux, Windows Update, logiciels Windows)."""

import datetime
import hmac
import json
import logging
import os
import re
import secrets
import sys
import time

from flask import Flask, abort, g, get_flashed_messages, jsonify, request, session
from werkzeug.middleware.proxy_fix import ProxyFix

from . import config
from .i18n import _

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_secrets():
    try:
        with open(config.SECRETS_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


SECRETS = _load_secrets()

app = Flask(__name__, template_folder=os.path.join(ROOT, "templates"), static_folder=os.path.join(ROOT, "static"))
# nginx est le seul client de gunicorn : on lui fait confiance pour l'adresse du poste et le protocole.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.secret_key = SECRETS.get("secret_key") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_NAME="loco_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=os.environ.get("LOCO_SECURE_COOKIE", "1") == "1",
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(hours=config.SESSION_IDLE_HOURS),  # inactivité
    SESSION_REFRESH_EACH_REQUEST=True,
    MAX_CONTENT_LENGTH=None,
)

logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(levelname)s %(message)s")
app.logger.setLevel(logging.INFO)
if not SECRETS.get("secret_key"):
    # Sans clé enregistrée, celle-ci ne vaut que pour ce processus : toutes les sessions tombent à chaque redémarrage.
    app.logger.warning("clé de session absente de %s : clé provisoire, les sessions ne survivront pas au redémarrage",
                       config.SECRETS_PATH)

STATIC_FILES = ("style.css", "app.js", "theme.js", "remote.js", "remote-sizing.js", "relay-link.js", "permissions.js", "files.js", "reserve.js", "adb_unlock.js", "adb_screen.js", "pattern-pad.js", "passkeys.js", "logo.svg")
ASSET_V = str(int(max(os.path.getmtime(os.path.join(app.static_folder, f)) for f in STATIC_FILES)))

# Politique de contenu stricte : aucun script ni style en ligne.
# Aperçus du gestionnaire de fichiers : image, son, vidéo ou PDF lus depuis le portail ou composés par la page (blob:).
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
       "frame-src 'self' blob:; font-src 'self'; connect-src 'self'; manifest-src 'self'; worker-src 'self'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")

# Points d'entrée publics (postes clients, supervision) : ni session, ni jeton CSRF.
PUBLIC_ENDPOINTS = {"linux_setup", "linux_proxmox", "linux_repository_source", "windows_install_script", "flatpak_setup", "flatpak_repo_file", "rpm_setup",
                    "healthz", "metrics", "static",
                    # Agent des postes (loco-client) : authentifié par sa clé d'inscription puis son jeton.
                    "agent_enroll", "agent_checkin", "agent_result", "agent_linux_installer", "agent_windows_installer",
                    "agent_file", "agent_deb", "agent_rpm", "remote_agent", "agent_ca", "agent_android_apk", "agent_adb_pair", "agent_wazuh_package",
                    # QR code de la page Enrôlement : APK préconfiguré par un lien temporaire (voir fleet.agent_android_qr).
                    "agent_android_qr",
                    # Proxy automatique (PAC) de Windows Update : lu par Windows lui-même, sans session ni jeton.
                    "agent_wu_pac",
                    # Logo et fond de l'entreprise : affichés aussi sur la page de connexion (avant authentification).
                    "appearance_logo", "appearance_company",
                    # PWA : manifeste, service worker et page hors-ligne (publics, sans session ni CSRF).
                    "web_manifest", "service_worker", "offline", "speculation_rules",
                    # Application Android d'administration : APK préconfiguré (adresses et autorité, rien de secret) et
                    # version de loco, que l'application relève pour proposer sa mise à jour (voir admin_app).
                    "admin_app_apk", "admin_app_version",
                    # Serveur MCP : authentifié par son propre jeton (en-tête Authorization) ; connexion d'un client par
                    # OAuth (découverte, enregistrement, échange du code, révocation) — la page d'autorisation, elle, ne l'est pas.
                    "mcp_endpoint", "oauth_protected_resource", "oauth_authorization_server", "mcp_oauth_register",
                    # API REST : mêmes jetons que le serveur MCP (en-tête Authorization), description OpenAPI publique.
                    "api_v1",
                    "mcp_oauth_token", "mcp_oauth_revoke",
                    # Haute disponibilité : le serveur pair s'authentifie par l'en-tête X-Loco-HA.
                    "ha_join_api", "ha_state_api", "ha_bundle_api", "ha_db_api", "ha_manifest_api", "ha_file_api", "ha_leave_api",
                    # Journaux des postes relayés vers syslog : l'agent s'authentifie par son jeton.
                    "agent_logs"}


@app.before_request
def csrf_protect():
    if request.endpoint in PUBLIC_ENDPOINTS:
        return
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    if request.method == "POST":
        # Corps brut (fragment de téléversement) : le jeton vient de l'en-tête, qu'une autre origine ne peut pas poser.
        if request.mimetype == "application/octet-stream":
            token = request.headers.get("X-CSRF-Token", "")
        else:
            token = request.form.get("csrf", "")
        if not hmac.compare_digest(token, session["csrf"]):
            # Demande en arrière-plan : la raison part en JSON, pour que la page la montre au lieu d'un échec muet.
            if request.headers.get("X-Requested-With") == "fetch":
                return jsonify(error=_('Jeton CSRF invalide, rechargez la page.')), 400
            abort(400, _('Jeton CSRF invalide, rechargez la page.'))


# --------------------------------------------------------------------------- actualisation en place

ZONE_ATTR = re.compile(r'\bdata-refresh="([A-Za-z0-9_:.-]{1,80})"')
TAG_OPEN = re.compile(r"<([A-Za-z][A-Za-z0-9-]*)")


def extract_zones(html, wanted=None):
    """{nom : élément complet} des zones [data-refresh] d'une page HTML (la première de chaque nom), seulement celles
    de wanted si donné ; et la liste de toutes les zones de la page, dans l'ordre. Les zones ne contiennent ni
    script ni commentaire HTML : compter les balises ouvrantes et fermantes de même nom suffit à trouver leur fin."""
    zones, names = {}, []
    for m in ZONE_ATTR.finditer(html):
        name = m.group(1)
        names.append(name)
        if name in zones or (wanted is not None and name not in wanted):
            continue
        start = html.rfind("<", 0, m.start())
        tag = TAG_OPEN.match(html, start)
        if not tag:
            continue
        pattern = re.compile(r"<(/?)%s(?=[\s/>])" % re.escape(tag.group(1)), re.I)
        depth = 0
        for t in pattern.finditer(html, start):
            depth += -1 if t.group(1) else 1
            if depth == 0:
                end = html.find(">", t.end())
                if end >= 0:
                    zones[name] = html[start:end + 1]
                break
    return zones, names


POLL_SIGNATURE = re.compile(r'<[^<>]*\bdata-poll="[^"]*"[^<>]*>')


@app.after_request
def refresh_fragments(resp):
    """Actualisation en place (X-Requested-With: refresh) : seules les zones [data-refresh] de la page partent, en JSON,
    au lieu de toute la page (643 Ko pour la fiche d'un Linux à 1 800 paquets, analysés à chaque relevé). X-Loco-Zones
    limite aux zones nommées (onglets chargés à la demande laissés de côté)."""
    if request.headers.get("X-Requested-With") != "refresh" or resp.status_code != 200 or resp.mimetype != "text/html" \
            or resp.direct_passthrough:
        return resp
    html = resp.get_data(as_text=True)
    wanted = {n for n in request.headers.get("X-Loco-Zones", "").split(",") if n} or None
    zones, names = extract_zones(html, wanted)
    poll = POLL_SIGNATURE.search(html)
    signature = re.search(r'\bdata-signature="([^"]*)"', poll.group(0)) if poll else None
    resp.set_data(json.dumps({"zones": zones, "names": names, "signature": signature.group(1) if signature else None,
                              "now": time.time()}))
    resp.mimetype = "application/json"
    return resp


@app.after_request
def carry_messages(resp):
    """Action envoyée en arrière-plan par la page (X-Loco-Toasts: 1) : ses messages repartent dans la réponse JSON, pour
    s'afficher sans recharger la page (la page n'a plus à se recharger pour les montrer)."""
    if request.headers.get("X-Loco-Toasts") != "1" or resp.mimetype != "application/json" or resp.direct_passthrough:
        return resp
    data = resp.get_json(silent=True)
    if not isinstance(data, dict):
        return resp
    messages = get_flashed_messages(with_categories=True)
    if messages:
        data["messages"] = [[category, str(text)] for category, text in messages]
        resp.set_data(json.dumps(data))
    return resp


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.endpoint not in ("static",):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.context_processor
def inject_globals():
    user = g.get("user")
    return {
        "csrf": session.get("csrf", ""),
        "https_url": config.HTTPS_URL,
        "portal_url": config.portal_url(),
        "http_url": config.HTTP_URL,
        "client_url": config.HTTPS_URL,
        "host": config.HOST,
        "acng_port": config.ACNG_PORT,
        "asset_v": ASSET_V,
        "version": config.VERSION,
        "now_epoch": int(time.time()),          # heure du serveur : « vu il y a » calculé dans le navigateur (app.js)
        "app_states": {"ready": _("Prêt"), "pending": _("En attente"), "downloading": _("Téléchargement en cours"), "error": _("Erreur")},
        "current_user": user,
        "can": auth.can,
        "can_any": auth.can_any,
        "roles": auth.permissions.role_labels(_db.db()) if user else {},
        "flatpak_enabled": config.FLATPAK_ENABLED,
        "rpm_enabled": config.RPM_ENABLED,
        "container": config.CONTAINER,
        "windows": config.WINDOWS,
        "alpine": config.ALPINE,
        "apt_nginx": config.APT_NGINX,
        "appliance": config.APPLIANCE,
        "server_updates": config.SERVER_UPDATES,
        "ha_available": ha.available(),
        "fleet_updating": fleet.updating_count() if user and auth.can("fleet.view") else 0,
        "lang": i18n.locale(),
        "langs": i18n.LANGS,
        "js_i18n": i18n.js_catalog(),
        "appearance": appearance.for_user(user),
        "background_urls": appearance.background_urls(user),
        "has_bg": appearance.has_background(user),
        "custom_logo": appearance.logo_for(user),
        "company_logo": appearance.logo_info(),
        "appearance_free": appearance.free(user),
        "my_logo": appearance.has_user_logo(user),
        "my_avatar": appearance.user_avatar(user),
        "notes_dismissed": appearance.dismissed_notes(user),
        "appearance_default": appearance.default(),
        "appearance_login": appearance.login_look(),
        "appearance_policy": appearance.policy(),
        "brand": appearance.brand_info(),
        "company_bg": appearance.company_file() is not None,
        "appearance_catalog": {"themes": appearance.THEMES, "accents": appearance.ACCENTS,
                               "gradients": appearance.GRADIENTS, "wallpapers": appearance.WALLPAPERS,
                               "presets": appearance.PRESETS, "alpha_min": appearance.ALPHA_MIN},
    }


from . import util, i18n  # noqa: E402

app.jinja_env.filters["human"] = util.human
app.jinja_env.filters["date_fr"] = util.date_fr
# Traductions : {{ _("Texte") }}, {{ _("%(n)s postes", n=x) }}, {{ ngettext("…", "…", n) }} (valeurs échappées).
app.jinja_env.add_extension("jinja2.ext.i18n")
app.jinja_env.install_gettext_callables(i18n.gettext, i18n.ngettext, newstyle=True)
# Valeur enregistrée (libellé de profil intégré…) : {{ valeur|tr }} traduit sans mise en forme.
app.jinja_env.filters["tr"] = i18n.gettext
# Scripts servis aux postes : messages dans les deux langues, choisis sur le poste (voir i18n.sh_t / ps_t).
app.jinja_env.globals.update(sh_t=i18n.sh_t, ps_t=i18n.ps_t)

from . import db as _db  # noqa: E402

app.teardown_appcontext(_db.close_db)

# Les modules déclarent leurs routes sur `app` (structure « grande application » de Flask).
from . import auth, dashboard, linux, wupdate, winapps, flatpak, rpmrepo, clients, system, appliance, fleet, winget, remote, directories, authentik_setup, groups, deployments, features, scripts, enrollment, schedules, alerts, offsite, servershell, caches, appearance, pwa, oidc, mcp, mcp_remote, mcp_oauth, mcp_install, ha, logforward, update_blocks, android_apps, adb, passkeys, homeassistant, wazuh, proxmox, proxmox_system, network, backups, api, samba, sharefiles, reservations, unlock_codes, ipam, tailscale, removal, admin_app  # noqa: E402

ROUTE_MODULES = (auth, dashboard, linux, wupdate, winapps, flatpak, rpmrepo, clients, system, appliance, fleet, winget, remote,
                 directories, authentik_setup, groups, deployments, features, scripts, enrollment, schedules, alerts, offsite, servershell, caches, appearance, pwa, oidc, mcp,
                 mcp_remote, mcp_oauth, mcp_install, ha, logforward, update_blocks, android_apps, adb, passkeys, homeassistant, wazuh,
                 proxmox, proxmox_system, network, backups, api, samba, sharefiles, reservations, unlock_codes, ipam,
                 tailscale, removal, admin_app)


def startup():
    """Migrations, reprise du compte historique, nettoyage des fichiers temporaires."""
    _db.migrate()
    with _db.transaction() as conn:
        auth.bootstrap_admin(conn, SECRETS)
        auth.purge_audit(conn)      # rotation du journal (aussi au plus une fois par heure ensuite)
    util.cleanup_temp_files()
