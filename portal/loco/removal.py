"""Désinstaller n'importe quel logiciel d'un appareil, depuis sa fiche (ou le MCP) : paquet Linux (apt/dnf, Flatpak,
Snap), programme Windows (installé pour la machine ou pour un compte connecté), application du Microsoft Store,
application Android. Une seule action, « remove-package », dont le type (kind) dit quoi retirer ; la commande ne vise
que ce que l'inventaire de l'appareil annonce.

Linux : l'agent simule d'abord ; si d'autres paquets partiraient avec (ceux qui en dépendent), ou des paquets dont il
a besoin, rien n'est retiré et loco propose « Désinstaller quand même » (cascade). Android : par adb, sans rien
demander, quand loco est appairé à l'appareil ; sinon l'application loco le demande à Android, qui fait confirmer sur
l'appareil."""
import json
import re
import threading
import time

from flask import g

from . import app
from .db import connect, db
from .i18n import _

REMOVE_ANY = (2, 229)                    # agents qui désinstallent tout (Windows, Store, Android, tout paquet Linux)
MANUAL_ONLY = (2, 187)                   # agents Linux d'avant : paquets installés volontairement et Flatpak seulement
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+:~-]{0,299}")       # apt/dnf, Flatpak, Snap, winget, AppX, Android
KEY_RE = re.compile(r"(?:m64|m32|u:S-1-(?:5-21|12-1)-[0-9-]{1,180}):[^\\\x00-\x1f]{1,255}")
METHODS = ("msi", "quiet", "inno", "nsis", "winget", "none")
KINDS = {"debian": ("pkg", "flatpak", "snap"), "rhel": ("pkg", "flatpak", "snap"),
         "windows": ("winget", "program", "appx"), "android": ("app",)}
AGENT_PACKAGE = "org.loco.agent"
AGENT_PROGRAM = "loco-client"                 # l'agent Windows lui-même : « Retirer l'agent », pas une désinstallation
MARKER_RE = re.compile(r"^@@(also|vital)\b.*$\n?", re.M)
FOLLOWUP_HOURS = 24


def _fleet():
    from . import fleet
    return fleet


# --------------------------------------------------------------------------- inventaire

def clean_app(dev, a, text):
    """Champs de désinstallation d'un logiciel de l'inventaire : référence et méthode (Windows, agents 2.229 et plus),
    compte pour qui il est installé, application système (Android)."""
    out = {}
    if dev["os_family"] == "windows":
        key = str(a.get("key") or "")
        if KEY_RE.fullmatch(key):
            out["key"] = key
            out["how"] = a.get("how") if a.get("how") in METHODS else "none"
        if a.get("user"):
            out["user"] = text(a.get("user"), 120)
    elif dev["os_family"] == "android" and a.get("system") is True:
        out["system"] = True
    return out


def clean_store_apps(items, text):
    """Applications du Microsoft Store (agents Windows 2.229 et plus)."""
    if not isinstance(items, list):
        return []
    return [{"name": a["name"], "version": text(a.get("version"), 60), "publisher": text(a.get("publisher"), 60),
             "signature": text(a.get("signature"), 20)}
            for a in items[:500] if isinstance(a, dict) and NAME_RE.fullmatch(str(a.get("name") or "")) and len(a["name"]) <= 100]


