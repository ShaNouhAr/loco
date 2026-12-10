"""Échecs de mise à jour des logiciels hors catalogue (winget) d'un poste : classés, espacés, et servis par loco.

Un téléchargement impossible (le réseau du poste filtre github.com, vu chez un collègue avec PeaZip) ne vient pas du
logiciel : le retenter à chaque mise à jour ne change rien et laisse le poste en retard. loco relève chaque échec dans le
compte rendu de l'agent (« ÉCHEC : <identifiant winget> : … », toutes versions d'agent) et le classe :
  - réseau : téléchargement refusé, nom introuvable, connexion coupée — rien à reprocher au poste ni au logiciel ;
  - droits : accès refusé, fichier verrouillé, Windows Installer occupé, personne de connecté ;
  - paquet : l'installeur lui-même a échoué.
Pour un échec réseau, loco espace les essais (1 h, 2 h, 4 h… jusqu'à 24 h), ne compte plus le logiciel dans la pastille
du poste (il reste montré, avec la raison) et récupère lui-même l'installeur du manifeste winget, somme SHA-256 vérifiée
(celle du manifeste, lui-même vérifié par l'index) : l'agent 2.225.0 et plus le télécharge alors depuis loco, avec
l'autorité de loco, vérifie la même somme et le pose, sans sortir sur Internet.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.parse

from . import app, config
from .db import connect

KINDS = ("network", "rights", "package")
CACHE_AGENT = (2, 225)                      # agents qui posent un installeur servi par loco (somme SHA-256 vérifiée)
BACKOFF = (3600, 7200, 14400, 28800, 57600, 86400)
CACHE = os.path.join(config.WIN_DIR, "_winget")         # servi par nginx sous /win/files/_winget/
CACHE_URL = "/win/files/_winget/"
MAX_FILE = 1536 * 1024 * 1024
MAX_TOTAL = 6 * 1024 * 1024 * 1024
CACHE_DAYS = 30
FETCH_RETRY = 3600

LINE_RE = re.compile(r"^\s*(?:ÉCHEC|FAILED|FALLO)\s*:\s*([A-Za-z0-9][A-Za-z0-9.+_-]{0,127})\s*:\s*(.+)$", re.M)
CODE_RE = re.compile(r"\b0x([0-9A-Fa-f]{8})\b")
HOST_RES = (re.compile(r"(?:depuis|from|desde)\s+([A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,})\s+(?:impossible|imposible)"),
            re.compile(r"—\s+([A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,})\s+(?:introuvable|not found|no encontrado|était introuvable)"))
# Codes de téléchargement (WinINet, BITS, winget) : rien à voir avec le logiciel ni le poste.
NETWORK = {0x80190193, 0x80072EFF, 0x80072F19, 0x80072EFE, 0x80072EE2, 0x80072EE7, 0x80072EFD, 0x80072F8F, 0x80072F7D,
           0x80072F05, 0x80072F06, 0x80072F0D, 0x800704CF, 0x80070079, 0x8A150008}
RIGHTS = {0x80070005, 0x80070020, 0x80070021, 0x80070652}
NETWORK_WORDS = re.compile(r"(?i)t[ée]l[ée]chargement|download|descarga|proxy|DNS")
RIGHTS_WORDS = re.compile(r"(?i)acc[eè]s refus|access denied|acceso denegado|verrouill|locked|bloqueado|occup|busy|ocupad|"
                          r"session|sesi[oó]n|1618")

_LOCK = threading.Lock()
_FETCHING = {}                              # identifiant winget -> instant du dernier essai de récupération


def _now(offset=0):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + offset))


def classify(code, message):
    """« network », « rights » ou « package » d'après le code d'erreur, à défaut d'après le message de l'agent."""
    if code in NETWORK:
        return "network"
    if code in RIGHTS:
        return "rights"
    if code is None and NETWORK_WORDS.search(message or "") and re.search(r"(?i)impossible|imposible|introuvable|not found", message or ""):
        return "network"
    if RIGHTS_WORDS.search(message or ""):
        return "rights"
    return "package"


def host_of(message):
    for pattern in HOST_RES:
        found = pattern.search(message or "")
        if found:
            return found.group(1).lower()[:120]
    return ""


def backoff(count):
    return BACKOFF[min(max(count, 1), len(BACKOFF)) - 1]


def parse(output):
    """[(identifiant winget, code ou None, message)] des échecs d'un compte rendu de mise à jour."""
    found = []
    for line in LINE_RE.finditer(output or ""):
        pid, message = line.group(1), line.group(2).strip()
        if "." not in pid or " " in pid:
            continue                        # « ÉCHEC : 2026-12 Correctif… » (Windows Update), logiciel du catalogue
        code = CODE_RE.search(message)
        found.append((pid, int(code.group(1), 16) if code else None, message[:500]))
    return found


