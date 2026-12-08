"""Adresses IP du parc : chaque adresse d'un poste reconnue, son adresse principale, le chemin par lequel loco le voit,
et le plan d'adressage (réseaux, adresses occupées, libres, en double, notées ; analyse du réseau du serveur).

Les agents 2.220 et plus décrivent leurs cartes (nom, type, adresses avec leur préfixe, IPv6 temporaires) ; pour les
plus anciens, seule la liste des adresses est connue et le genre de chacune est déduit de sa plage. L'intégration
Tailscale (facultative), quand elle est reliée, dit exactement quelles adresses sont des adresses Tailscale et quel
appareil du tailnet relaie un poste (routeur de sous-réseau).
"""
import concurrent.futures
import datetime
import functools
import ipaddress
import json
import os
import re
import socket
import threading
import time

from flask import abort, flash, redirect, render_template, request, url_for

from . import app, scope
from .auth import audit, can, login_required
from .db import db
from .i18n import L_, _

TYPES = ("wifi", "ethernet", "tunnel", "virtual", "mobile", "")
MAX_IFACES, MAX_ADDRESSES = 16, 16
TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")        # aussi la plage des opérateurs (CGNAT, RFC 6598)
TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
VIRTUAL_NAME = re.compile(r"docker|br-|veth|virbr|vboxnet|vmnet|cni|flannel|cali|lxc|lxd|podman|hyper-v|vethernet|wsl|virtualbox|vmware|vgate|dummy", re.I)
TUNNEL_NAME = re.compile(r"tailscale|tun|tap|wg|wireguard|zt|zerotier|vpn|ppp|ipsec|wintun", re.I)

# genre -> (libellé, ordre pour l'adresse principale : la plus petite gagne)
KINDS = {
    "lan": (L_("Réseau local"), 0),
    "tailscale": (L_("Tailscale"), 20),
    "vpn": (L_("VPN"), 30),
    "mobile": (L_("Données mobiles"), 40),
    "cgnat": (L_("Partagée (opérateur ou Tailscale)"), 45),
    "public": (L_("Publique"), 50),
    "ipv6": (L_("IPv6"), 60),
    "local6": (L_("IPv6 locale"), 70),
    "virtual": (L_("Virtuelle (Docker, machines virtuelles)"), 90),
}
PRIVATE_V4 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
SCAN_MIN_PREFIX = 22                 # analyse : réseaux de 1 024 adresses au plus
SCAN_WAIT = 2.5                      # secondes laissées aux réponses ARP
NOTE_MAX = 120
SCAN_KEEP_DAYS = 30


