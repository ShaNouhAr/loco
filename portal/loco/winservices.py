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

ACTIONS = {"start": "démarrer", "stop": "arrêter", "restart": "redémarrer"}
STARTUPS = {"auto": "automatique", "delayed": "automatique (début différé)", "manual": "manuel", "disabled": "désactivé"}
MANAGE = "remote.services_manage"
NAME = re.compile(r"[^/\\'\"\x00-\x1f]{1,256}\Z")     # comme l'agent : rien qui sorte de sa requête WMI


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
        out.update(action=header["action"], dependents=header.get("dependents") is True)
        return out, ("parc.service.action", ACTIONS[out["action"]] + " " + name +
                     (" et les services qui en dépendent" if out["dependents"] and out["action"] != "start" else ""))
    if op == "startup" and isinstance(header.get("mode"), str) and header["mode"] in STARTUPS:
        out["mode"] = header["mode"]
        return out, ("parc.service.demarrage", f"{name} en {STARTUPS[out['mode']]}")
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
    """Ce que la page peut proposer à ce compte : gérer ou non, et qui réserve le poste le cas échéant."""
    held = reservations.locked(dev) if can(MANAGE) else None
    return {"manage": can(MANAGE) and held is None, "reserved_by": held["owner"] if held is not None else ""}


def check(row, seq, encoded):
    """Paquet du navigateur à mettre en file, réécrit, une fois contrôlés les droits des modifications qu'il porte. Un
    paquet retransmis (déjà reçu) n'est ni rejoué ni inscrit une seconde fois."""
    if not encoded or str(seq) != str(row["input_seq"] + 1):
        return encoded                              # vide, déjà reçu ou hors d'ordre : _append l'écarte ou le refuse
    try:
        demands = [clean(header) for header in frames(base64.b64decode(encoded, validate=True))]
    except (ValueError, TypeError, binascii.Error):
        abort(400)
    for _demand, entry in demands:
        if entry is None:
            continue
        if not can(MANAGE) or reservations.locked({"id": row["device_id"]}) is not None:
            abort(403)
        audit(entry[0], f"{row['hostname']} : {entry[1]}", commit=False)
    data = b""
    for demand, _entry in demands:
        blob = json.dumps(demand).encode("ascii")
        data += struct.pack(">II", len(blob), 0) + blob
    return base64.b64encode(data).decode("ascii")