def clean_snaps(items, text):
    """Paquets Snap (agents Linux 2.229 et plus)."""
    if not isinstance(items, list):
        return []
    return [{"name": s["name"], "version": text(s.get("version"), 80), "rev": text(s.get("rev"), 20),
             "tracking": text(s.get("tracking"), 80), "publisher": text(s.get("publisher"), 80), "notes": text(s.get("notes"), 60)}
            for s in items[:500] if isinstance(s, dict) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", str(s.get("name") or ""))]


# --------------------------------------------------------------------------- ce que la fiche propose

def adb_ready(dev):
    """Appareil Android appairé par adb à ce loco : la désinstallation passe par adb, sans question sur l'appareil."""
    if dev["os_family"] != "android":
        return False
    from . import adb, features
    if not features.enabled("android") or not adb.available():
        return False
    row = adb.link(dev)
    return bool(row and (row["paired_at"] or row["mode"] == "tcp"))


def capabilities(dev):
    """Ce que la fiche de cet appareil propose de désinstaller, selon son système et la version de son agent."""
    fleet = _fleet()
    version = fleet.version_key(dev["agent_version"])
    fam, active = dev["os_family"], dev["state"] == "active"
    linux = fam in ("debian", "rhel")
    return {"pkg_any": active and linux and version >= REMOVE_ANY,
            "pkg_manual": active and linux and version >= MANUAL_ONLY,
            "flatpak": active and linux and version >= MANUAL_ONLY,
            "snap": active and linux and version >= REMOVE_ANY,
            "windows": active and fam == "windows" and version >= REMOVE_ANY,
            # Application 2.229 et plus : elle seule dit quelles applications sont celles du système.
            "android": active and fam == "android" and version >= REMOVE_ANY,
            "adb": active and adb_ready(dev)}


def in_progress(dev_id):
    """Désinstallations demandées et pas finies : {(type, cible): état} — la ligne dit « en attente » ou « en cours »."""
    out = {}
    for c in _fleet().pending(dev_id):
        if c["action"] != "remove-package":
            continue
        p = json.loads(c["params"] or "{}")
        out[(p.get("kind"), p.get("key") or (p.get("packages") or [""])[0])] = c["state"]
    return out


def needs_confirmation(cmd):
    """Désinstallation Linux arrêtée avant de rien retirer : d'autres paquets partiraient avec."""
    return cmd["action"] == "remove-package" and cmd["state"] == "failed" and bool(MARKER_RE.search(cmd["output"] or ""))


def followups(dev, history):
    """Désinstallations à confirmer (les dernières 24 h, une par paquet, s'il est encore installé) : ce qui partirait
    avec, et les paquets dont l'agent a besoin."""
    installed = {p.get("name") for p in _fleet().software(dev).get("packages") or [] if isinstance(p, dict)}
    seen, out = set(), []
    limit = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - FOLLOWUP_HOURS * 3600))
    for c in history:                                   # du plus récent au plus ancien
        if c["action"] != "remove-package":
            continue
        p = json.loads(c["params"] or "{}")
        name = (p.get("packages") or [""])[0]
        if p.get("kind") != "pkg" or (name in seen):
            continue
        seen.add(name)
        if not needs_confirmation(c) or (c["finished_at"] or c["created_at"]) < limit or name not in installed:
            continue
        also = re.search(r"^@@also ?(.*)$", c["output"], re.M)
        vital = re.search(r"^@@vital ?(.*)$", c["output"], re.M)
        out.append({"id": c["id"], "package": name, "also": (also.group(1).split() if also else [])[:200],
                    "vital": (vital.group(1).split() if vital else [])[:20]})
    return out


@app.template_filter("without_markers")
def without_markers(text):
    """Journal d'une action, sans les lignes que loco lit pour proposer la suite (« @@also … »)."""
    return MARKER_RE.sub("", text or "").rstrip()


def candidates(dev, listed=False):
    """Tout ce qui se désinstalle sur cet appareil, d'après son inventaire (MCP) : type, cible, libellé, noms reconnus.
    listed : aussi ce qui est seulement inventorié (programme d'un agent Windows d'avant 2.229, application système)."""
    fleet = _fleet()
    fam, inv, out = dev["os_family"], fleet.inventory(dev), []
    if fam in ("debian", "rhel"):
        soft = fleet.software(dev)
        out += [{"kind": "pkg", "package": p["name"], "label": p["name"], "names": [p["name"]]}
                for p in soft.get("packages") or [] if isinstance(p, dict) and p.get("name")]
        out += [{"kind": "flatpak", "package": f["id"], "label": f.get("name") or f["id"], "names": [f["id"], f.get("name")]}
                for f in soft.get("flatpaks") or [] if isinstance(f, dict) and f.get("id")]
        out += [{"kind": "snap", "package": s["name"], "label": s["name"], "names": [s["name"]]}
                for s in soft.get("snaps") or [] if isinstance(s, dict) and s.get("name")]
    elif fam == "windows":
        out += [{"kind": "program", "key": a.get("key"), "label": a["name"] + (f" ({a['user']})" if a.get("user") else ""), "names": [a["name"]],
                 "how": a.get("how", "none")}
                for a in inv.get("apps") or [] if isinstance(a, dict) and a.get("name") and (listed or (a.get("key") and a["name"] != AGENT_PROGRAM))]
        out += [{"kind": "appx", "package": a["name"], "label": a["name"], "names": [a["name"]]}
                for a in inv.get("store_apps") or [] if isinstance(a, dict) and a.get("name")]
    elif fam == "android":
        out += [{"kind": "app", "package": a["publisher"], "label": a.get("name") or a["publisher"], "names": [a["publisher"], a.get("name")]}
                for a in inv.get("apps") or [] if isinstance(a, dict) and a.get("publisher") and (listed or not a.get("system"))]
    return out