def _field(dev, key, default=""):
    try:
        value = dev[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


# --------------------------------------------------------------------------- ce que l'agent déclare

def clean(data):
    """Cartes déclarées par l'agent, prêtes à garder (JSON) ; None si l'agent n'en envoie pas (agent d'avant 2.220)."""
    raw = data.get("interfaces") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return None
    out = []
    for nic in raw[:MAX_IFACES]:
        if not isinstance(nic, dict):
            continue
        addresses, temporary = [], []
        for value in (nic.get("addresses") or [])[:MAX_ADDRESSES] if isinstance(nic.get("addresses"), list) else []:
            try:
                iface = ipaddress.ip_interface(str(value)[:50])
            except ValueError:
                continue
            ip = iface.ip
            if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
                continue
            addresses.append(str(iface) if "/" in str(value) else str(ip))
        for value in (nic.get("temporary") or [])[:MAX_ADDRESSES] if isinstance(nic.get("temporary"), list) else []:
            try:
                temporary.append(str(ipaddress.ip_address(str(value)[:45])))
            except ValueError:
                continue
        if addresses:
            kind = nic.get("type") if nic.get("type") in TYPES else ""
            out.append({"name": str(nic.get("name") or "")[:60], "type": kind, "addresses": addresses, "temporary": temporary})
    return json.dumps(out, ensure_ascii=False)


def interfaces(dev):
    try:
        found = json.loads(_field(dev, "ifaces") or "[]")
    except (TypeError, ValueError):
        return []
    return found if isinstance(found, list) else []


def classify(ip, nic="", ntype="", tailscale=frozenset()):
    """Genre d'une adresse : d'après la carte quand l'agent la décrit, sinon d'après sa plage."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "public"
    if str(addr) in tailscale or (addr.version == 6 and addr in TAILSCALE_V6):
        return "tailscale"
    if ntype == "virtual" or (not ntype and nic and VIRTUAL_NAME.search(nic)):
        return "virtual"
    tunnel = ntype == "tunnel" or (not ntype and nic and TUNNEL_NAME.search(nic))
    if addr.version == 4 and addr in TAILSCALE_V4:
        if "tailscale" in (nic or "").lower() or tunnel:
            return "tailscale"
        return "mobile" if ntype == "mobile" else "cgnat"
    if tunnel:
        return "vpn"
    if ntype == "mobile":
        return "mobile"
    if addr.version == 4:
        return "lan" if any(addr in n for n in PRIVATE_V4) else "public"
    return "local6" if addr in ipaddress.ip_network("fc00::/7") else "ipv6"


def addresses(dev, tailscale=frozenset()):
    """Adresses du poste, reconnues, les plus utiles d'abord : [{ip, prefix, network, nic, type, kind, label, temporary, seen}]."""
    seen_ip = _field(dev, "ip")
    found, known = [], set()
    for position, nic in enumerate(interfaces(dev)):
        temporary = set(nic.get("temporary") or [])
        for value in nic.get("addresses") or []:
            try:
                iface = ipaddress.ip_interface(value)
            except ValueError:
                continue
            ip = str(iface.ip)
            if ip in known:
                continue
            known.add(ip)
            prefix = iface.network.prefixlen if "/" in value else None
            found.append(_entry(ip, prefix, nic.get("name") or "", nic.get("type") or "", ip in temporary, seen_ip, tailscale, position))
    for position, ip in enumerate((_field(dev, "addresses") or "").split()):     # agent d'avant 2.220, ou au-delà de 16 cartes
        if ip not in known:
            known.add(ip)
            found.append(_entry(ip, None, "", "", False, seen_ip, tailscale, 100 + position))
    found.sort(key=lambda e: (_rank(e), e["order"]))
    return found


def _entry(ip, prefix, nic, ntype, temporary, seen_ip, tailscale, order):
    kind = classify(ip, nic, ntype, tailscale)
    try:
        version = ipaddress.ip_address(ip).version
    except ValueError:
        version = 4
    network = ""
    if prefix is not None and version == 4:
        network = str(ipaddress.ip_interface(f"{ip}/{prefix}").network)
    return {"ip": ip, "prefix": prefix, "network": network, "nic": nic, "type": ntype, "kind": kind,
            "label": str(KINDS[kind][0]), "temporary": temporary, "seen": ip == seen_ip, "version": version, "order": order}


def _rank(e):
    base = KINDS[e["kind"]][1]
    if e["kind"] == "lan" and e["type"] not in ("wifi", "ethernet"):
        base += 1                    # carte inconnue (agent ancien) : après le Wi-Fi ou l'Ethernet déclarés
    if e["version"] == 6 and e["kind"] not in ("ipv6", "local6", "virtual"):
        base += 5                    # l'IPv4 d'abord, pour un même genre
    if e["temporary"]:
        base += 15
    return base


def main_address(dev, tailscale=frozenset()):
    """Adresse à afficher : celle par laquelle loco voit le poste s'il la déclare (hors carte virtuelle), sinon la plus
    utile — l'IPv4 du réseau local avant Tailscale, un VPN, les données mobiles, puis l'IPv6 ; jamais un pont Docker ni
    une IPv6 temporaire s'il y a mieux. Gardée en mémoire tant que les adresses du poste ne changent pas : la liste du
    parc la demande pour chaque poste à chaque actualisation."""
    return _main_address(_field(dev, "ip"), _field(dev, "addresses"), _field(dev, "ifaces"), tailscale)


@functools.lru_cache(maxsize=8192)
def _main_address(ip, declared, ifaces, tailscale):
    found = addresses({"ip": ip, "addresses": declared, "ifaces": ifaces}, tailscale)
    seen = next((e for e in found if e["seen"]), None)
    if seen and seen["kind"] != "virtual":
        return seen["ip"]
    return found[0]["ip"] if found else ip


def reached_via(dev, others=(), nodes=()):
    """Quand loco voit le poste depuis une adresse qu'il ne déclare pas : qui est entre les deux. None sinon.
    others : postes du parc (pour reconnaître un poste qui sert de routeur) ; nodes : appareils du tailnet."""
    ip = _field(dev, "ip")
    if not ip or ip in (_field(dev, "addresses") or "").split() or any(ip == e["ip"] for e in addresses(dev)):
        return None
    for node in nodes:
        if ip in node.get("endpoint_ips", ()):
            return {"ip": ip, "kind": "tailscale", "name": node.get("host") or node.get("name"),
                    "routes": node.get("enabled") or node.get("advertised") or []}
    for other in others:
        if other["id"] != _field(dev, "id", 0) and ip in (_field(other, "addresses") or "").split():
            return {"ip": ip, "kind": "device", "device": other}
    return {"ip": ip, "kind": "nat"}


# --------------------------------------------------------------------------- plan d'adressage

def _network_of(entry):
    """Réseau IPv4 d'une adresse du réseau local : celui que déclare la carte, sinon le /24 (supposé)."""
    if entry["network"] and 16 <= (entry["prefix"] or 0) <= 30:
        return entry["network"], False
    return str(ipaddress.ip_network(f"{entry['ip']}/24", strict=False)), True


def server_addresses():
    """[(interface, adresse/préfixe)] IPv4 du serveur loco, hors interfaces virtuelles et boucle locale. Dans l'image
    Docker, le réseau du conteneur n'est pas celui des postes : rien."""
    from . import config, wake
    found = []
    if config.CONTAINER:
        return found
    try:
        for name, value in wake._list_server_addresses():
            iface = ipaddress.ip_interface(value)
            if iface.ip.is_loopback or wake.NOT_BROADCAST.match(name):
                continue
            found.append((name, str(iface)))
    except Exception:
        pass
    return found


def plan(devices, tailscale=frozenset(), whole=True, conn=None):
    """Réseaux du parc et de ce serveur, et pour chacun les adresses connues : {réseau: {...}} trié."""
    conn = conn or db()
    nets = {}

    def net(cidr, assumed=False):
        network = ipaddress.ip_network(cidr)
        found = nets.setdefault(str(network), {"network": str(network), "obj": network, "assumed": assumed, "rows": {},
                                               "server": False})
        found["assumed"] = found["assumed"] and assumed
        return found

    def row(found, ip):
        return found["rows"].setdefault(ip, {"ip": ip, "devices": [], "server": False, "host": None, "note": "", "nics": []})

    others = []
    for dev in devices:
        for e in addresses(dev, tailscale):
            if e["kind"] != "lan" or e["version"] != 4:
                if e["kind"] in ("tailscale", "vpn", "mobile", "cgnat", "public", "ipv6", "local6"):
                    others.append((e, dev))
                continue
            cidr, assumed = _network_of(e)
            r = row(net(cidr, assumed), e["ip"])
            r["devices"].append(dev)
            r["nics"].append(e["nic"])
    for name, value in server_addresses():
        iface = ipaddress.ip_interface(value)
        if iface.version != 4 or not any(iface.ip in n for n in PRIVATE_V4) or iface.network.prefixlen < 16:
            continue
        found = net(str(iface.network))
        found["server"] = True
        found["server_nic"] = name
        row(found, str(iface.ip))["server"] = True
    hosts, notes = {}, {}
    if whole:
        for h in conn.execute("SELECT * FROM ip_hosts"):
            hosts[h["address"]] = h
        for n in conn.execute("SELECT * FROM ip_notes"):
            notes[n["address"]] = n
        for ip in list(hosts) + list(notes):
            addr = ipaddress.ip_address(ip)
            for found in nets.values():
                if addr in found["obj"]:
                    r = row(found, ip)
                    r["host"] = hosts.get(ip)
                    r["note"] = notes[ip]["label"] if ip in notes else ""
    scanned = scan_state(conn) if whole else {}
    out = []
    for found in sorted(nets.values(), key=lambda n: (not n["server"], n["obj"])):
        rows = sorted(found["rows"].values(), key=lambda r: ipaddress.ip_address(r["ip"]))
        for r in rows:
            # Deux postes en ligne sur la même adresse : conflit. Un poste hors ligne qui la déclarait l'a peut-être
            # rendue (bail DHCP passé à un autre) : il est seulement signalé comme ancien.
            online = {d["id"] for d in r["devices"] if _online(d)}
            r["conflict"] = len(online) > 1
            r["stale"] = {d["id"] for d in r["devices"] if d["id"] not in online}
        size = found["obj"].num_addresses - (2 if found["obj"].prefixlen <= 30 else 0)
        used = len(rows)
        free = _free_ranges(found["obj"], {r["ip"] for r in rows}) if found["obj"].prefixlen >= SCAN_MIN_PREFIX else []
        found.update(rows=rows, size=size, used=used, free_count=max(0, size - used), free=free,
                     conflicts=sum(1 for r in rows if r["conflict"]),
                     scan=scanned.get(found["network"]), scannable=whole and found["server"] and scan_possible(found["obj"]))
        out.append(found)
    other_rows = {}
    for e, dev in others:
        if e["temporary"]:
            continue                 # IPv6 de vie privée : elle change sans cesse, le poste n'y est pas joignable
        r = other_rows.setdefault(e["ip"], {"ip": e["ip"], "kind": e["kind"], "label": e["label"], "devices": [], "temporary": e["temporary"]})
        r["devices"].append(dev)
    groups = {}
    for r in sorted(other_rows.values(), key=lambda r: (KINDS[r["kind"]][1], ipaddress.ip_address(r["ip"]).version, ipaddress.ip_address(r["ip"]))):
        groups.setdefault(r["kind"], {"kind": r["kind"], "label": r["label"], "rows": []})["rows"].append(r)
    return out, list(groups.values())


def _online(dev):
    from . import fleet
    return fleet.is_online(dev)


def _free_ranges(network, used, limit=12):
    """Plages libres d'un réseau (adresses sans poste, sans hôte vu à l'analyse, sans note) : [(début, fin, nombre)]."""
    ranges, start, last, count = [], None, None, 0
    for host in network.hosts():
        if str(host) in used:
            if start is not None:
                ranges.append((str(start), str(last), count))
                start = None
            continue
        if start is None:
            start, count = host, 0
        last, count = host, count + 1
    if start is not None:
        ranges.append((str(start), str(last), count))
    return ranges[:limit]


# --------------------------------------------------------------------------- analyse du réseau du serveur

_scan_lock = threading.Lock()
ARP = "/proc/net/arp"


def scan_possible(network):
    return (os.path.exists(ARP) and network.version == 4 and network.prefixlen >= SCAN_MIN_PREFIX
            and any(network.subnet_of(n) for n in PRIVATE_V4))


def scan_state(conn=None):
    try:
        found = json.loads(((conn or db()).execute("SELECT value FROM settings WHERE key='ip_scan'").fetchone() or ["{}"])[0])
    except (TypeError, ValueError):
        found = {}
    return found if isinstance(found, dict) else {}


def _arp_table():
    """{adresse IPv4 : adresse MAC} des voisins qui ont répondu (entrées complètes de la table ARP du noyau)."""
    found = {}
    try:
        with open(ARP, encoding="ascii", errors="replace") as f:
            next(f, None)
            for line in f:
                fields = line.split()
                if len(fields) >= 4 and int(fields[2], 16) & 0x2 and fields[3] != "00:00:00:00:00:00":
                    found[fields[0]] = fields[3].lower()
    except (OSError, ValueError):
        pass
    return found


def _probe(network, own):
    """Un datagramme vers chaque adresse : le noyau demande l'adresse MAC de chacune (ARP). Aucun privilège nécessaire ;
    les appareils présents répondent à l'ARP même quand leur pare-feu ignore le ping."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        for host in network.hosts():
            if str(host) == own:
                continue
            try:
                sock.sendto(b"loco", (str(host), 9))
            except OSError:
                time.sleep(0.002)


def _names(ips):
    def name(ip):
        try:
            return ip, socket.gethostbyaddr(ip)[0][:120]
        except (OSError, UnicodeError):
            return ip, ""
    out = {}
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        futures = [pool.submit(name, ip) for ip in ips]
        for fut in concurrent.futures.as_completed(futures, timeout=30):
            try:
                ip, value = fut.result()
                out[ip] = value
            except Exception:
                pass
    return out


def scan(network, own=""):
    """Analyse un réseau du serveur : appareils présents (adresse, MAC, nom DNS). Garde le résultat et le renvoie."""
    network = ipaddress.ip_network(network)
    if not scan_possible(network):
        raise ValueError(_("Ce réseau ne peut pas être analysé depuis ce serveur."))
    if not _scan_lock.acquire(blocking=False):
        raise ValueError(_("Une analyse est déjà en cours."))
    try:
        started = time.time()
        for _round in range(2):
            _probe(network, own)
            time.sleep(SCAN_WAIT / 2)
        time.sleep(SCAN_WAIT / 2)
        alive = {ip: mac for ip, mac in _arp_table().items() if ipaddress.ip_address(ip) in network}
        try:
            names = _names(list(alive))
        except concurrent.futures.TimeoutError:
            names = {}
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn = db()
        with conn:
            for ip, mac in alive.items():
                conn.execute("INSERT INTO ip_hosts (address, network, mac, name, seen_at) VALUES (?,?,?,?,?) "
                             "ON CONFLICT(address) DO UPDATE SET network=excluded.network, mac=excluded.mac, "
                             "name=CASE WHEN excluded.name!='' THEN excluded.name ELSE ip_hosts.name END, seen_at=excluded.seen_at",
                             (ip, str(network), mac, names.get(ip, ""), now))
            limit = (datetime.datetime.now() - datetime.timedelta(days=SCAN_KEEP_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("DELETE FROM ip_hosts WHERE seen_at<?", (limit,))
            state = scan_state(conn)
            state[str(network)] = {"at": now, "found": len(alive), "seconds": round(time.time() - started, 1)}
            conn.execute("INSERT INTO settings (key, value) VALUES ('ip_scan', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (json.dumps(state),))
        return len(alive)
    finally:
        _scan_lock.release()


# --------------------------------------------------------------------------- pages

def _tailscale():
    """(adresses Tailscale connues, appareils du tailnet) si l'intégration est active et reliée."""
    from . import features
    if not features.enabled("tailscale"):
        return frozenset(), []
    from . import tailscale
    nodes = tailscale.nodes()
    return frozenset(ip for n in nodes for ip in n.get("addresses", [])), nodes


def routers():
    """{adresse : nom} des routeurs de sous-réseau Tailscale, d'après les adresses d'où ils joignent le réseau."""
    _ips, nodes = _tailscale()
    return {ip: n.get("host") or n.get("name") for n in nodes if n.get("advertised") or n.get("enabled")
            for ip in n.get("endpoint_ips", ())}


def device_view(dev):
    """Bloc « Adresses IP » de la fiche d'un poste."""
    ts_ips, nodes = _tailscale()
    others = db().execute("SELECT id, hostname, label, addresses FROM devices WHERE state='active' AND id!=?",
                          (dev["id"],)).fetchall()
    found = addresses(dev, ts_ips)
    node = None
    if nodes:
        from . import tailscale
        node = tailscale.node_for(dev, nodes)
    return {"addresses": found, "main": main_address(dev, ts_ips), "via": reached_via(dev, others, nodes), "node": node,
            "described": bool(interfaces(dev))}


def visible_devices(conn=None):
    return (conn or db()).execute("SELECT * FROM devices WHERE state='active'" + scope.sql() + " ORDER BY hostname").fetchall()


@app.route("/fleet/ip")
@login_required
def fleet_ip():
    conn = db()
    whole = scope.whole()
    ts_ips, nodes = _tailscale()
    devices = visible_devices(conn)
    networks, others = plan(devices, ts_ips, whole, conn)
    by_mac = {}
    if whole:
        from . import wake
        for dev in devices:
            for card in wake.info(dev).get("cards") or []:
                if card.get("mac"):
                    by_mac[card["mac"].lower()] = dev
    total = sum(n["used"] for n in networks)
    conflicts = sum(n["conflicts"] for n in networks)
    ts_rows = []
    if nodes:
        from . import tailscale
        for node in sorted(nodes, key=lambda n: _ip_key(next((a for a in n["addresses"] if ":" not in a), ""))):
            v = tailscale.view(node)
            dev = next((d for d in devices if tailscale.node_for(d, [node])), None)
            ts_rows.append({"node": node, "v4": v["v4"], "v6": v["v6"], "dev": dev})
    return render_template("fleet_ip.html", networks=networks, others=others, nodes=nodes, ts_rows=ts_rows, whole=whole, by_mac=by_mac,
                           total=total, conflicts=conflicts, manage=whole and can("fleet.addresses"), note_max=NOTE_MAX,
                           scan_min=SCAN_MIN_PREFIX)


@app.route("/fleet/ip/scan", methods=["POST"])
@login_required
def fleet_ip_scan():
    if not scope.whole():
        abort(403)
    network = request.form.get("network", "")
    own = ""
    try:
        target = ipaddress.ip_network(network)
        for _name, value in server_addresses():
            iface = ipaddress.ip_interface(value)
            if iface.network == target:
                own = str(iface.ip)
        if not own:
            raise ValueError(_("Ce réseau n'est pas un réseau de ce serveur."))
        count = scan(target, own)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("fleet_ip"))
    audit("parc.adresses.analyse", f"{target} : {count}")
    flash(_("%(n)s appareils répondent sur %(network)s.", n=count, network=str(target)), "ok")
    return redirect(url_for("fleet_ip") + "#net-" + str(target).replace(".", "-").replace("/", "-"))