def record(conn, dev, output):
    """Échecs relevés dans le compte rendu d'une mise à jour : notés, classés ; un échec réseau espace les essais et fait
    récupérer l'installeur par loco. Rend la liste des (identifiant, classe)."""
    from .fleet import inventory
    latest = {str(s.get("id")).lower(): str(s.get("latest") or "") for s in inventory(dev).get("software") or []
              if isinstance(s, dict) and s.get("id")}
    seen = []
    for pid, code, message in parse(output):
        kind = classify(code, message)
        version = latest.get(pid.lower(), "")
        row = conn.execute("SELECT * FROM software_failures WHERE device_id=? AND package=?", (dev["id"], pid)).fetchone()
        count = row["count"] + 1 if row and row["version"] == version and row["kind"] == kind else 1
        conn.execute("INSERT OR REPLACE INTO software_failures (device_id, package, version, kind, code, host, message, count, "
                     "first_at, last_at, retry_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (dev["id"], pid, version, kind, f"0x{code:08X}" if code is not None else "", host_of(message), message, count,
                      row["first_at"] if row and count > 1 else _now(), _now(), _now(backoff(count)) if kind == "network" else ""))
        if kind == "network":
            fetch_soon(pid)
        seen.append((pid, kind))
    return seen


def forget_resolved(conn, dev, software):
    """Inventaire reçu : un logiciel qui n'est plus en retard (mis à jour) ou dont une autre version est sortie repart de
    zéro (un nouvel installeur peut venir d'ailleurs)."""
    current = {str(s.get("id")).lower(): str(s.get("latest") or "") for s in software if isinstance(s, dict) and s.get("id")}
    for row in conn.execute("SELECT package, version FROM software_failures WHERE device_id=?", (dev["id"],)).fetchall():
        if current.get(row["package"].lower()) != row["version"]:
            conn.execute("DELETE FROM software_failures WHERE device_id=? AND package=?", (dev["id"], row["package"]))


def failures(conn, dev):
    """{identifiant: ligne} des échecs connus du poste."""
    return {r["package"]: r for r in conn.execute("SELECT * FROM software_failures WHERE device_id=?", (dev["id"],))}


def held(conn, device_id=None):
    """{poste: {logiciels retenus}} : en échec réseau, nouvel essai pas encore dû, et pas d'installeur que loco puisse
    servir à l'agent du poste. Ils restent montrés (avec la raison) mais ne comptent ni dans la pastille du poste ni
    pour « Mettre à jour » : la panne n'est ni dans le poste ni dans le logiciel, et la mise à jour n'y changerait rien."""
    from .fleet import version_key
    now, found, cached = _now(), {}, {}
    rows = conn.execute("SELECT f.device_id, f.package, f.version, f.retry_at, d.agent_version FROM software_failures f "
                        "JOIN devices d ON d.id=f.device_id WHERE f.kind='network'" + (" AND f.device_id=?" if device_id else ""),
                        (device_id,) if device_id else ()).fetchall()
    for row in rows:
        if not row["retry_at"] or row["retry_at"] <= now:
            continue                                      # nouvel essai dû : il part à la prochaine mise à jour
        key = (row["package"], row["version"])
        if key not in cached:
            cached[key] = descriptor(*key) is not None
        if cached[key] and version_key(row["agent_version"]) >= CACHE_AGENT:
            continue                                      # loco le sert : la prochaine mise à jour l'installe
        found.setdefault(row["device_id"], set()).add(row["package"])
    return found


def plan(conn, dev, ids, chosen=False):
    """Logiciels à demander à l'agent pour cette mise à jour, et installeurs que loco lui sert. Un logiciel en échec
    réseau est demandé seulement si loco en a l'installeur (agent 2.225.0 et plus) ou si son nouvel essai est dû ; choisi
    à la main (« chosen »), il est toujours demandé."""
    from .fleet import version_key
    known = {r["package"]: r for r in conn.execute("SELECT * FROM software_failures WHERE device_id=? AND kind='network'",
                                                   (dev["id"],))}
    served_ok = version_key(dev["agent_version"]) >= CACHE_AGENT
    kept, served, now = [], {}, _now()
    for pid in ids:
        row = known.get(pid)
        if row is None:
            kept.append(pid)
            continue
        cached = descriptor(pid, row["version"], touch=True) if served_ok else None
        if cached:
            kept.append(pid)
            served[pid] = cached
        elif chosen or not row["retry_at"] or row["retry_at"] <= now:
            kept.append(pid)
            fetch_soon(pid)
    return kept, served


# --------------------------------------------------------------------------- installeurs gardés par loco

def _index_path():
    return os.path.join(CACHE, "index.json")


