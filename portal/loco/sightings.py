"""Mises à jour constatées sur un poste, recherchées aussitôt sur les autres.

Chaque poste refait son inventaire toutes les SCAN_HOURS heures : une version vue par l'un pouvait manquer des heures aux
autres. À la première déclaration d'une version, loco fait refaire la recherche aux postes qu'elle peut concerner. C'est
toujours le poste qui tranche, avec ses dépôts, Windows Update ou winget : une version qui ne lui convient pas n'est donc
jamais affichée chez lui (un poste aux dépôts mélangés n'impose pas ses paquets aux autres).

Une version n'est annoncée qu'une fois pour tout le parc, donc pas de boucle : au plus une recherche par version et par
poste, et une seule pour toutes les versions annoncées d'ici à son prochain contact. La demande est notée sur le poste
(devices.recheck) : un poste éteint la trouve à son retour. Android n'est pas concerné, loco y compare lui-même."""
import datetime
import re

from . import fleet

KEEP_DAYS = 180                 # une version oubliée puis déclarée de nouveau ne coûte qu'une recherche
SETTLED_MINUTES = 30            # un inventaire reçu plus tard que cela après la demande a commencé après elle
_RELEASE_RE = re.compile(r"^(\D*?)\s*(\d+)(?:\.(\d+))?")
_TITLE_VERSION_RE = re.compile(r"\d+(?:\.\d+){2,}")


def _release(os_name):
    """Distribution et version qui partagent les mêmes dépôts : « debian gnu/linux 13 », « ubuntu 24.04 »."""
    m = _RELEASE_RE.match(str(os_name or "").strip().lower())
    if not m:
        return str(os_name or "").strip().lower()
    name, major, minor = m.groups()
    return f"{name} {major}" + (f".{minor}" if name == "ubuntu" and minor else "")


def _seen(dev, inv):
    """Ce que cet inventaire déclare : {(portée, nom, version)}."""
    updates = [u for u in inv.get("updates") or [] if isinstance(u, dict) and u.get("name")]
    if dev["os_family"] == "windows":
        found = set()
        for u in updates:
            # Le titre porte la version (Defender) et change avec la langue de Windows : l'identifiant passe avant lui.
            version = _TITLE_VERSION_RE.search(u["name"])
            found.add(("windows", u.get("id") or u["name"], version.group(0) if version else u.get("version") or ""))
        return found | {("winget", s["id"], s.get("latest") or "") for s in inv.get("software") or []
                        if isinstance(s, dict) and s.get("id")}
    if dev["os_family"] in ("debian", "rhel"):
        scope = "linux:" + _release(dev["os_name"])
        return {(scope, u["name"].split(":")[0], u.get("version") or "") for u in updates}
    return set()


def _maybe_older(installed, declared):
    """La version installée peut-elle être plus ancienne ? Dans le doute (« 1.0~rc1 » et « 1.0 »), oui : le poste tranche."""
    if installed == declared:
        return False
    a, b = fleet.version_key(installed), fleet.version_key(declared)
    size = min(len(a), len(b))
    return a[:size] <= b[:size]


def note(conn, dev, inv):
    """Retient ce que déclare cet inventaire ; renvoie les versions que personne n'avait encore déclarées."""
    now, fresh = fleet._now(), []
    for item in sorted(_seen(dev, inv)):
        if conn.execute("INSERT OR IGNORE INTO update_sightings (scope, name, version, seen_at) VALUES (?,?,?,?)",
                        (*item, now)).rowcount == 1:
            fresh.append(item)
    if fresh:
        limit = datetime.datetime.now() - datetime.timedelta(days=KEEP_DAYS)
        conn.execute("DELETE FROM update_sightings WHERE seen_at < ?", (limit.strftime("%Y-%m-%d %H:%M:%S"),))
    return fresh


def _concerned(other, fresh):
    """Ce poste a-t-il de quoi être concerné par l'une de ces versions, sans la déclarer déjà ?"""
    missing = set(fresh) - _seen(other, fleet.inventory(other))
    if any(scope == "windows" for scope, _, _ in missing):
        return True
    wanted = {name: version for scope, name, version in missing}
    if not wanted:
        return False
    data = fleet.software(other)
    if other["os_family"] == "windows":
        have = (data.get("winget") or {}).items()
    else:
        have = ((p.get("name"), p.get("version")) for p in data.get("packages") or [])
    return any(name in wanted and _maybe_older(version or "", wanted[name]) for name, version in have)


def share(conn, dev, fresh):
    """Note sur les autres postes concernés qu'une recherche est à refaire. Appelée hors transaction : lire les paquets
    d'un grand parc ne doit pas retenir les écritures des autres contacts."""
    if not fresh:
        return 0
    windows = dev["os_family"] == "windows"
    family = "os_family='windows'" if windows else "os_family IN ('debian', 'rhel')"
    ids = []
    for other in conn.execute("SELECT id, os_family, os_name, inventory FROM devices WHERE state='active' AND recheck='' "
                              f"AND last_scan!='' AND id!=? AND {family}", (dev["id"],)).fetchall():
        if not windows and _release(other["os_name"]) != _release(dev["os_name"]):
            continue
        if _concerned(other, fresh):
            ids.append(other["id"])
    if ids:
        conn.executemany("UPDATE devices SET recheck=? WHERE id=?", [(fleet._now(), i) for i in ids])
        conn.commit()
    return len(ids)


def inventoried(conn, dev):
    """Inventaire complet reçu : s'il a forcément commencé après la demande (poste éteint entre-temps), elle est remplie."""
    asked = fleet._ago(dev["recheck"]) if dev["recheck"] else None
    if asked is not None and asked > datetime.timedelta(minutes=SETTLED_MINUTES):
        conn.execute("UPDATE devices SET recheck='' WHERE id=?", (dev["id"],))


def request(conn, dev):
    """Au contact d'un poste : met en file la recherche demandée, dès qu'aucune autre action ne l'occupe."""
    if not dev["recheck"] or dev["state"] != "active" or fleet.agent_update_waits(dev):
        return
    waiting = conn.execute("SELECT action, state FROM device_commands WHERE device_id=? AND action NOT IN ('wake', 'agent-update') "
                           "AND (state IN ('sent', 'running') OR state='queued' AND (run_after='' OR run_after<=?))",
                           (dev["id"], fleet._now())).fetchall()
    if any(c["state"] != "queued" or c["action"] == "update" for c in waiting):
        return                  # occupé, ou sur le point de se mettre à jour : au contact suivant
    if not any(c["action"] == "scan" for c in waiting):
        fleet.queue(dev, "scan", {}, user="")          # sans auteur : demandée par loco lui-même
    conn.execute("UPDATE devices SET recheck='' WHERE id=?", (dev["id"],))
