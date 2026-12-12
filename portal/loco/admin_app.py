"""Application Android d'administration (android/client/admin) : le portail loco dans une application, en plus de
l'application web (PWA). L'APK de cette version (loco-admin-<version>.apk, joint à la release GitHub, voir
fleet.release_apk) est servi préconfiguré pour ce serveur : ses adresses (nom du portail, puis IP) et son autorité sont
gravées dans le bloc de signature de l'APK (voir apksign), sans re-signature. Ce tampon ne contient rien de secret —
l'autorité est publique, comme /agent/ca.pem — : les routes sont publiques, et l'application les interroge elle-même
pour proposer sa mise à jour quand loco change de version."""
import json
import re

from flask import Response, current_app, jsonify, request

from . import apksign, app, config, fleet

NAME = "loco-admin"
# Marque de l'application dans son User-Agent (« LocoAdmin/2.230.0 », voir MainActivity.AGENT_TOKEN).
AGENT_RE = re.compile(r"\bLocoAdmin/(\d{1,4}\.\d{1,4}\.\d{1,4})\b")


def stamp():
    """Réglages gravés dans l'APK : les adresses à essayer (quatre au plus) et le faisceau d'autorités de loco avec
    l'empreinte de la première ; vides si le certificat du serveur est reconnu publiquement (aucune autorité épinglée)."""
    from .addresses import enroll_servers
    pem = "\n".join(m.group(0) for m in fleet.PEM_CERT_RE.finditer(fleet._ca_pem()))
    return {"app": "admin", "servers": enroll_servers()[:4], "ca": fleet._ca_fingerprint() if pem else "",
            "pem": pem + "\n" if pem else ""}


def app_version():
    """Version de l'application quand la page est ouverte dedans, sinon None."""
    m = AGENT_RE.search(request.headers.get("User-Agent", ""))
    return m.group(1) if m else None


def _older(version):
    def parts(v):
        return tuple(int(x) for x in v.split("."))
    return parts(version) < parts(config.VERSION)


def panel():
    """Contenu du panneau « Application Android » de Mon compte."""
    in_app = app_version()
    path, _state = fleet.release_apk(NAME)
    if path is None and not in_app:
        fleet.prefetch_apk(NAME)        # récupérer l'APK de cette version en arrière-plan : il est là au rechargement
    info = {"in_app": in_app, "outdated": bool(in_app) and _older(in_app), "ready": path is not None,
            "version": config.VERSION}
    if not in_app:
        from . import totp
        fingerprint = fleet._ca_fingerprint()
        url = config.portal_url().rstrip("/") + "/app/android/loco-admin.apk"
        info.update(url=url, qr=totp.qr_svg(url, scale=4),
                    ca=":".join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2)).upper())
    return info


@app.route("/app/android/loco-admin.apk")
def admin_app_apk():
    """APK de l'application d'administration, préconfiguré pour ce serveur : installé puis ouvert, il affiche la page
    de connexion, sans adresse à saisir ni autorité à confirmer."""
    path, reason = fleet.release_apk(NAME, fetch=True)
    if path is None:
        current_app.logger.warning("APK de l'application d'administration %s indisponible : %s", config.VERSION, reason)
        return Response(f"loco-admin.apk {config.VERSION} indisponible : {reason}. Reessayez dans un instant.\n",
                        status=503, mimetype="text/plain", headers={"Retry-After": "30"})
    try:
        with open(path, "rb") as f:
            data = apksign.stamp(f.read(), json.dumps(stamp(), separators=(",", ":")).encode())
    except apksign.ApkError as e:
        current_app.logger.warning("APK de l'application d'administration non tamponnable (%s) : %s", config.VERSION, e)
        return Response(f"loco-admin.apk {config.VERSION} non preconfigurable : {e}.\n",
                        status=503, mimetype="text/plain", headers={"Retry-After": "30"})
    return Response(data, mimetype="application/vnd.android.package-archive",
                    headers={"Content-Disposition": "attachment; filename=loco-admin.apk", "Cache-Control": "no-store"})


@app.route("/app/android/version")
def admin_app_version():
    """Version de loco, que l'application compare à la sienne pour proposer sa mise à jour."""
    if app_version():
        fleet.prefetch_apk(NAME)        # une application va peut-être demander l'APK : le préparer
    response = jsonify(version=config.VERSION)
    response.headers["Cache-Control"] = "no-store"
    return response