def _index():
    try:
        with open(_index_path(), encoding="utf-8") as f:
            value = json.load(f)
            return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_index(index):
    os.makedirs(CACHE, exist_ok=True)
    tmp = _index_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(index, f, sort_keys=True)
    os.replace(tmp, _index_path())


def descriptor(pid, version="", touch=False):
    """Installeur de ce logiciel gardé par loco (pour cette version si elle est connue), comme le repli à winget :
    adresse sur loco, somme SHA-256, type et options silencieuses ; None sinon. « touch » : il va servir (gardé tant
    qu'il sert, les plus anciens partent d'abord)."""
    entry = _index().get(pid)
    if not entry or (version and entry.get("version") and entry["version"] != version):
        return None
    path = os.path.join(CACHE, entry["sha256"], entry["file"])
    if not os.path.isfile(path):
        return None
    if touch:
        try:
            os.utime(path)
        except OSError:
            pass
    return {"url": CACHE_URL + entry["sha256"] + "/" + urllib.parse.quote(entry["file"]), "sha256": entry["sha256"],
            "type": entry["type"], "args": entry["args"], "source": "loco", "version": entry.get("version", "")}


def fetch_soon(pid):
    """Récupère en arrière-plan l'installeur du manifeste winget de ce logiciel (au plus une fois par heure)."""
    now = time.time()
    with _LOCK:
        if now - _FETCHING.get(pid, 0) < FETCH_RETRY:
            return
        _FETCHING[pid] = now
    threading.Thread(target=_fetch, args=(pid,), name="loco-winget-cache", daemon=True).start()


def _fetch(pid):
    from . import util, winget
    if not os.path.isfile(winget.INDEX):
        return                                  # pas d'index winget sur ce serveur : rien à décrire (ni à télécharger ici)
    with app.test_request_context("/"):
        try:
            info = winget.describe(pid)
        except Exception as e:                # index absent, manifeste illisible, réseau du serveur : noté, réessayé plus tard
            app.logger.info("installeur de %s non récupéré : %s", pid, e)
            return
        entry = _index().get(pid)
        if entry and entry.get("sha256") == info["sha256"] and os.path.isfile(os.path.join(CACHE, entry["sha256"], entry["file"])):
            return
        os.makedirs(CACHE, exist_ok=True)
        os.chmod(CACHE, 0o755)
        try:
            tmp, _name = util.download(info["url"], CACHE)
        except Exception as e:
            app.logger.info("installeur de %s non récupéré (%s) : %s", pid, info["url"], e)
            return
        try:
            size, digest = os.path.getsize(tmp), hashlib.sha256()
            if size > MAX_FILE:
                raise ValueError(f"{size} octets, plus que la limite")
            with open(tmp, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    digest.update(chunk)
            if digest.hexdigest() != info["sha256"]:
                raise ValueError("somme SHA-256 différente de celle du manifeste winget")
            name = winget._filename(info)
            folder = os.path.join(CACHE, info["sha256"])
            os.makedirs(folder, exist_ok=True)
            os.chmod(folder, 0o755)
            os.chmod(tmp, 0o644)                # lu par nginx, qui le sert aux postes
            os.replace(tmp, os.path.join(folder, name))
            tmp = None
            with _LOCK:
                index = _index()
                index[pid] = {"sha256": info["sha256"], "file": name, "type": info["type"], "args": info["args"],
                              "version": info.get("version") or "", "at": int(time.time())}
                _save_index(index)
            _trim()
            app.logger.info("installeur de %s gardé par loco (%s, %s octets)", pid, info["sha256"][:12], size)
        except (OSError, ValueError) as e:
            app.logger.info("installeur de %s écarté : %s", pid, e)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)


def _trim():
    """Garde le cache sous MAX_TOTAL et retire ce qui n'a pas servi depuis CACHE_DAYS jours."""
    with _LOCK:
        index = _index()
        files = []
        for pid, entry in list(index.items()):
            path = os.path.join(CACHE, entry.get("sha256", ""), entry.get("file", ""))
            try:
                files.append((os.path.getmtime(path), os.path.getsize(path), pid, path))
            except OSError:
                index.pop(pid, None)
        files.sort()
        total, limit = sum(f[1] for f in files), time.time() - CACHE_DAYS * 86400
        for mtime, size, pid, path in files:
            if total <= MAX_TOTAL and mtime >= limit:
                break
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
            index.pop(pid, None)
            total -= size
        _save_index(index)


def cleanup():
    """Tâche de fond quotidienne : cache borné, échecs des postes retirés déjà partis avec eux (clé étrangère)."""
    if os.path.isdir(CACHE):
        _trim()
    with connect() as conn:
        conn.execute("DELETE FROM software_failures WHERE device_id NOT IN (SELECT id FROM devices WHERE state != 'removed')")