# --------------------------------------------------------------------------- demande

class Refused(ValueError):
    """Désinstallation impossible : malformed = demande mal formée (400), sinon raison à dire (logiciel parti, agent
    trop ancien…)."""
    def __init__(self, message, malformed=False):
        super().__init__(message)
        self.malformed = malformed


def request_params(dev, form):
    """Paramètres d'une désinstallation demandée (formulaire de la fiche, ou MCP), ou Refused. Ne vise que ce que
    l'inventaire de l'appareil annonce, avec un agent qui sait le faire."""
    fleet = _fleet()
    fam, kind = dev["os_family"], str(form.get("kind") or "")
    if kind not in KINDS.get(fam, ()):
        raise Refused(_("Ce type de logiciel ne se désinstalle pas sur cet appareil."), malformed=True)
    if dev["state"] != "active":
        raise Refused(_("Ce poste n'est plus actif dans loco."))
    version = fleet.version_key(dev["agent_version"])
    inv = fleet.inventory(dev)
    needs, params = REMOVE_ANY, {"kind": kind}
    if kind == "program":
        key = str(form.get("key") or "")
        if not KEY_RE.fullmatch(key):
            raise Refused(_("Référence de programme invalide."), malformed=True)
        item = next((a for a in inv.get("apps") or [] if isinstance(a, dict) and a.get("key") == key), None)
        if item is None:
            raise Refused(_("Ce programme n'est plus dans l'inventaire du poste : actualisez-le, puis recommencez."))
        if item.get("name") == AGENT_PROGRAM:
            raise Refused(_("L'agent loco se retire avec « Retirer l'agent »."))
        if item.get("how") == "none":
            raise Refused(_("Aucune désinstallation silencieuse connue pour %(name)s : son désinstalleur ouvre une fenêtre. Lancez-le depuis le bureau à distance (Paramètres › Applications).",
                           name=item["name"]))
        label = item["name"] + (f" ({item['user']})" if item.get("user") else "")
        params.update(packages=[item["name"]], key=key, name=item["name"], label=label)
    else:
        name = str(form.get("package") or "").strip()
        if not NAME_RE.fullmatch(name):
            raise Refused(_("Nom de logiciel invalide."), malformed=True)
        label = name
        if kind == "appx":
            if not any(a.get("name") == name for a in inv.get("store_apps") or [] if isinstance(a, dict)):
                raise Refused(_("Cette application n'est plus dans l'inventaire du poste : actualisez-le, puis recommencez."))
        elif kind == "app":
            item = next((a for a in inv.get("apps") or [] if isinstance(a, dict) and a.get("publisher") == name), None)
            if item is None:
                raise Refused(_("Cette application n'est plus dans l'inventaire de l'appareil."))
            if name == AGENT_PACKAGE:
                raise Refused(_("L'application loco se retire avec « Retirer l'agent »."))
            if item.get("system"):
                raise Refused(_("Application système : Android ne la laisse pas désinstaller."))
            label = item.get("name") or name
        elif kind == "pkg":
            if form.get("cascade") == "1":
                params["cascade"] = True
            else:
                needs = MANUAL_ONLY
        elif kind in ("flatpak", "winget"):
            needs = MANUAL_ONLY
        params.update(packages=[name], label=label)
    if kind == "app" and version < REMOVE_ANY:
        raise Refused(_("Il faut l'application loco %(v)s ou plus récente sur l'appareil.", v="2.229"))
    if version < needs:
        raise Refused(_("L'agent de ce poste doit d'abord passer en %(v)s (il se met à jour seul).", v=".".join(map(str, needs))))
    return params


def agent_command(dev, params, out):
    """Ce que l'agent reçoit (out complété), ou le message d'échec si la commande ne peut plus partir."""
    fleet = _fleet()
    kind = params.get("kind", "")
    packages = [p for p in params.get("packages", []) if isinstance(p, str) and NAME_RE.fullmatch(p)]
    version = fleet.version_key(dev["agent_version"])
    if kind not in KINDS.get(dev["os_family"], ()) or (kind != "program" and not packages):
        return "Logiciel à désinstaller inconnu."
    if kind in ("program", "appx", "snap", "app") or params.get("cascade"):
        if version < REMOVE_ANY:
            return _("L'agent de ce poste doit d'abord passer en %(v)s.", v="2.229")
    out.update(packages=packages, kind=kind, label=params.get("label", ""))
    if kind == "program":
        if not KEY_RE.fullmatch(str(params.get("key") or "")):
            return "Logiciel à désinstaller inconnu."
        out.update(key=params["key"], name=params.get("name", ""), packages=[params.get("name", "")])
    if params.get("cascade"):
        out["cascade"] = True
    return out


