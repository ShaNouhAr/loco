"""Tailscale (facultatif) : le tailnet lu par l'API de Tailscale, en lecture seule.

Relié par un client OAuth (recommandé : son accès ne périme pas, loco obtient un jeton d'une heure à chaque besoin)
ou par une clé d'API (90 jours au plus), loco relit les appareils du tailnet toutes les 5 minutes : adresses
Tailscale (100.x et fd7a:115c:a1e0::), nom MagicDNS, connexion au serveur de coordination, version du client et
mise à jour disponible, expiration de la clé, routes de sous-réseau annoncées et approuvées, nœud de sortie. Chaque
appareil est rapproché du poste du parc qui déclare la même adresse (ou porte le même nom), ce qui permet aussi de dire
qu'un poste joint loco par un routeur de sous-réseau Tailscale. Rien n'est modifié dans le tailnet.
"""
import datetime
import hashlib
import ipaddress
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from flask import flash, redirect, render_template, request, url_for

from . import app, features
from .auth import audit, can, login_required
from .db import connect, db, lease
from .i18n import _
from .util import sealer

SETTING = "tailscale_config"
STATE = "tailscale_state"
API = "https://api.tailscale.com"
POLL = 300                       # secondes entre deux lectures du tailnet
EXPIRY_WARN_DAYS = 14
MASK = "••••••••"
MODES = ("oauth", "token")
CLIENT_RE = re.compile(r"[A-Za-z0-9_-]{4,128}")
TAILNET_RE = re.compile(r"-|[A-Za-z0-9._@+-]{1,200}")
SECRET_RE = re.compile(r"tskey-[A-Za-z0-9_-]{8,200}")
MAX_NODES = 2000

_seal, _open = sealer(b"loco-tailscale-v1")
_token = {"key": "", "value": "", "until": 0.0}
_sync_lock = threading.Lock()


class TailscaleError(Exception):
    pass


# --------------------------------------------------------------------------- réglages

def load(conn=None):
    cfg = {"mode": "oauth", "client_id": "", "secret": "", "tailnet": "-"}
    row = (conn or db()).execute("SELECT value FROM settings WHERE key=?", (SETTING,)).fetchone()
    if row:
        try:
            stored = json.loads(row[0])
        except (TypeError, ValueError):
            stored = {}
        cfg.update({k: str(v) for k, v in stored.items() if k in cfg})
        cfg["secret"] = _open(cfg["secret"])
    return cfg


def _save(conn, cfg):
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (SETTING, json.dumps(dict(cfg, secret=_seal(cfg["secret"])))))


def configured(cfg=None):
    cfg = cfg or load()
    return bool(cfg["secret"] and (cfg["mode"] == "token" or cfg["client_id"]))


def state(conn=None):
    """Dernière lecture du tailnet : {"at", "devices", "error", "error_at"}."""
    row = (conn or db()).execute("SELECT value FROM settings WHERE key=?", (STATE,)).fetchone()
    try:
        found = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        found = {}
    found = found if isinstance(found, dict) else {}
    found.setdefault("devices", [])
    return found


def _store(conn, **values):
    current = state(conn)
    current.update(values)
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (STATE, json.dumps(current, ensure_ascii=False)))


def nodes(conn=None):
    """Appareils du tailnet (dernière lecture), vide si l'intégration n'est pas reliée."""
    return state(conn).get("devices") or []


# --------------------------------------------------------------------------- API de Tailscale