@app.route("/fleet/ip/note", methods=["POST"])
@login_required
def fleet_ip_note():
    if not scope.whole():
        abort(403)
    try:
        address = str(ipaddress.ip_address(request.form.get("address", "").strip()))
    except ValueError:
        flash(_("Adresse IP invalide."), "error")
        return redirect(url_for("fleet_ip"))
    label = " ".join(request.form.get("label", "").split())[:NOTE_MAX]
    conn = db()
    with conn:
        if label:
            conn.execute("INSERT INTO ip_notes (address, label, updated_by, updated_at) VALUES (?,?,?,?) "
                         "ON CONFLICT(address) DO UPDATE SET label=excluded.label, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                         (address, label, _user(), datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        else:
            conn.execute("DELETE FROM ip_notes WHERE address=?", (address,))
    audit("parc.adresses.note", f"{address} : {label or '(retirée)'}")
    flash(_("Note enregistrée pour %(ip)s.", ip=address) if label else _("Note retirée pour %(ip)s.", ip=address), "ok")
    anchor = request.form.get("anchor", "")
    return redirect(url_for("fleet_ip") + ("#" + anchor if re.fullmatch(r"[a-z0-9-]{1,40}", anchor) else ""))


def _ip_key(value):
    try:
        return (0, ipaddress.ip_address(value))
    except ValueError:
        return (1, ipaddress.ip_address("0.0.0.0"))


def _user():
    from flask import g
    user = g.get("user")
    return (user["username"] if user else "")[:100]