# --------------------------------------------------------------------------- Android par adb (côté serveur)

def adb_remove(dev, params, user):
    """Désinstallation par adb, sans question sur l'appareil : la commande est suivie par le serveur (jamais transmise à
    l'application), dans l'historique comme les autres. Si adb ne joint pas l'appareil, elle passe à l'application."""
    conn = db()
    cmd_id = conn.execute("INSERT INTO device_commands (device_id, action, params, state, created_at, created_by, sent_at) "
                          "VALUES (?, 'remove-package', ?, 'running', ?, ?, ?)",
                          (dev["id"], json.dumps(dict(params, via="adb"), sort_keys=True), _fleet()._now(), user, _fleet()._now())).lastrowid
    conn.commit()
    threading.Thread(target=_adb_work, args=(dev["id"], cmd_id, params["packages"][0], params.get("label") or params["packages"][0]),
                     name="loco-adb-desinstallation", daemon=True).start()
    return cmd_id


def _adb_work(dev_id, cmd_id, package, label):
    from . import adb
    fleet = _fleet()
    with app.test_request_context("/"):
        conn = connect()
        try:
            dev = conn.execute("SELECT * FROM devices WHERE id=?", (dev_id,)).fetchone()
            try:
                serial = adb.ensure(dev)
                code, out = adb._sh(serial, "pm", "uninstall", package, timeout=120)
            except ValueError as e:
                if fleet.version_key(dev["agent_version"]) >= REMOVE_ANY:
                    with conn:   # adb injoignable : l'application le demande à Android (confirmation sur l'appareil)
                        conn.execute("UPDATE device_commands SET state='queued', sent_at='', output=? WHERE id=?",
                                     (_("adb ne joint pas l'appareil (%(e)s) : demande transmise à l'application loco, confirmation sur l'appareil.", e=str(e).rstrip(".")), cmd_id))
                    return
                code, out = 1, str(e)
            ok = code == 0 and "Success" in out
            text = _("%(name)s : désinstallée (adb).", name=label) if ok else _("%(name)s : échec de la désinstallation par adb : %(e)s", name=label, e=(out or "").strip()[-1000:] or code)
            with conn:
                conn.execute("UPDATE device_commands SET state=?, finished_at=?, exit_code=?, output=? WHERE id=?",
                             ("success" if ok else "failed", fleet._now(), 0 if ok else 1, text, cmd_id))
                if ok:
                    # Retirée tout de suite de l'inventaire : la fiche le montre sans attendre le prochain contact.
                    row = conn.execute("SELECT inventory FROM devices WHERE id=?", (dev_id,)).fetchone()
                    inv = json.loads(row["inventory"] or "{}") if row else {}
                    if isinstance(inv.get("apps"), list):
                        inv["apps"] = [a for a in inv["apps"] if not (isinstance(a, dict) and a.get("publisher") == package)]
                        inv.pop("rev", None)         # la liste n'est plus celle de l'appareil : il la renverra
                        conn.execute("UPDATE devices SET inventory=?, inv_rev=? WHERE id=?", (json.dumps(inv), time.time_ns(), dev_id))
        except Exception as e:                       # une commande ne reste jamais « en cours » pour toujours
            with conn:
                conn.execute("UPDATE device_commands SET state='failed', finished_at=?, exit_code=1, output=? WHERE id=? AND state='running'",
                             (fleet._now(), f"{type(e).__name__}: {e}"[:500], cmd_id))
        finally:
            conn.close()


def submit(dev, params):
    """Met la désinstallation en file (ou la lance par adb) ; vrai si elle part, faux si la même attend déjà."""
    fleet = _fleet()
    if params["kind"] == "app" and adb_ready(dev):
        if any(c["action"] == "remove-package" and json.loads(c["params"] or "{}").get("packages") == params["packages"]
               for c in fleet.pending(dev["id"])):
            return False
        adb_remove(dev, params, g.user["username"])
        return True
    return fleet.queue(dev, "remove-package", params)