def _call(url, data=None, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=dict(headers or {}, **{"Accept": "application/json",
                                                                                 "User-Agent": "loco"}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(8 * 1024 * 1024).decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            message = json.loads(e.read(65536).decode("utf-8", "replace")).get("message") or ""
        except (ValueError, AttributeError, OSError):
            message = ""
        if e.code in (401, 403):
            raise TailscaleError(_("Tailscale refuse l'accès (HTTP %(code)s) : vérifiez le client OAuth ou la clé, et ses droits de lecture des appareils.%(m)s",
                                   code=e.code, m=(" " + message[:200]) if message else "")) from None
        if e.code == 404:
            raise TailscaleError(_("Tailnet introuvable (HTTP 404) : laissez « - » pour celui de l'accès, ou vérifiez son nom.")) from None
        raise TailscaleError(_("Erreur de l'API Tailscale (HTTP %(code)s)%(m)s", code=e.code, m=(" : " + message[:200]) if message else "")) from None
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        reason = getattr(e, "reason", e)
        raise TailscaleError(_("API Tailscale injoignable depuis ce serveur : %(e)s", e=str(reason)[:200])) from None
    except ValueError:
        raise TailscaleError(_("Réponse illisible de l'API Tailscale.")) from None


def _access_token(cfg):
    if cfg["mode"] == "token":
        return cfg["secret"]
    key = hashlib.sha256(f"{cfg['client_id']}:{cfg['secret']}".encode()).hexdigest()
    if _token["key"] == key and time.time() < _token["until"]:
        return _token["value"]
    body = urllib.parse.urlencode({"client_id": cfg["client_id"], "client_secret": cfg["secret"],
                                   "grant_type": "client_credentials"}).encode()
    answer = _call(f"{API}/api/v2/oauth/token", data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    value = str(answer.get("access_token") or "")
    if not value:
        raise TailscaleError(_("Tailscale n'a pas donné de jeton d'accès pour ce client OAuth."))
    try:
        lifetime = max(60, int(answer.get("expires_in") or 3600))
    except (TypeError, ValueError):
        lifetime = 3600
    _token.update(key=key, value=value, until=time.time() + lifetime - 120)
    return value


def fetch(cfg):
    """Appareils du tailnet, normalisés. TailscaleError si l'API refuse ou ne répond pas."""
    token = _access_token(cfg)
    tailnet = urllib.parse.quote(cfg["tailnet"] or "-", safe="")
    answer = _call(f"{API}/api/v2/tailnet/{tailnet}/devices?fields=all", headers={"Authorization": f"Bearer {token}"})
    raw = answer.get("devices") if isinstance(answer, dict) else None
    if not isinstance(raw, list):
        raise TailscaleError(_("Réponse inattendue de l'API Tailscale (liste des appareils absente)."))
    return [normalize(d) for d in raw[:MAX_NODES] if isinstance(d, dict)]


def _epoch(value):
    if not isinstance(value, str) or not value or value.startswith("0001-"):
        return 0
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0


def _strings(value, limit=64, size=100):
    return [str(v)[:size] for v in value[:limit]] if isinstance(value, list) else []


def _endpoint_ip(value):
    """« 192.168.42.215:41641 » ou « [2a01::5]:41641 » -> l'adresse."""
    host = value.rsplit(":", 1)[0].strip("[]") if ":" in value else value
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return ""


def normalize(d):
    connectivity = d.get("clientConnectivity") if isinstance(d.get("clientConnectivity"), dict) else {}
    endpoints = _strings(connectivity.get("endpoints"), 32, 60)
    distro = d.get("distro") if isinstance(d.get("distro"), dict) else {}
    addresses = []
    for value in _strings(d.get("addresses"), 8, 45):
        try:
            addresses.append(str(ipaddress.ip_address(value)))
        except ValueError:
            continue
    version = str(d.get("clientVersion") or "")[:60]
    return {
        "id": str(d.get("nodeId") or d.get("id") or "")[:40],
        "name": str(d.get("name") or "").rstrip(".")[:200],
        "host": str(d.get("hostname") or "")[:100],
        "addresses": addresses,
        "os": str(d.get("os") or "")[:40],
        "distro": " ".join(str(distro.get(k) or "") for k in ("name", "version")).strip()[:60],
        "version": version.lstrip("v").split("-")[0],
        "version_full": version,
        "outdated": d.get("updateAvailable") is True,
        "online": d.get("connectedToControl") is True,
        "last_seen": _epoch(d.get("lastSeen")),
        "created": _epoch(d.get("created")),
        "expires": 0 if d.get("keyExpiryDisabled") is True else _epoch(d.get("expires")),
        "key_expiry_disabled": d.get("keyExpiryDisabled") is True,
        "authorized": d.get("authorized") is not False,
        "external": d.get("isExternal") is True,
        "ephemeral": d.get("isEphemeral") is True,
        "tags": _strings(d.get("tags"), 16, 80),
        "advertised": _strings(d.get("advertisedRoutes"), 64, 50),
        "enabled": _strings(d.get("enabledRoutes"), 64, 50),
        "endpoints": endpoints,
        "endpoint_ips": sorted({ip for ip in (_endpoint_ip(e) for e in endpoints) if ip}),
        "ssh": d.get("sshEnabled") is True,
        "blocks": d.get("blocksIncomingConnections") is True,
        "multiple": d.get("multipleConnections") is True,
    }


def sync(conn=None, cfg=None):
    """Relit le tailnet et garde le résultat. Renvoie le nombre d'appareils ; TailscaleError gardée et relancée."""
    conn = conn or db()
    cfg = cfg or load(conn)
    if not configured(cfg):
        raise TailscaleError(_("Tailscale n'est pas encore relié."))
    with _sync_lock:
        try:
            found = fetch(cfg)
        except TailscaleError as e:
            with conn:
                _store(conn, error=str(e), error_at=time.time())
            raise
        with conn:
            _store(conn, at=time.time(), devices=found, error="", error_at=0)
    return len(found)


# --------------------------------------------------------------------------- rapprochement avec le parc

def _norm(name):
    return re.sub(r"[^a-z0-9-]", "", re.sub(r"[\s_.]+", "-", (name or "").strip().lower()))


def node_for(dev, found=None):
    """Appareil du tailnet qui est ce poste : même adresse Tailscale déclarée par l'agent, sinon même nom."""
    found = nodes() if found is None else found
    declared = set((dev["addresses"] or "").split())
    try:
        from . import ipam
        declared |= {e["ip"] for e in ipam.addresses(dev)}
    except Exception:
        pass
    for node in found:
        if declared & set(node["addresses"]):
            return node
    names = {_norm(dev["hostname"])}
    try:
        if dev["label"]:
            names.add(_norm(dev["label"]))
    except (KeyError, IndexError):
        pass
    names.discard("")
    for node in found:
        if _norm(node["host"]) in names or _norm(node["name"].split(".")[0]) in names:
            return node
    return None


def tailnet_domain(found):
    """« tail1234.ts.net » d'après les noms MagicDNS des appareils."""
    for node in found:
        parts = node["name"].split(".", 1)
        if len(parts) == 2 and not node["external"]:
            return parts[1]
    return ""


def view(node, now=None):
    """Ce que la page et la fiche montrent d'un appareil du tailnet : état, clé, routes, alertes."""
    now = now or time.time()
    days = (node["expires"] - now) / 86400 if node["expires"] else None
    pending = sorted(set(node["advertised"]) - set(node["enabled"]))
    exit_routes = {"0.0.0.0/0", "::/0"}
    return {
        "v4": next((a for a in node["addresses"] if ":" not in a), ""),
        "v6": next((a for a in node["addresses"] if ":" in a), ""),
        "expired": days is not None and days < 0,
        "expiring": days is not None and 0 <= days < EXPIRY_WARN_DAYS,
        "days": int(days) if days is not None else None,
        "routes": [r for r in node["enabled"] if r not in exit_routes],
        "pending": [r for r in pending if r not in exit_routes],
        "exit": bool(exit_routes & set(node["advertised"])),
        "exit_pending": bool(exit_routes & set(pending)),
        "seen_ago": max(0, now - node["last_seen"]) if node["last_seen"] else None,
    }


def ago(seconds):
    if seconds is None:
        return ""
    if seconds < 3600:
        return _("il y a %(n)s min", n=max(1, int(seconds // 60)))
    if seconds < 86400:
        return _("il y a %(n)s h", n=int(seconds // 3600))
    return _("il y a %(n)s j", n=int(seconds // 86400))


# --------------------------------------------------------------------------- relecture de fond

_started = False


def tick(now=None):
    """Relit le tailnet si la dernière lecture date de plus de POLL secondes (un seul processus, l'intégration active)."""
    from . import ha
    now = now or time.time()
    if ha.skip_background():
        return False
    conn = connect()
    try:
        if "tailscale" in features.disabled(conn):
            return False
        cfg = load(conn)
        current = state(conn)
        last = max(current.get("at") or 0, current.get("error_at") or 0)
        if not configured(cfg) or now - last < POLL or not lease("tailscale"):
            return False
        try:
            sync(conn, cfg)
        except TailscaleError:
            pass
        return True
    finally:
        conn.close()


def start():
    global _started
    from . import ha
    if _started or ha.skip_background():
        return
    _started = True

    def loop():
        time.sleep(30)
        while True:
            try:
                tick()
            except Exception:
                pass
            time.sleep(60)
    threading.Thread(target=loop, name="loco-tailscale", daemon=True).start()


# --------------------------------------------------------------------------- pages

@app.route("/tailscale")
@login_required
def tailscale():
    from . import scope
    conn = db()
    cfg = load(conn)
    current = state(conn)
    found = current.get("devices") or []
    devices = conn.execute("SELECT * FROM devices WHERE state='active'" + scope.sql()).fetchall()
    rows = []
    for node in sorted(found, key=lambda n: (not n["online"], n["host"].lower())):
        dev = next((d for d in devices if node_for(d, [node])), None)
        rows.append({"node": node, "v": view(node), "dev": dev,
                     "devname": (dev["label"] or dev["hostname"] or dev["uid"][:8]) if dev else ""})
    alerts = {"expired": sum(1 for r in rows if r["v"]["expired"]), "expiring": sum(1 for r in rows if r["v"]["expiring"]),
              "outdated": sum(1 for r in rows if r["node"]["outdated"]),
              "pending": sum(1 for r in rows if r["v"]["pending"] or r["v"]["exit_pending"]),
              "unauthorized": sum(1 for r in rows if not r["node"]["authorized"])}
    return render_template("tailscale.html", cfg=cfg, linked=configured(cfg), state=current, rows=rows, alerts=alerts,
                           domain=tailnet_domain(found), mask=MASK, ago=ago, now=time.time(),
                           manage=can("tailscale.manage"), poll=POLL // 60,
                           in_fleet=sum(1 for r in rows if r["dev"]), online=sum(1 for r in rows if r["node"]["online"]))


@app.route("/tailscale/settings", methods=["POST"])
@login_required
def tailscale_settings():
    conn = db()
    cfg = load(conn)
    mode = request.form.get("mode", "oauth")
    client_id = request.form.get("client_id", "").strip()
    secret = request.form.get("secret", "").strip()
    tailnet = request.form.get("tailnet", "").strip() or "-"
    new = dict(cfg, mode=mode if mode in MODES else "oauth", tailnet=tailnet)
    if secret and secret != MASK:
        new["secret"] = secret
    if new["mode"] == "oauth":
        new["client_id"] = client_id
    if not TAILNET_RE.fullmatch(tailnet):
        flash(_("Nom de tailnet invalide : laissez « - » pour celui de l'accès."), "error")
        return redirect(url_for("tailscale"))
    if new["mode"] == "oauth" and not CLIENT_RE.fullmatch(new["client_id"]):
        flash(_("Identifiant du client OAuth invalide."), "error")
        return redirect(url_for("tailscale"))
    if not SECRET_RE.fullmatch(new["secret"] or ""):
        flash(_("Secret attendu : il commence par « tskey- » (secret du client OAuth ou clé d'API)."), "error")
        return redirect(url_for("tailscale"))
    try:
        count = len(fetch(new))
    except TailscaleError as e:
        flash(_("Réglages non enregistrés : %(e)s", e=str(e)), "error")
        return redirect(url_for("tailscale"))
    with conn:
        _save(conn, new)
    audit("tailscale.relie", f"{'client OAuth ' + new['client_id'] if new['mode'] == 'oauth' else 'clé d API'}, tailnet {tailnet}")
    try:
        sync(conn, new)
    except TailscaleError:
        pass
    flash(_("Tailscale relié : %(n)s appareils dans le tailnet.", n=count), "ok")
    return redirect(url_for("tailscale"))


@app.route("/tailscale/refresh", methods=["POST"])
@login_required
def tailscale_refresh():
    try:
        count = sync()
        flash(_("Tailnet relu : %(n)s appareils.", n=count), "ok")
    except TailscaleError as e:
        flash(str(e), "error")
    return redirect(url_for("tailscale"))


@app.route("/tailscale/unlink", methods=["POST"])
@login_required
def tailscale_unlink():
    conn = db()
    with conn:
        conn.execute("DELETE FROM settings WHERE key IN (?, ?)", (SETTING, STATE))
    _token.update(key="", value="", until=0.0)
    audit("tailscale.delie", "")
    flash(_("Tailscale délié : l'accès et la liste des appareils sont effacés de loco."), "ok")
    return redirect(url_for("tailscale"))
