"""Services Windows d'un poste (onglet « Services » de sa fiche) : contrôle de ce qu'un navigateur demande à l'agent.

La session « services » passe par le relais des sessions distantes, qui transmet d'ordinaire les octets sans les lire. Ici
le serveur lit chaque trame avant de la transmettre : le droit de consulter n'ouvre que les lectures ; démarrer, arrêter,
redémarrer un service ou changer son type de démarrage demande le droit de gérer, un poste qui n'est pas réservé par un
autre compte, et laisse une ligne au journal. Ce qui part vers l'agent est réécrit à partir des seuls champs contrôlés :
ce qui a été vérifié est exactement ce qui est exécuté. L'agent (RemoteServices.cs) refuse de son côté les services protégés."""
import base64
import binascii
import json
import re
import struct

from flask import abort

from . import reservations
from .auth import audit, can

ACTIONS = {"start": "démarrer", "stop": "arrêter", "restart": "redémarrer", "pause": "suspendre", "resume": "reprendre"}
RECOVERY = {"none": "ne rien faire", "restart": "redémarrer le service", "run": "lancer un programme", "reboot": "redémarrer le poste"}
STARTUPS = {"auto": "automatique", "delayed": "automatique (début différé)", "manual": "manuel", "disabled": "désactivé"}
MANAGE = "remote.services_manage"
# Ce que le gestionnaire des services permettrait de contourner : faire lancer un programme par Windows en SYSTEM vaut un
# terminal, et lui faire redémarrer le poste vaut le droit de le redémarrer.
RECOVERY_RIGHTS = {"run": "remote.terminal", "reboot": "fleet.reboot"}
ACCOUNT = re.compile(r"[^\x00-\x1f\"/\[\]:;|=,+*?<>]{1,256}\Z")
LINE = re.compile(r"[^\x00-\x1f]*\Z")
NAME = re.compile(r"[^/\\'\"\x00-\x1f]{1,256}\Z")     # comme l'agent : rien qui sorte de sa requête WMI


def _text(header, key, most, pattern=LINE):
    value = header.get(key, "")
    if not isinstance(value, str) or len(value) > most or not pattern.match(value):
        raise ValueError(key)
    return value


def _whole(header, key, least, most):
    value = header.get(key)
    if type(value) is not int or not least <= value <= most:
        raise ValueError(key)
    return value


def _logon(header, out):
    out.update(account=_text(header, "account", 256, ACCOUNT), password=_text(header, "password", 256),
               interact=header.get("interact") is True)
    return out, ("parc.service.compte", f"{out['service']} : {out['account']}"                # jamais le mot de passe
                 + (", interaction avec le bureau" if out["interact"] else ""))


def _recovery(header, out):
    actions = header.get("actions")
    if not isinstance(actions, list) or len(actions) != 3 or not all(isinstance(a, str) and a in RECOVERY for a in actions):
        raise ValueError("actions")
    out.update(actions=actions, reset=_whole(header, "reset", -1, 2**31 - 1), on_error=header.get("on_error") is True,
               restart_delay=_whole(header, "restart_delay", 0, 86400), reboot_delay=_whole(header, "reboot_delay", 0, 86400),
               command=_text(header, "command", 2000), message=_text(header, "message", 1000))
    return out, ("parc.service.recuperation", f"{out['service']} : " + ", puis ".join(RECOVERY[a] for a in actions)
                 + (f" ({out['command'][:250]})" if "run" in actions else ""))


def clean(header):
    """(demande réduite aux champs connus, ligne du journal ou None pour une lecture) ; ValueError si elle est mal formée."""
    op, name, out = header.get("op"), header.get("service"), {"id": header.get("id"), "op": header.get("op")}
    if type(out["id"]) is not int and not (isinstance(out["id"], str) and len(out["id"]) <= 40):
        raise ValueError("numéro invalide")
    if op == "list":
        return out, None
    if not isinstance(name, str) or not NAME.match(name):
        raise ValueError("nom de service invalide")
    out["service"] = name
    if op == "detail":
        return out, None
    if op == "control" and isinstance(header.get("action"), str) and header["action"] in ACTIONS:
        args = header.get("args") or []
        if not isinstance(args, list) or len(args) > 32 or (args and header["action"] != "start"):
            raise ValueError("args")
        args = [_text({"args": a}, "args", 500) for a in args]
        out.update(action=header["action"], dependents=header.get("dependents") is True)
        if args:
            out["args"] = args
        return out, ("parc.service.action", ACTIONS[out["action"]] + " " + name +
                     (" et les services qui en dépendent" if out["dependents"] and out["action"] in ("stop", "restart") else "") +
                     (" avec " + " ".join(args) if args else ""))
    if op == "startup" and isinstance(header.get("mode"), str) and header["mode"] in STARTUPS:
        out["mode"] = header["mode"]
        return out, ("parc.service.demarrage", f"{name} en {STARTUPS[out['mode']]}")
    if op == "logon":
        return _logon(header, out)
    if op == "recovery":
        return _recovery(header, out)
    raise ValueError("opération inconnue")


def frames(data):
    """En-têtes des trames d'un paquet. La page envoie des trames entières, sans données : tout le reste est refusé,
    sinon une demande coupée en deux paquets échapperait à cette lecture."""
    found = []
    while data:
        if len(data) < 8:
            raise ValueError("trame coupée")
        hlen, dlen = struct.unpack(">II", data[:8])
        if dlen or len(data) < 8 + hlen:
            raise ValueError("trame coupée")
        header = json.loads(data[8:8 + hlen].decode("utf-8"))
        if not isinstance(header, dict):
            raise ValueError("en-tête invalide")
        found.append(header)
        data = data[8 + hlen:]
    return found


def access(dev):
    """Ce que la page peut proposer à ce compte : gérer ou non, avec quelles récupérations, et qui réserve le poste."""
    held = reservations.locked(dev) if can(MANAGE) else None
    return {"manage": can(MANAGE) and held is None, "recovery": [a for a in RECOVERY if a not in RECOVERY_RIGHTS or can(RECOVERY_RIGHTS[a])],
            "reserved_by": held["owner"] if held is not None else ""}


def check(row, seq, encoded):
    """Paquet du navigateur à mettre en file, réécrit, une fois contrôlés les droits des modifications qu'il porte. Un
    paquet retransmis (déjà reçu) n'est ni rejoué ni inscrit une seconde fois."""
    if not encoded or str(seq) != str(row["input_seq"] + 1):
        return encoded                              # vide, déjà reçu ou hors d'ordre : _append l'écarte ou le refuse
    try:
        demands = [clean(header) for header in frames(base64.b64decode(encoded, validate=True))]
    except (ValueError, TypeError, binascii.Error):
        abort(400)
    for demand, entry in demands:
        if entry is None:
            continue
        needs = [MANAGE, *(RECOVERY_RIGHTS[a] for a in demand.get("actions", ()) if a in RECOVERY_RIGHTS)]
        if not all(can(right) for right in needs) or reservations.locked({"id": row["device_id"]}) is not None:
            abort(403)
        audit(entry[0], f"{row['hostname']} : {entry[1]}", commit=False)
    data = b""
    for demand, _entry in demands:
        blob = json.dumps(demand).encode("ascii")
        data += struct.pack(">II", len(blob), 0) + blob
    return base64.b64encode(data).decode("ascii")
