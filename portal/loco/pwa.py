"""Support PWA : manifeste d'application installable, service worker (cache de la coque + repli hors-ligne), page hors-ligne,
préchargement des pages au survol (Speculation Rules)."""
import fnmatch
import json

from flask import Response, g, render_template, request

from . import ASSET_V, app
from .i18n import _

MANIFEST = {
    "name": "loco",
    "short_name": "loco",
    "description": "Dépôt local : cache de mises à jour (Debian, Ubuntu, Red Hat, Windows, Flatpak) et déploiement du parc.",
    "lang": "fr",
    "id": "/",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "any",
    "background_color": "#070b14",
    "theme_color": "#0d1322",
    "icons": [
        {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/static/icons/icon-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}


@app.route("/manifest.webmanifest")
def web_manifest():
    return Response(json.dumps(MANIFEST), mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    resp = Response(render_template("sw.js", v=ASSET_V), mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"      # portée racine même si on voulait le servir ailleurs
    resp.headers["Cache-Control"] = "no-cache"         # laisse le navigateur détecter les mises à jour du worker
    return resp


@app.route("/offline")
def offline():
    return render_template("offline.html", title=_("Hors ligne"))


# --------------------------------------------------------------------------- préchargement au survol

# Une page du portail pointée un instant (lien d'une liste, du menu…) est demandée d'avance : elle s'ouvre aussitôt au
# clic. Jamais un téléchargement, un point d'entrée technique, ni une page qui change quelque chose en s'affichant ; le
# serveur refuse aussi ces adresses à un préchargement (refuse_prefetch), au cas où un navigateur les demanderait.
NO_PREFETCH = ["/logout*", "/login*", "/lang/*", "/set-language*", "/agent/*", "/static/*", "/api/*", "/live/*", "/mcp*",
               "/oauth/*", "/.well-known/*", "/fleet/session/*", "/fleet/*/adb/*", "/fleet/*/live", "/fleet/*/progress",
               "/ha/api/*", "/shares/*/files/*", "/system/backups/*", "/system/updates/operation/*", "/system/ha",
               "/win/i/*", "/log*", "/account*", "/accounts/directories/*", "/android/sources", "/fleet/scripts/*/run",
               "/windows-apps/winget", "/healthz", "/metrics", "/offline", "/*download*", "/*export*",
               "/*.sh", "/*.ps1", "/*.msi", "/*.apk", "/*.deb", "/*.rpm", "/*.pem", "/*.pac", "/*.csr", "/*.img",
               "/*.sources", "/*.flatpakrepo", "/*.json", "/*.webmanifest", "/*.js", "/*.zip", "/*.iso", "/*.exe"]
SPECULATION = {"prefetch": [{"source": "document", "eagerness": "moderate", "where": {"and": [
    {"href_matches": "/*"},
    {"selector_matches": "a[href]:not([download]):not([target]):not([data-no-prefetch])"},
    {"not": {"href_matches": NO_PREFETCH}},
]}}]}


def prefetching():
    """Requête de préchargement du navigateur (pas encore une visite)."""
    return "prefetch" in request.headers.get("Sec-Purpose", "") or "prefetch" in request.headers.get("Purpose", "")


@app.route("/speculation-rules.json")
def speculation_rules():
    resp = Response(json.dumps(SPECULATION), mimetype="application/speculationrules+json")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.before_request
def refuse_prefetch():
    if prefetching() and (request.method != "GET" or any(fnmatch.fnmatchcase(request.path, p) for p in NO_PREFETCH)):
        return Response(status=503)
    return None


@app.after_request
def offer_prefetch(resp):
    """Pages du portail vues par un compte connecté : le navigateur précharge leurs liens au survol."""
    if g.get("user") and resp.status_code == 200 and resp.mimetype == "text/html" and request.method == "GET" \
            and request.headers.get("X-Requested-With") is None:
        resp.headers.setdefault("Speculation-Rules", '"/speculation-rules.json"')
    return resp
