#!/usr/bin/env python3
"""loco-client @VERSION@ : agent loco des postes Linux (Debian, Ubuntu, Rocky Linux, AlmaLinux, RHEL).

Lancé toutes les deux minutes par loco-client.timer (root). Contacte le serveur loco avec son identifiant et son
jeton (indépendants de l'adresse IP du poste), envoie l'inventaire des mises à jour et exécute les actions
demandées depuis le portail : inventaire, mise à jour, passage à la version majeure suivante (Debian, Ubuntu, Fedora),
redémarrage, retrait de l'agent. Terminal interactif séparé, réservé aux administrateurs du portail.
  loco-client run                         contact du serveur (service)
  loco-client os-upgrade                  mise à niveau du système demandée par loco (lancée par l'agent, hors de lui)
  loco-client enroll --server URL[,URL…] --key CLÉ      (ou la clé dans LOCO_ENROLL_KEY, sans --key ; adresses essayées dans l'ordre)
  loco-client status
  loco-client remove                      retrait local (le poste reste à oublier dans le portail)
Bibliothèque standard de Python uniquement ; autorité du serveur épinglée (/etc/loco-client/ca.crt).
"""

import array
import base64
import ctypes
import datetime
import errno
import fcntl
import glob
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import platform
import pty
import pwd
import re
import select
import shlex
import shutil
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib

VERSION = "@VERSION@"
CONSOLE_LIB = "@CONSOLE_LIB@"
# Fichiers du repli hors du réseau de loco, les mêmes que ceux de setup.sh et rpm/setup.sh (base64, mis par le portail).
APT_DETECT = "@APT_DETECT@"
DNF_PLUGIN = "@DNF_PLUGIN@"
ETC = "/etc/loco-client"
CONFIG = os.path.join(ETC, "client.json")
CA = os.path.join(ETC, "ca.crt")
STATE = "/var/lib/loco-client/state.json"
# Action en cours (cause dite à loco si le poste ou l'agent s'arrête pendant qu'elle tourne) et comptes rendus pas encore
# remis (réseau coupé au moment de les rendre) : sur le disque, rendus au contact suivant.
CURRENT = "/var/lib/loco-client/current.json"
RESULTS = "/var/lib/loco-client/results.json"
LOCK = "/run/loco-client.lock"
PROGRAM = "/usr/local/lib/loco-client/loco-client.py"
CHECKIN = 120                   # cadence de contact au repos (secondes) ; le serveur peut demander plus court
ACTIVE_MAX = 600                # durée max d'une fenêtre de contacts rapprochés avant de rendre la main à la minuterie
UNITS = ("/etc/systemd/system/loco-client.service", "/etc/systemd/system/loco-client.timer",
         "/etc/systemd/system/loco-client-remote.service")
OUTPUT_LIMIT = 60000
ENV = dict(os.environ, LC_ALL="C", LANG="C", DEBIAN_FRONTEND="noninteractive")


def _system_lang():
    """Langue du poste : variables d'environnement, sinon le fichier de locale du système (service sans LANG)."""
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(var)
        if val:
            return val
    for path in ("/etc/default/locale", "/etc/locale.conf"):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    for var in ("LC_ALL=", "LC_MESSAGES=", "LANG="):
                        if line.strip().startswith(var):
                            return line.strip()[len(var):].strip().strip('"')
        except OSError:
            pass
    return ""


def _lang():
    value = _system_lang().lower()
    if value.startswith("fr"):
        return "fr"
    if value.startswith("es"):
        return "es"
    return "en"


LANG = _lang()


def t(fr, en, es=None):
    """Texte vu par l'admin ou l'utilisateur du poste, dans la langue du poste (anglais par défaut)."""
    if LANG == "fr":
        return fr
    if LANG == "es":
        return es if es is not None else en
    return en



def log(text):
    print(f"loco-client : {text}", flush=True)


def load(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {} if default is None else default


def save(path, data, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- serveur

def context():
    ctx = ssl.create_default_context(cafile=CA if os.path.isfile(CA) else None)
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    else:  # Python 3.6 livré avec Rocky / RHEL 8
        ctx.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    return ctx


def call(server, path, data, token=None, timeout=60):
    body = json.dumps(data).encode()
    headers = {"Content-Type": "application/json", "User-Agent": f"loco-client/{VERSION}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(server.rstrip("/") + path, data=body, headers=headers, method="POST")
    # Le serveur loco est sur le réseau local : pas de proxy, même si le poste en utilise un.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context()))
    with opener.open(req, timeout=timeout) as r:
        return json.load(r)


SERVER_RE = re.compile(r"^https://[A-Za-z0-9.\[\]:-]+(:[0-9]{1,5})?$")
SYS_NET = "/sys/class/net"
SIOCETHTOOL, ETHTOOL_GWOL, ETHTOOL_SWOL, WAKE_MAGIC = 0x8946, 5, 6, 0x20
VPN_NIC = re.compile(r"(tun|tap|wg|tailscale|zt)")      # pas de diffusion possible
WAKE_MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
VIRTUAL_NIC = re.compile(r"(docker|br-|veth|virbr|vboxnet|vmnet|cni|flannel|cali|lxc|lxd|podman)")     # conteneurs et machines virtuelles
SOURCE_FILES = ("/etc/apt/sources.list.d/loco*.sources", "/etc/apt/sources.list.d/loco*.list", "/etc/yum.repos.d/loco*.repo",
                "/etc/apt/apt.conf.d/01loco-proxy", "/etc/apt/apt.conf.d/02loco-https-relay",
                "/usr/local/lib/loco-cache/apt-proxy", "/usr/local/lib/loco-cache/apt-relay")


def known_servers(conf):
    """Adresse habituelle du serveur, puis celles qu'il a annoncées (changement d'adresse prévu)."""
    out = []
    for url in [conf.get("server", "")] + list(conf.get("servers") or []):
        url = url.rstrip("/") if isinstance(url, str) else ""
        if SERVER_RE.match(url) and url not in out:
            out.append(url)
    return out[:8]


def _url_host(url):
    netloc = urllib.parse.urlsplit(url).netloc
    host, _, port = netloc.rpartition(":")
    return host if host and port.isdigit() else netloc


def _moved(text, old, new):
    """Texte d'un fichier de dépôt ou de proxy loco une fois le serveur passé de l'adresse old à new.
    Une IP qui change touche aussi les adresses HTTP et le cache APT, sur leurs propres ports."""
    text = text.replace(old + "/", new + "/")
    before, after = _url_host(old), _url_host(new)
    if before != after:
        text = re.sub(r"(https?://)" + re.escape(before) + r"(?=[:/\"\s]|$)", lambda m: m.group(1) + after, text, flags=re.M)
        text = text.replace("Proxy::" + before + ' "', "Proxy::" + after + ' "')
    return text


def follow_sources(old, new):
    """Les dépôts et le proxy APT installés par loco portent l'adresse du serveur : ils la suivent quand l'agent en change."""
    old, new = old.rstrip("/"), new.rstrip("/")
    for pattern in SOURCE_FILES:
        for path in glob.glob(pattern):
            try:
                with open(path) as f:
                    text = f.read()
                moved = _moved(text, old, new)
                if moved != text:
                    with open(path + ".loco-new", "w") as f:
                        f.write(moved)
                    shutil.copymode(path, path + ".loco-new")
                    os.replace(path + ".loco-new", path)
            except OSError as e:
                log(t(f"source {path} non mise à jour : {e}", f"source {path} not updated: {e}", f"origen {path} no actualizado: {e}"))
    if not shutil.which("flatpak"):
        return
    try:
        remotes = subprocess.run(["flatpak", "remotes", "--system", "--columns=name,url"], capture_output=True, text=True, timeout=60).stdout
        for name, _, url in (line.partition("\t") for line in remotes.splitlines()):
            moved = _moved(url, old, new)
            if moved != url:
                subprocess.run(["flatpak", "remote-modify", "--system", name, "--url=" + moved], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        log(t(f"dépôts Flatpak non mis à jour : {e}", f"Flatpak remotes not updated: {e}", f"repositorios Flatpak no actualizados: {e}"))


def checkin(conf, data):
    """Contact du serveur. Si son adresse habituelle ne répond plus (réseau, certificat), les adresses annoncées
    sont essayées ; la première qui répond avec un certificat de l'autorité loco épinglée devient l'adresse du poste."""
    data["servers"] = known_servers(conf)
    # Actions reçues que l'agent traite encore : seulement une mise à niveau du système, qui tourne hors de l'agent
    # (« holding » posé par l'appelant). Le reste, il l'exécute avant le contact suivant, et un seul agent tourne à la
    # fois (verrou). Le serveur sait ainsi qu'une action notée « transmise » n'a jamais démarré (réponse perdue, agent
    # ou poste arrêté avant de la lire) et la transmet de nouveau.
    data["holding"] = [h for h in data.get("holding") or [] if isinstance(h, int)]
    failure = None
    for server in data["servers"]:
        try:
            answer = call(server, "/agent/api/checkin", data, conf["token"])
        except urllib.error.HTTPError:
            raise                           # le serveur a répondu : ce n'est pas une question d'adresse
        except (OSError, ValueError) as e:
            failure = failure or e
            continue
        announced = [u.rstrip("/") for u in answer.get("servers") or [] if isinstance(u, str) and SERVER_RE.match(u.rstrip("/"))][:8]
        if server != conf["server"]:
            follow_sources(conf["server"], server)
            log(t(f"serveur joint à sa nouvelle adresse : {server} (au lieu de {conf['server']})", f"server reached at its new address: {server} (instead of {conf['server']})", f"servidor contactado en su nueva dirección: {server} (en lugar de {conf['server']})"))
        if server != conf["server"] or (announced and announced != conf.get("servers")):
            conf["server"] = server
            if announced:
                conf["servers"] = announced
            save(CONFIG, conf)
        return answer
    raise failure or OSError(t("aucune adresse de serveur connue", "no known server address", "ninguna dirección de servidor conocida"))


def download(server, path, timeout=120):
    req = urllib.request.Request(server.rstrip("/") + path, headers={"User-Agent": f"loco-client/{VERSION}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context()))
    with opener.open(req, timeout=timeout) as r:
        return r.read()


# --------------------------------------------------------------------------- poste

def os_release():
    info = {}
    try:
        with open("/etc/os-release") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                info[k] = v.strip('"')
    except OSError:
        pass
    return info


def family():
    if shutil.which("apt-get"):
        return "debian"
    if shutil.which("dnf") or shutil.which("yum"):
        return "rhel"
    return ""


def addresses():
    """Adresses du poste, la principale d'abord : interface de la route par défaut, interfaces virtuelles en dernier, IPv4 avant IPv6."""
    found = []

    def ip(*args):
        return subprocess.run(("ip",) + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=10).stdout
    try:
        route = ip("route", "show", "default").split()
        main = route[route.index("dev") + 1] if "dev" in route[:-1] else ""
        for line in ip("-o", "addr", "show", "scope", "global").splitlines():
            fields = line.split()
            if len(fields) > 3 and fields[2] in ("inet", "inet6"):
                nic = fields[1].split("@")[0]
                found.append((0 if nic == main else 2 if VIRTUAL_NIC.match(nic) else 1, fields[2] != "inet", fields[3].split("/")[0]))
    except (OSError, subprocess.SubprocessError):
        pass
    return [f[2] for f in sorted(found, key=lambda f: f[:2])][:16]


def interfaces():
    """Cartes réseau du poste et leurs adresses (avec la longueur du préfixe), pour que loco les reconnaisse : réseau
    local, Tailscale ou autre VPN, Docker et machines virtuelles, données mobiles. Les adresses IPv6 temporaires (vie
    privée) sont signalées : elles changent souvent et ne servent pas à joindre le poste."""
    found = {}
    try:
        out = subprocess.run(("ip", "-o", "addr", "show", "scope", "global"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    for line in out.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[2] not in ("inet", "inet6"):
            continue
        nic = fields[1].split("@")[0]
        entry = found.setdefault(nic, {"name": nic, "type": _nic_type(nic), "addresses": [], "temporary": []})
        if len(entry["addresses"]) < 16:
            entry["addresses"].append(fields[3])
            if fields[2] == "inet6" and "temporary" in fields[4:]:
                entry["temporary"].append(fields[3].split("/")[0])
    return list(found.values())[:16]


def _nic_type(nic):
    if VIRTUAL_NIC.match(nic):
        return "virtual"
    if VPN_NIC.match(nic) or _sys_net(nic, "type") in ("65534", "776"):
        return "tunnel"
    if re.match(r"(wwan|wwp|ppp)", nic):
        return "mobile"
    base = os.path.join(SYS_NET, nic)
    if os.path.exists(os.path.join(base, "wireless")) or os.path.exists(os.path.join(base, "phy80211")):
        return "wifi"
    if os.path.exists(os.path.join(base, "device")) and _sys_net(nic, "type") == "1":
        return "ethernet"
    return ""


def local_networks():
    """Adresses IPv4 du poste par interface : {"eth0": ["192.168.1.5/24"]}."""
    found = {}
    try:
        out = subprocess.run(("ip", "-o", "-4", "addr", "show", "scope", "global"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, timeout=10).stdout
        for line in out.splitlines():
            fields = line.split()
            if len(fields) > 3 and fields[2] == "inet":
                found.setdefault(fields[1].split("@")[0], []).append(fields[3])
    except (OSError, subprocess.SubprocessError):
        pass
    return found


def _sys_net(nic, name):
    try:
        with open(os.path.join(SYS_NET, nic, name), encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, ValueError):
        return ""                               # « carrier » n'est pas lisible sur une interface arrêtée


def _ethtool_wol(nic, command, options=0):
    """(modes gérés, modes actifs) de la carte, sans dépendre de la commande ethtool."""
    info = array.array("B", struct.pack("III8s", command, 0, options, b""))
    request = struct.pack("16sP", nic.encode()[:15], info.buffer_info()[0]).ljust(40, b"\0")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        fcntl.ioctl(sock.fileno(), SIOCETHTOOL, request)
    return struct.unpack_from("II", info, 4)


def wol_state(nic):
    """Réveil par paquet magique de cette carte : on, off, none (non géré), vide si illisible."""
    try:
        supported, enabled = _ethtool_wol(nic, ETHTOOL_GWOL)
    except OSError as e:
        return "none" if e.errno == errno.EOPNOTSUPP else ""
    return "on" if enabled & WAKE_MAGIC else "off" if supported & WAKE_MAGIC else "none"


def set_wol(nic, enable):
    """Active ou coupe le réveil par paquet magique sur cette carte ; renvoie l'erreur, vide si tout va bien."""
    try:
        supported, enabled = _ethtool_wol(nic, ETHTOOL_GWOL)
        wanted = enabled | WAKE_MAGIC if enable else enabled & ~WAKE_MAGIC
        if not supported & WAKE_MAGIC or wanted == enabled:
            return ""
        _ethtool_wol(nic, ETHTOOL_SWOL, wanted)
        supported, enabled = _ethtool_wol(nic, ETHTOOL_GWOL)
        if bool(enabled & WAKE_MAGIC) != bool(enable):
            return t("le pilote n'a pas pris le réglage", "the driver did not take the setting", "el controlador no ha aplicado el ajuste")
    except OSError as e:
        return e.strerror or str(e)
    if enable:                                  # certaines cartes USB demandent aussi l'autorisation du périphérique
        try:
            with open(os.path.join(SYS_NET, nic, "device", "power", "wakeup"), "w", encoding="utf-8") as f:
                f.write("enabled")
        except OSError:
            pass
    return ""


def _set_wake(enabled, state):
    errors = []
    for card in network_cards({}):
        if card["kind"] == "ethernet" and card["wol"] != "none":
            problem = set_wol(card["name"], enabled)
            if problem:
                errors.append(f"{card['name']} : {problem}")
    state["wake_error"] = " ; ".join(errors)[:200]


def reapply_wake(state):
    """Avant d'annoncer l'état des cartes : un redémarrage le remet souvent à zéro sous Linux, et ce premier contact doit dire la vérité."""
    if isinstance(state.get("wake_enabled"), bool):
        _set_wake(state["wake_enabled"], state)


def apply_wake(answer, state):
    """Réveil demandé depuis le portail : appliqué tout de suite, et retenu pour les contacts suivants."""
    policy = answer.get("wake")
    if not isinstance(policy, dict) or not isinstance(policy.get("enabled"), bool):
        state.pop("wake_error", None)
        state.pop("wake_enabled", None)
        return
    state["wake_enabled"] = policy["enabled"]
    _set_wake(policy["enabled"], state)


def network_cards(networks):
    """Cartes physiques (Ethernet, Wi-Fi), branchées ou non : le réveil à distance dépend de ce qu'elles sont à l'extinction."""
    cards = []
    try:
        names = sorted(os.listdir(SYS_NET))
    except OSError:
        return cards
    for nic in names:
        base = os.path.join(SYS_NET, nic)
        if nic == "lo" or VIRTUAL_NIC.match(nic) or not os.path.exists(os.path.join(base, "device")) or _sys_net(nic, "type") != "1":
            continue
        wifi = os.path.exists(os.path.join(base, "wireless")) or os.path.exists(os.path.join(base, "phy80211"))
        master = os.path.basename(os.path.realpath(os.path.join(base, "master"))) if os.path.exists(os.path.join(base, "master")) else ""
        cards.append({"name": nic, "mac": _sys_net(nic, "address").lower(), "kind": "wifi" if wifi else "ethernet", "up": _sys_net(nic, "carrier") == "1",
                      "usb": "usb" in os.path.realpath(os.path.join(base, "device", "subsystem")), "wol": "" if wifi else wol_state(nic),
                      "networks": networks.get(nic) or networks.get(master) or []})
    return cards[:16]


def relay_wake(order):
    """Diffuse des paquets magiques pour des postes éteints voisins, seulement sur un réseau de ce poste."""
    order = order if isinstance(order, dict) else {}
    broadcast = str(order.get("broadcast", ""))
    macs = [m for m in order.get("macs") or [] if isinstance(m, str) and WAKE_MAC_RE.fullmatch(m)][:64]
    source = ""
    for values in local_networks().values():
        for value in values:
            address = ipaddress.ip_interface(value)
            if str(address.network.broadcast_address) == broadcast:
                source = str(address.ip)
    if not source or not macs:
        return 1, t("Ce poste n'est plus sur ce réseau, ou l'adresse à réveiller est invalide.", "This machine is no longer on this network, or the address to wake is invalid.",
                    "Este equipo ya no está en esta red, o la dirección que despertar no es válida.")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind((source, 0))
        for mac in macs:
            packet = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
            for target in (broadcast, "255.255.255.255"):
                for _round in range(3):
                    sock.sendto(packet, (target, 9))
    return 0, t(f"Paquet de réveil envoyé depuis {source} ({', '.join(macs)}).", f"Wake packet sent from {source} ({', '.join(macs)}).", f"Paquete de activación enviado desde {source} ({', '.join(macs)}).")


def identity():
    rel = os_release()
    networks = local_networks()
    return {"hostname": socket.gethostname(), "agent_version": VERSION, "addresses": addresses(), "trust": trust_sha(), "cards": network_cards(networks),
            "boot": boot_time(), "interfaces": interfaces(),
            "networks": [a for nic, values in networks.items() if not VIRTUAL_NIC.match(nic) and not VPN_NIC.match(nic) for a in values][:16],
            "os": {"family": family(), "name": os_name(rel)}, "wazuh": wazuh_state()}


def os_name(rel):
    """Nom du système (PRETTY_NAME). Debian n'y met que sa version majeure (« 13 ») : la version mineure (13.2), lue
    dans /etc/debian_version, dit dans loco jusqu'où le poste est à jour."""
    name = rel.get("PRETTY_NAME") or platform.platform()
    major = rel.get("VERSION_ID", "")
    if rel.get("ID") == "debian" and major.isdigit() and f" {major} " in name:
        try:
            with open("/etc/debian_version") as f:
                point = f.read().strip()
        except OSError:
            point = ""
        if re.fullmatch(rf"{major}\.\d{{1,3}}", point):
            name = name.replace(f" {major} ", f" {point} ", 1)
    return name


def in_container():
    """Vrai dans un conteneur (LXC…) : le noyau, son identifiant de démarrage et son btime y sont ceux de l'hôte."""
    try:
        with open("/run/systemd/container") as f:
            if f.read().strip():
                return True
    except OSError:
        pass
    try:
        with open("/proc/1/environ", "rb") as f:
            return b"container=" in f.read()
    except OSError:
        return False


def boot_time():
    """Instant de démarrage du poste (secondes Unix, lu du noyau) : le serveur voit ainsi qu'un redémarrage annoncé a eu
    lieu, et transmet alors les actions qui l'attendaient. Dans un conteneur, celui de son init : btime y est celui de
    l'hôte, qui ne bouge pas quand le conteneur redémarre."""
    btime = 0
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    btime = int(line.split()[1])
                    break
    except (OSError, ValueError, IndexError):
        return 0
    if btime and in_container():
        try:
            with open("/proc/1/stat") as f:
                ticks = int(f.read().rsplit(")", 1)[1].split()[19])    # 22e champ : début de l'init, en tops depuis le démarrage de l'hôte
            return btime + ticks // os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError):
            pass
    return btime


def trust_sha():
    """Empreinte du faisceau d'autorités épinglé (vide : magasin du système)."""
    try:
        with open(CA, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def apply_trust(answer):
    """Faisceau d'autorités envoyé par le serveur au fil du canal déjà épinglé (autorité loco + autorité d'entreprise
    éventuelle) : remplace ca.crt s'il a changé. Agent installé sans autorité épinglée : rien à faire."""
    bundle = answer.get("trust")
    if not isinstance(bundle, dict) or not os.path.isfile(CA):
        return
    pem, sha = bundle.get("pem") or "", (bundle.get("sha256") or "").lower()
    if not pem or "-----BEGIN CERTIFICATE-----" not in pem or sha == trust_sha():
        return
    raw = pem.encode()
    if hashlib.sha256(raw).hexdigest() != sha:
        return
    try:
        ssl.create_default_context(cadata=pem)          # faisceau lisible par OpenSSL avant de remplacer l'ancien
    except (ssl.SSLError, ValueError) as e:
        log(t(f"faisceau d'autorités refusé : {e}", f"authority bundle refused: {e}", f"conjunto de autoridades rechazado: {e}"))
        return
    tmp = CA + ".new"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.chmod(tmp, 0o644)
    os.replace(tmp, CA)
    log(t("autorités de confiance mises à jour", "trusted authorities updated", "autoridades de confianza actualizadas"))


def run(cmd, timeout=7200, env=None):
    """(code, sortie) ; la sortie est tronquée au début pour garder la fin, la plus utile."""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, errors="replace",
                           env=env or ENV, timeout=timeout, stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout
    except FileNotFoundError:
        return 127, f"{cmd[0]} introuvable\n"
    except subprocess.TimeoutExpired as e:
        return 124, (e.stdout or "") if isinstance(e.stdout, str) else t("délai dépassé\n", "timed out\n", "tiempo agotado\n")


def run_stream(cmd, on_line, timeout=7200, env=None):
    """Comme run(), en passant chaque ligne à on_line au fil de l'exécution (avancement en direct). on_line renvoie
    True pour une ligne d'état à ne pas garder dans le journal."""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env or ENV, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return 127, f"{cmd[0]} introuvable\n"
    kept, rest, deadline = [], b"", time.monotonic() + timeout

    def handle(raw):
        line = raw.decode("utf-8", "replace").rstrip("\r")
        try:
            hidden = on_line(line)
        except Exception:                               # l'avancement ne doit jamais faire échouer la mise à jour
            hidden = False
        if not hidden:
            kept.append(line + "\n")
    try:
        fd = p.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                p.kill()
                p.wait()
                return 124, "".join(kept) + t("délai dépassé\n", "timed out\n", "tiempo agotado\n")
            ready, _, _ = select.select([fd], [], [], min(left, 5))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            *lines, rest = (rest + chunk).split(b"\n")
            for raw in lines:
                handle(raw)
        if rest:
            handle(rest)
        p.wait()
    finally:
        p.stdout.close()
    return p.returncode, "".join(kept)


def _compose(*handlers):
    """Combine plusieurs analyseurs de lignes : chacun voit la ligne ; masquée du journal si l'un d'eux le demande."""
    handlers = [h for h in handlers if h]
    if len(handlers) == 1:
        return handlers[0]

    def on_line(line):
        hidden = False
        for h in handlers:
            if h(line):
                hidden = True
        return hidden
    return on_line


class Progress:
    """Avancement d'une action remonté au serveur : tout de suite à chaque changement d'étape ou de phase, sinon au
    plus une fois par seconde (paquet en cours, pourcentage). Suit aussi l'état de chaque paquet (en cours, installé,
    en échec) pour l'afficher en direct."""

    ITEMS_CAP = 80

    def __init__(self, send):
        self.send, self.last, self.stage = send, 0.0, None
        self.items, self.order = {}, []       # nom du paquet -> « running » / « ok » / « failed », dans l'ordre vu

    def item(self, name, state):
        """État d'un paquet (jamais rétrogradé une fois en échec)."""
        name = str(name).split(":")[0][:120]
        if not name:
            return
        if name not in self.items:
            self.order.append(name)
        elif self.items[name] == "failed" and state != "failed":
            return
        self.items[name] = state

    def finalize(self, ok):
        """Fin de la commande : les paquets encore « en cours » sont installés (succès) ou en échec."""
        for name in self.order:
            if self.items[name] == "running":
                self.items[name] = "ok" if ok else "failed"
        self(self.stage[0] if self.stage else "updates", self.stage[1] if self.stage else "install", force=True)

    def _items_view(self):
        failed = [n for n in self.order if self.items[n] == "failed"]
        rest = [n for n in self.order if self.items[n] != "failed"]
        shown = failed + rest[-self.ITEMS_CAP:]       # on garde tous les échecs + les plus récents
        counts = {"ok": sum(1 for s in self.items.values() if s == "ok"), "failed": len(failed),
                  "running": sum(1 for s in self.items.values() if s == "running"), "total": len(self.order)}
        return [{"name": n, "state": self.items[n]} for n in shown], counts

    def __call__(self, step, phase="", app="", index=0, total=0, percent=None, force=False):
        now = time.monotonic()
        if not force and (step, phase) == self.stage and now - self.last < 1:
            return
        self.stage, self.last = (step, phase), now
        data = {"step": step, "app": str(app)[:100]}
        if phase:
            data["phase"] = phase
        if index and total:
            data.update(index=min(index, total), total=total)
        if percent is not None:
            data["percent"] = max(0, min(100, int(percent)))
        if self.order:
            data["items"], data["counts"] = self._items_view()
        try:
            self.send(data)
        except Exception:
            pass


def _rpm_name(text):
    """« openssl-libs-1:3.2.2-6.el9.x86_64(.rpm) » -> « openssl-libs »."""
    return text.rsplit("-", 2)[0] if text.count("-") >= 2 else text


def apt_progress(send):
    """Lignes d'état d'apt (APT::Status-Fd=1) : téléchargement 0-30 %, installation 30-100 % ; masquées du journal."""
    def on_line(line):
        kind, _, rest = line.partition(":")
        if kind not in ("dlstatus", "pmstatus"):
            return False
        fields = rest.split(":")
        number = next((i for i, f in enumerate(fields) if i and re.fullmatch(r"\d+(\.\d+)?", f)), None)
        if number is None:
            return True
        percent = float(fields[number])
        if kind == "dlstatus":
            send("updates", "download", percent=30 * percent / 100)
        else:
            send("updates", "install", app=":".join(fields[:number]).split(":")[0], percent=30 + 70 * percent / 100)
        return True
    return on_line


APT_UNPACK_RE = re.compile(r"^Unpacking (\S+) \(")
APT_SETUP_RE = re.compile(r"^Setting up (\S+) \(")
APT_ERR_RE = re.compile(r"^dpkg: error processing package (\S+)")


def apt_items(progress):
    """Suit chaque paquet APT pour l'affichage en direct : dépaquetage = en cours, « Setting up » = installé,
    « dpkg: error processing » = en échec. Ces lignes restent dans le journal (renvoie False)."""
    def on_line(line):
        m = APT_UNPACK_RE.match(line)
        if m:
            progress.item(m.group(1), "running")
            return False
        m = APT_SETUP_RE.match(line)
        if m:
            progress.item(m.group(1), "ok")
            progress("updates", "install", app=m.group(1))      # pousse la liste à jour (throttlé 1/s)
            return False
        m = APT_ERR_RE.match(line)
        if m:
            progress.item(m.group(1), "failed")
            progress("updates", "install", app=m.group(1), force=True)   # un échec remonte tout de suite
        return False
    return on_line


def dnf_items(progress):
    """Suit chaque paquet dnf/yum : « Upgrading/Installing : pkg » = en cours, « Verifying : pkg » = installé."""
    def on_line(line):
        m = DNF_STEP_RE.match(line)
        if m:
            verb = line.split(":", 1)[0].strip()
            progress.item(_rpm_name(m.group(1)), "ok" if verb == "Verifying" else "running")
            if verb == "Verifying":
                progress("updates", "install", app=_rpm_name(m.group(1)))
        return False
    return on_line


DNF_DOWNLOAD_RE = re.compile(r"^\((\d+)/(\d+)\): (\S+)")
DNF_STEP_RE = re.compile(r"^\s+(?:Upgrading|Installing|Updating|Reinstalling|Downgrading|Cleanup|Verifying|Obsoleting|"
                         r"Running scriptlet)\s*:\s+(\S+)\s+(\d+)/(\d+)\s*$")


def dnf_progress(send):
    """Compteurs de dnf/yum : « (3/10): paquet.rpm » au téléchargement, « Upgrading : paquet 3/20 » à l'installation."""
    def on_line(line):
        m = DNF_DOWNLOAD_RE.match(line)
        if m:
            i, n = int(m.group(1)), int(m.group(2))
            send("updates", "download", app=_rpm_name(m.group(3)), index=i, total=n, percent=30 * i / max(n, 1))
            return False
        m = DNF_STEP_RE.match(line)
        if m:
            i, n = int(m.group(2)), int(m.group(3))
            send("updates", "install", app=_rpm_name(m.group(1)), index=i, total=n, percent=30 + 70 * i / max(n, 1))
        return False
    return on_line


PACKAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._-]{0,199}")


def booted_since(timestamp):
    try:
        with open("/proc/uptime") as f:
            return time.time() - float(f.read().split()[0]) > timestamp
    except (OSError, ValueError, IndexError):
        return False


def flatpak_updates():
    if not shutil.which("flatpak"):
        return 0
    code, out = run(["flatpak", "remote-ls", "--updates", "--system", "--columns=application"], timeout=600)
    return len([line for line in out.splitlines() if line.strip()]) if code == 0 else 0


def reboot_required():
    if os.path.exists("/var/run/reboot-required"):
        return True
    for cmd in (["needs-restarting", "-r"], ["dnf", "needs-restarting", "-r"]):
        if shutil.which(cmd[0]):
            code, _ = run(cmd, timeout=300)
            if code in (0, 1):
                return code == 1
    return False


def installed_packages(fam):
    """Paquets installés (nom, version, architecture, taille en octets) ; « manual » : installé à la demande d'un
    administrateur, les autres n'étant que des dépendances. Commandes locales seulement, sans accès réseau."""
    packages = []
    if fam == "debian":
        code, out = run(["dpkg-query", "-W", "-f", "${Package}\t${Version}\t${Architecture}\t${db:Status-Abbrev}\t${Installed-Size}\n"],
                        timeout=300)
        if code != 0:
            return []
        mcode, mout = run(["apt-mark", "showmanual"], timeout=300)
        manual = set(mout.split()) if mcode == 0 else set()
        for line in out.splitlines():
            f = line.split("\t")
            if len(f) < 5 or not f[3].startswith("ii"):
                continue
            packages.append({"name": f[0], "version": f[1], "arch": f[2], "manual": f[0] in manual or f"{f[0]}:{f[2]}" in manual,
                             "size": int(f[4]) * 1024 if f[4].strip().isdigit() else 0})
    elif fam == "rhel":
        code, out = run(["rpm", "-qa", "--qf", "%{NAME}\t%{EPOCHNUM}\t%{VERSION}-%{RELEASE}\t%{ARCH}\t%{SIZE}\n"], timeout=300)
        if code != 0:
            return []
        tool = "dnf" if shutil.which("dnf") else "yum"
        mcode, mout = run([tool, "-q", "-C", "--disablerepo=*", "repoquery", "--userinstalled", "--qf", "%{name}\n"], timeout=300)
        manual = set(mout.split()) if mcode == 0 else set()
        for line in out.splitlines():
            f = line.split("\t")
            if len(f) < 5 or f[0] == "gpg-pubkey":
                continue
            packages.append({"name": f[0], "version": f[2] if f[1] in ("", "0", "(none)") else f"{f[1]}:{f[2]}", "arch": f[3],
                             "manual": f[0] in manual, "size": int(f[4]) if f[4].strip().isdigit() else 0})
    return packages[:10000]


def installed_flatpaks():
    """Applications Flatpak installées pour tout le système (identifiant, nom, version, branche, dépôt d'origine)."""
    if not shutil.which("flatpak"):
        return []
    code, out = run(["flatpak", "list", "--app", "--system", "--columns=application,name,version,branch,origin"], timeout=300)
    if code != 0:
        return []
    apps = []
    for line in out.splitlines():
        f = line.split("\t")
        if len(f) >= 5 and "." in f[0]:
            apps.append({"id": f[0], "name": f[1], "version": f[2], "branch": f[3], "origin": f[4]})
    return apps[:500]


def installed_snaps():
    """Paquets Snap installés (nom, version, révision, canal suivi, éditeur, notes : base, snapd…), bases comprises."""
    if not shutil.which("snap"):
        return []
    code, out = run(["snap", "list", "--color=never", "--unicode=never"], timeout=120)
    if code != 0:
        return []
    snaps = []
    for line in out.splitlines()[1:]:
        f = line.split()
        if len(f) >= 4 and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", f[0]):
            snaps.append({"name": f[0], "version": f[1], "rev": f[2], "tracking": f[3],
                          "publisher": f[4].rstrip("*✓") if len(f) > 4 else "", "notes": f[5] if len(f) > 5 and f[5] != "-" else ""})
    return snaps[:500]


def system_info():
    """Caractéristiques du poste : noyau, processeur, mémoire, disque racine, démarrage et virtualisation."""
    info = {"kernel": platform.release(), "arch": platform.machine(), "cores": os.cpu_count() or 0}
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith(("model name", "Hardware", "cpu model")):   # x86, ARM, autres architectures
                    info["cpu"] = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, value = line.partition(":")
                if value.split():
                    mem[key] = int(value.split()[0]) * 1024
        info["memory"], info["memory_available"] = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
    except (OSError, ValueError):
        pass
    try:
        st = os.statvfs("/")
        info["disk"], info["disk_free"] = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    except OSError:
        pass
    try:
        with open("/proc/uptime") as f:
            info["boot"] = int(time.time() - float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    if shutil.which("systemd-detect-virt"):
        code, out = run(["systemd-detect-virt"], timeout=30)
        info["virtualization"] = out.strip().splitlines()[0] if code == 0 and out.strip() else "none"
    return info


# Valeurs d'usine sans intérêt que les fabricants laissent dans le DMI : traitées comme vides.
_DMI_NOISE = {"to be filled by o.e.m.", "default string", "none", "not specified", "not available",
              "system manufacturer", "system product name", "unknown", "o.e.m.", "", "0"}


def _readfile(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _dmi(name):
    value = _readfile("/sys/class/dmi/id/" + name)
    return "" if value.lower() in _DMI_NOISE else value[:120]


def hardware_info():
    """Configuration matérielle du poste : modèle/série, BIOS, carte mère, barrettes de mémoire, disques, cartes réseau.
    Lecture locale (DMI dans /sys, dmidecode pour le détail des barrettes, /sys/block et /sys/class/net). Rien n'est changé."""
    hw = {"vendor": _dmi("sys_vendor"), "model": _dmi("product_name"), "serial": _dmi("product_serial"),
          "bios": {"vendor": _dmi("bios_vendor"), "version": _dmi("bios_version"), "date": _dmi("bios_date")},
          "board": {"vendor": _dmi("board_vendor"), "name": _dmi("board_name")}}
    # Processeur : fils et sockets (le modèle vient de system_info). lscpu si présent, sinon /proc/cpuinfo.
    cpu = {}
    if shutil.which("lscpu"):
        code, out = run(["lscpu"], timeout=30)
        if code == 0:
            fields = {k.strip(): v.strip() for k, _, v in (l.partition(":") for l in out.splitlines()) if v.strip()}
            for key, label in (("CPU(s)", "threads"), ("Socket(s)", "sockets"), ("Thread(s) per core", "threads_per_core")):
                if fields.get(key, "").isdigit():
                    cpu[label] = int(fields[key])
            if fields.get("Core(s) per socket", "").isdigit() and cpu.get("sockets"):
                cpu["cores"] = int(fields["Core(s) per socket"]) * cpu["sockets"]       # cœurs physiques (sans l'hyperthreading)
            cpu["model"] = fields.get("Model name", "")[:120]
    hw["cpu"] = cpu
    # Barrettes de mémoire (dmidecode, root) : emplacement rempli seulement.
    modules = []
    if shutil.which("dmidecode"):
        code, out = run(["dmidecode", "-t", "memory"], timeout=30)
        if code == 0:
            for block in out.split("Memory Device")[1:]:
                field = lambda name: (re.search(r"\n\s*" + name + r":\s*(.+)", block) or [None, ""])[1].strip()
                size = field("Size")
                if not size or "No Module" in size or size.lower() == "unknown":
                    continue
                modules.append({"size": size[:30], "type": field("Type")[:20], "speed": field("Speed")[:30],
                                "vendor": field("Manufacturer")[:40], "part": field("Part Number")[:40],
                                "slot": field("Locator")[:30]})
                if len(modules) >= 64:
                    break
    hw["memory_modules"] = modules
    # Disques physiques (/sys/block) : modèle, taille, SSD ou disque mécanique.
    disks = []
    try:
        for name in sorted(os.listdir("/sys/block")):
            if name.startswith(("loop", "ram", "zram", "dm-", "sr", "fd", "md")):
                continue
            base = "/sys/block/" + name
            sectors = _readfile(base + "/size")
            if not sectors.isdigit():
                continue
            disks.append({"name": name, "model": _readfile(base + "/device/model")[:60],
                          "size": int(sectors) * 512, "ssd": _readfile(base + "/queue/rotational") == "0"})
            if len(disks) >= 64:
                break
    except OSError:
        pass
    hw["disks"] = disks
    hw["gpus"] = gpu_inventory()
    return hw


def _gpu_label(vendor, device):
    """Nom lisible d'après lspci : « NVIDIA Corporation » « AD103 [GeForce RTX 4080] » → « NVIDIA GeForce RTX 4080 »."""
    model = (re.search(r"\[([^\]]+)\]", device) or [None, device])[1]
    short = (re.search(r"\[([^\]]+)\]", vendor) or [None, ""])[1] or re.sub(r",?\s+(Corporation|Corp\.?|Inc\.?|Co\., Ltd\.?|Ltd\.?|Limited)$", "", vendor)
    return (short.strip() + " " + model.strip()).strip()


# Cartes graphiques des machines virtuelles, que les anciennes bases lspci ne nomment pas (fabricant:modèle PCI).
_VIRTUAL_GPUS = {"1234:1111": "QEMU Standard VGA", "1b36:0100": "QXL", "1af4:1050": "VirtIO GPU", "15ad:0405": "VMware SVGA II",
                 "80ee:beef": "VirtualBox Graphics Adapter", "1414:5353": "Hyper-V Video"}


def gpu_inventory(root="/sys/bus/pci/devices"):
    """Cartes graphiques présentes (périphériques PCI de classe « affichage ») : nom, mémoire vidéo, pilote. Nom par
    nvidia-smi, product_name (AMD) ou lspci ; mémoire par nvidia-smi ou mem_info_vram_total (AMD). Lecture seule."""
    nvidia, names = {}, {}
    if shutil.which("nvidia-smi"):
        code, out = run(["nvidia-smi", "--query-gpu=pci.bus_id,name,memory.total,driver_version", "--format=csv,noheader,nounits"], timeout=15)
        if code == 0:
            for line in out.splitlines():
                p = [x.strip() for x in line.split(",")]
                if len(p) >= 4 and p[1]:
                    total = _gpu_num(p[2])
                    nvidia[p[0].lower()[-12:]] = {"name": p[1], "vram": int(total * 1048576) if total else 0, "version": p[3]}
    if shutil.which("lspci"):
        code, out = run(["lspci", "-mm", "-D"], timeout=30)
        if code == 0:
            for line in out.splitlines():
                try:
                    f = shlex.split(line)
                except ValueError:
                    continue
                if len(f) >= 4 and f[1] in ("VGA compatible controller", "3D controller", "Display controller"):
                    names[f[0].lower()] = _gpu_label(f[2], f[3])
    gpus = []
    for path in sorted(glob.glob(os.path.join(root, "*"))):
        if not _readfile(os.path.join(path, "class")).startswith(("0x0300", "0x0302", "0x0380")):
            continue
        slot = os.path.basename(path).lower()
        found = nvidia.get(slot, {})
        driver = os.path.basename(os.path.realpath(os.path.join(path, "driver"))) if os.path.exists(os.path.join(path, "driver")) else ""
        vram = found.get("vram") or 0
        if not vram and _readfile(os.path.join(path, "mem_info_vram_total")).isdigit():
            vram = int(_readfile(os.path.join(path, "mem_info_vram_total")))
        ids = "%s:%s" % (_readfile(os.path.join(path, "vendor"))[2:].lower(), _readfile(os.path.join(path, "device"))[2:].lower())
        label = names.get(slot, "")
        if not label or re.match(r"^Vendor [0-9a-f]{4}\b", label):
            label = _VIRTUAL_GPUS.get(ids, label)
        name = found.get("name") or _readfile(os.path.join(path, "product_name")) or label or "PCI " + ids
        gpus.append({"name": name[:120], "vram": vram, "driver": (driver + " " + found["version"]).strip() if found.get("version") else driver,
                     "pci": ids})
        if len(gpus) >= 8:
            break
    return gpus


# Systèmes de fichiers locaux supervisés (les pseudo-systèmes, réseaux et images en lecture seule sont ignorés).
LOCAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk"}


def _cpu_times():
    with open("/proc/stat") as f:
        values = [int(v) for v in f.readline().split()[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)          # idle + iowait
    return sum(values[:8]), idle


def _net_bytes():
    rx = tx = 0
    with open("/proc/net/dev") as f:
        for line in f.readlines()[2:]:
            name, _, rest = line.partition(":")
            fields = rest.split()
            if name.strip() != "lo" and len(fields) >= 9:
                rx, tx = rx + int(fields[0]), tx + int(fields[8])
    return rx, tx


def _gpu_num(value):
    try:
        return round(float(value), 1)
    except (ValueError, TypeError):
        return None


def _gpus():
    """Cartes graphiques et leur usage : NVIDIA par nvidia-smi, sinon AMD par /sys. Liste vide si aucune n'est détectée
    (le poste n'affiche alors pas de GPU). Nom, occupation (%), mémoire utilisée/totale (octets) et température (°C)."""
    cards = []
    try:
        res = subprocess.run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                              "--format=csv,noheader,nounits"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
        if res.returncode == 0:
            for line in res.stdout.decode("utf-8", "replace").splitlines():
                p = [x.strip() for x in line.split(",")]
                if len(p) >= 5 and p[0]:
                    mu, mt = _gpu_num(p[2]), _gpu_num(p[3])
                    cards.append({"name": p[0][:60], "usage": _gpu_num(p[1]), "temp": _gpu_num(p[4]),
                                  "mem_used": int(mu * 1048576) if mu is not None else None,
                                  "mem_total": int(mt * 1048576) if mt is not None else None})
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    if cards:
        return cards[:8]
    try:                                                      # AMD (cartes DRM qui exposent leur occupation)
        for dev in sorted(glob.glob("/sys/class/drm/card[0-9]*/device")):
            if not os.path.exists(os.path.join(dev, "gpu_busy_percent")):
                continue
            card = {"name": "GPU", "usage": None, "mem_used": None, "mem_total": None, "temp": None}
            try:
                with open(os.path.join(dev, "gpu_busy_percent")) as f:
                    card["usage"] = _gpu_num(f.read())
            except OSError:
                pass
            for key, src in (("mem_used", "mem_info_vram_used"), ("mem_total", "mem_info_vram_total")):
                try:
                    with open(os.path.join(dev, src)) as f:
                        card[key] = int(f.read().strip())
                except (OSError, ValueError):
                    pass
            try:
                with open(os.path.join(dev, "product_name")) as f:
                    name = f.read().strip()
                    if name:
                        card["name"] = name[:60]
            except OSError:
                pass
            for hw in glob.glob(os.path.join(dev, "hwmon", "hwmon*", "temp1_input")):
                try:
                    with open(hw) as f:
                        card["temp"] = round(int(f.read().strip()) / 1000, 1)
                    break
                except (OSError, ValueError):
                    pass
            cards.append(card)
            if len(cards) >= 8:
                break
    except OSError:
        pass
    return cards


def metrics(state):
    """Relevé de supervision joint à chaque contact : processeur et réseau en moyenne depuis le contact précédent
    (relevés gardés dans l'état), mémoire, swap, disques locaux, charge et durée depuis le démarrage."""
    out, now = {"cores": os.cpu_count() or 0}, time.time()
    previous = state.get("metrics_sample") or {}
    sample = {"at": now}
    try:
        total, idle = _cpu_times()
        sample.update(cpu_total=total, cpu_idle=idle)
        spent = total - previous.get("cpu_total", total)
        if spent > 0 and now - previous.get("at", 0) < 1800:
            out["cpu"] = round(100 * (1 - (idle - previous.get("cpu_idle", idle)) / spent), 1)
        else:
            # Pas de relevé précédent utilisable (premier contact, poste redémarré, longue absence) : mesure sur une
            # demi-seconde plutôt qu'un « — » dans loco jusqu'au contact suivant.
            time.sleep(0.5)
            later, later_idle = _cpu_times()
            if later > total:
                out["cpu"] = round(100 * (1 - (later_idle - idle) / (later - total)), 1)
            sample.update(cpu_total=later, cpu_idle=later_idle)
    except (OSError, ValueError, IndexError):
        pass
    try:
        rx, tx = _net_bytes()
        sample.update(net_rx=rx, net_tx=tx)
        elapsed = now - previous.get("at", now)
        if 0 < elapsed < 1800 and rx >= previous.get("net_rx", rx) and tx >= previous.get("net_tx", tx):
            out["net_rx"] = int((rx - previous["net_rx"]) / elapsed)
            out["net_tx"] = int((tx - previous["net_tx"]) / elapsed)
    except (OSError, ValueError, KeyError):
        pass
    state["metrics_sample"] = sample
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, value = line.partition(":")
                if value.split():
                    mem[key] = int(value.split()[0]) * 1024
        out["mem_total"] = mem.get("MemTotal", 0)
        out["mem_used"] = max(0, mem.get("MemTotal", 0) - mem.get("MemAvailable", mem.get("MemFree", 0)))
        out["swap_total"] = mem.get("SwapTotal", 0)
        out["swap_used"] = max(0, mem.get("SwapTotal", 0) - mem.get("SwapFree", 0))
    except (OSError, ValueError):
        pass
    try:
        out["load"] = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        pass
    try:
        with open("/proc/uptime") as f:
            out["uptime"] = int(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    disks, seen = [], set()
    try:
        with open("/proc/mounts") as f:
            mounts = [line.split() for line in f]
    except OSError:
        mounts = []
    # Un même périphérique monté plusieurs fois (montages liés) : garder « / » puis le chemin le plus court.
    for m in sorted((m for m in mounts if len(m) >= 3), key=lambda m: (m[1] != "/", len(m[1]))):
        if m[2] not in LOCAL_FS or m[0] in seen or len(disks) >= 16:
            continue
        mount = m[1].replace("\\040", " ")
        try:
            st = os.statvfs(mount)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        if total < 64 * 1024 * 1024:                                      # petites partitions (EFI, boot) : peu utiles
            continue
        seen.add(m[0])
        disks.append({"mount": mount, "fs": m[2], "total": total, "used": total - st.f_bfree * st.f_frsize})
    out["disks"] = disks
    gpus = _gpus()
    if gpus:
        out["gpus"] = gpus
    return out


class LiveSampler:
    """Relevé léger du mode direct (processeur, mémoire, réseau), en moyenne depuis le relevé précédent : envoyé à chaque
    échange du canal distant tant qu'une fiche de ce poste est regardée."""
    def __init__(self):
        self.previous = None

    def sample(self):
        now, out = time.monotonic(), {}
        try:
            total, idle = _cpu_times()
            rx, tx = _net_bytes()
        except (OSError, ValueError, IndexError):
            return out
        p = self.previous
        if p and now > p[0] and total > p[1]:
            out["cpu"] = round(100 * (1 - (idle - p[2]) / (total - p[1])), 1)
            if rx >= p[3] and tx >= p[4]:
                out["net_rx"], out["net_tx"] = int((rx - p[3]) / (now - p[0])), int((tx - p[4]) / (now - p[0]))
        self.previous = (now, total, idle, rx, tx)
        try:
            mem = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    key, _, value = line.partition(":")
                    if key in ("MemTotal", "MemAvailable", "MemFree") and value.split():
                        mem[key] = int(value.split()[0]) * 1024
            out["mem_total"] = mem.get("MemTotal", 0)
            out["mem_used"] = max(0, mem.get("MemTotal", 0) - mem.get("MemAvailable", mem.get("MemFree", 0)))
        except (OSError, ValueError):
            pass
        return out


def _apt_lock_busy(out):
    """Sortie d'apt signalant qu'un autre processus tient le verrou (mises à jour automatiques, apt-daily, ou la fin
    de l'installation de l'agent) : à réessayer, pas à signaler comme un échec d'inventaire."""
    return any(s in out for s in ("Unable to lock", "Could not get lock", "held by process", "Could not open lock file"))


# Erreurs d'apt-get update qui ne concernent qu'un dépôt (il rend alors 100, alors que les autres dépôts sont lus) :
# index périmé (Valid-Until dépassé, souvent une copie trop ancienne servie par un cache), dépôt sans Release ou non signé.
APT_REPO_ERRORS = (
    re.compile(r"^E: Release file for (?P<url>\S+) (?P<cause>is expired \([^)]*\))"),
    re.compile(r"^E: The repository '(?P<source>[^']+)' (?P<cause>does not have a Release file|no longer has a Release file|"
               r"is not signed|is no longer signed)"),
    re.compile(r"^E: Failed to fetch (?P<url>\S+)\s+(?P<cause>.*)"),
)
APT_REPO_SUMMARY = "E: Some index files failed to download"
APT_DISTS = re.compile(r"^(?P<base>.+?)/dists/(?P<suite>.+?)/(?:InRelease|Release(?:\.gpg)?|[^/]+/.+)$")


def _apt_source(match):
    """Dépôt d'une erreur d'apt, sous la forme de ses lignes d'avancement : « adresse suite »."""
    if match.groupdict().get("source"):
        return re.sub(r" (?:In)?Release$", "", match.group("source"))
    found = APT_DISTS.match(match.group("url"))
    return f"{found.group('base')} {found.group('suite')}" if found else match.group("url")


APT_PROXY_ERROR = re.compile(r"^(?P<code>50[234])\s.*\[IP: (?P<ip>\S+) (?P<port>\d+)\]$")
APT_PROXY_SETTING = re.compile(r'^\s*(?:Acquire::http::Proxy\s+|CACHE=)"https?://[^"/]*?:(\d+)/?"', re.M | re.I)
APT_CACHE_FILE = "/etc/apt/apt.conf.d/01loco-proxy"
APT_CACHE_SCRIPT = "/usr/local/lib/loco-cache/apt-proxy"
APT_RELAY_SCRIPT = "/usr/local/lib/loco-cache/apt-relay"
APT_MARKS = "/var/cache/loco-cache"


def apt_proxy_ports():
    """Ports des proxys HTTP déclarés à APT (le cache APT de loco, posé par setup.sh, en fait partie)."""
    ports = set()
    for path in ["/etc/apt/apt.conf", *sorted(glob.glob("/etc/apt/apt.conf.d/*")), APT_CACHE_SCRIPT]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                ports.update(APT_PROXY_SETTING.findall(f.read()))
        except OSError:
            pass
    return ports


def _apt_cause(cause, proxies):
    """Cause lisible : une erreur 502/503/504 rendue par le proxy d'APT vient du cache, pas du poste ni du dépôt."""
    found = APT_PROXY_ERROR.match(cause)
    if found and found.group("port") in proxies:
        where, code = f"{found.group('ip')}:{found.group('port')}", found.group("code")
        return t(f"le cache APT {where} n'a pas pu joindre ce dépôt ({code})", f"the APT cache {where} could not reach this repository ({code})",
                 f"la caché APT {where} no pudo alcanzar este repositorio ({code})")
    return cause


def apt_unreachable(out):
    """Dépôts que apt-get update n'a pas pu lire ou a refusés : {source: cause}. Injoignable, il rend quand même 0 ;
    périmé ou non signé, il rend 100 alors que les autres dépôts sont lus."""
    lines, found, proxies = out.splitlines(), {}, None
    for i, line in enumerate(lines):
        if line.startswith("Err:"):
            cause = lines[i + 1].strip().rstrip(":") if i + 1 < len(lines) and lines[i + 1].startswith(" ") else ""
            if APT_PROXY_ERROR.match(cause):
                proxies = apt_proxy_ports() if proxies is None else proxies
                cause = _apt_cause(cause, proxies)
            found.setdefault(" ".join(line.split()[1:3]), cause)
        elif line.startswith("E: "):
            for pattern in APT_REPO_ERRORS:
                match = pattern.match(line)
                if match:
                    cause = match.group("cause").strip()
                    subject = "Release file " if cause.startswith("is expired") else "repository " if match.groupdict().get("source") else ""
                    found.setdefault(_apt_source(match), subject + cause)
                    break
    return found


def _apt_only_repository_errors(out):
    """Vrai si chaque erreur d'apt-get update ne vise qu'un dépôt : les autres restent utilisables."""
    errors = [line for line in out.splitlines() if line.startswith("E: ")]
    return bool(errors) and all(line.startswith(APT_REPO_SUMMARY) or any(p.match(line) for p in APT_REPO_ERRORS) for line in errors)


def _apt_readable(out, failed):
    """Dépôts lus par apt-get update (lignes Hit et Get), hors ceux qu'il a ensuite refusés."""
    read = {" ".join(line.split()[1:3]) for line in out.splitlines() if line.startswith(("Hit:", "Get:"))}
    return read - set(failed)


def apt_causes(failed, limit=3):
    """Dépôts en panne avec leur cause, pour le message de l'inventaire : « source (cause), … »."""
    shown = [f"{source} ({cause[:100]})" if cause else source for source, cause in list(failed.items())[:limit]]
    return ", ".join(shown) + (" …" if len(failed) > limit else "")


# Dépôts HTTPS que le poste ne joint pas en direct (pare-feu, proxy obligatoire, page d'un portail captif à la place
# du fichier : « NOSPLIT ») : comme squid-deb-proxy ou apt-cacher-ng, loco les relaie par son proxy (CONNECT, jamais
# déchiffré ; APT vérifie toujours les signatures). Seuls les dépôts qui échouent en direct passent par lui, un par
# un, et seulement s'ils répondent par lui. Le serveur (2.216.0 et plus) annonce le relais quand son proxy relaie tout.
APT_RELAY_FILE = "/etc/apt/apt.conf.d/02loco-https-relay"
APT_RELAYABLE = re.compile(r"Connection failed|Could not connect|timed out|Failed to connect|NOSPLIT|Clearsigned file isn't valid|"
                           r"Could not handshake|Temporary failure resolving|Could not resolve|Connection reset|No route to host|"
                           r"Network is unreachable|Connection refused", re.I)
APT_RELAY_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$|^\[[0-9A-Fa-f:.]{2,45}\]$")
_APT_RELAY = {"url": None}              # adresse du relais annoncée au dernier contact (None : pas encore lue)


def apt_relay_url():
    if _APT_RELAY["url"] is None:
        _APT_RELAY["url"] = (load(STATE) or {}).get("apt_relay") or ""
    return _APT_RELAY["url"]


def apply_https_relay(answer, state):
    """Relais HTTPS des dépôts annoncé par le serveur : retenu pour apt_update, et retiré du poste s'il ne l'est plus."""
    if "apt_https_relay" not in answer:
        return                                  # serveur plus ancien : ne rien changer
    relay, url = answer.get("apt_https_relay"), ""
    if isinstance(relay, dict) and isinstance(relay.get("host"), str) and APT_RELAY_HOST.match(relay["host"]) \
            and isinstance(relay.get("port"), int) and not isinstance(relay.get("port"), bool) and 0 < relay["port"] < 65536:
        url = f"http://{relay['host']}:{relay['port']}"
    state["apt_relay"] = _APT_RELAY["url"] = url
    if not url and os.path.exists(APT_RELAY_FILE):
        try:
            remove_relay()
            log(t("relais HTTPS des dépôts retiré (plus proposé par loco)", "HTTPS repository relay removed (no longer offered by loco)",
                  "relé HTTPS de los repositorios retirado (loco ya no lo ofrece)"))
        except OSError:
            pass


def remove_relay():
    """Réglage d'APT d'abord, script ensuite : APT refuse tout dépôt quand le script nommé manque."""
    for path in (APT_RELAY_FILE, APT_RELAY_SCRIPT):
        if os.path.exists(path):
            os.unlink(path)


def _file_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, ValueError):
        return ""


APT_RELAY_LINE = re.compile(r"^// relais (http://\S+) :((?: \S+)*)$", re.M)


def _relayed_hosts():
    text = _file_text(APT_RELAY_FILE)
    line = APT_RELAY_LINE.search(text)
    # Agents d'avant la 2.237.0 : une ligne « Proxy::hôte » par dépôt.
    return set(line.group(2).split() if line else re.findall(r'^Acquire::https::Proxy::([^\s"]+)\s', text, re.M))


def _source_host(source):
    """Hôte d'un dépôt HTTPS (« https://hôte/chemin suite »), ou "" pour un dépôt HTTP ou local."""
    parts = urllib.parse.urlsplit(source.split()[0] if source.split() else "")
    return (parts.hostname or "") if parts.scheme == "https" else ""


def remember_relay(hosts, url):
    """Dépôts désormais joints par loco : écrits pour APT (un proxy par hôte), le direct reste la règle pour les autres."""
    hosts = [h for h in sorted(set(hosts) | _relayed_hosts()) if APT_RELAY_HOST.match(h)]
    if not _embedded(APT_DETECT) or not re.fullmatch(r"http://[A-Za-z0-9.\[\]:-]+:\d+", url):
        return
    place_file(APT_RELAY_SCRIPT, _apt_script(relay=url, hosts=hosts), 0o755)
    place_file(APT_RELAY_FILE,
               "// loco : dépôts HTTPS injoignables en direct depuis ce poste, relayés par loco (CONNECT, jamais déchiffré) quand\n"
               "// il répond. Tenu par l'agent loco-client : retiré quand loco ne propose plus le relais.\n"
               f"// relais {url} : {' '.join(hosts)}\n"
               f'Acquire::https::Proxy-Auto-Detect "{APT_RELAY_SCRIPT}";\n')


# Repli hors du réseau de loco : loco d'abord, toujours ; s'il ne répond pas en 5 secondes, APT, DNF et Flatpak vont
# aux dépôts officiels. setup.sh et rpm/setup.sh le posent ; l'agent le donne aux postes configurés avant la 2.237.0
# et répare ce qui manque.

def _embedded(data):
    return "" if data.startswith("@") else base64.b64decode(data).decode()


def place_file(path, text, mode=0o644):
    """Écrit un fichier de loco s'il diffère, par renommage. Vrai s'il a changé."""
    if path in (APT_CACHE_SCRIPT, APT_RELAY_SCRIPT):
        # _apt doit pouvoir traverser le dossier même après une installation sous umask 077.
        folder = os.path.dirname(path)
        os.makedirs(folder, exist_ok=True)
        if os.stat(folder).st_mode & 0o777 != 0o755:
            os.chmod(folder, 0o755)
    if _file_text(path) == text and os.path.isfile(path) and os.stat(path).st_mode & 0o777 == mode:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".loco-new"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return True


def _own_hosts(*urls):
    return sorted({_url_host(u) for u in [*known_servers(load(CONFIG)), *urls] if u})


def _apt_script(cache="", relay="", hosts=()):
    """Script de détection d'APT, pour le cache (dépôts HTTP) ou pour le relais (dépôts HTTPS listés)."""
    text = _embedded(APT_DETECT)
    own = " ".join(f"{scheme}://{h}/" for h in _own_hosts(cache) for scheme in ("http", "https"))
    for mark, value in (("@CACHE@", cache), ("@RELAY@", relay), ("@RELAY_HOSTS@", " ".join(hosts)), ("@OWN@", own)):
        text = text.replace(mark, value)
    return text


APT_CACHE_OLD = re.compile(r'^[ \t]*Acquire::http::Proxy\s+"(http://[A-Za-z0-9.\[\]:-]+:\d+)/?";[ \t]*$', re.M)
APT_CACHE_LINE = re.compile(r"^// loco : cache APT (http://[A-Za-z0-9.\[\]:-]+:\d+) ", re.M)


def apt_fallback():
    """Cache APT et relais HTTPS joints par le script de détection. Un ancien réglage à proxy fixe est converti (ses
    autres lignes restent) ; un script manquant est remis, sinon APT refuserait tous les dépôts."""
    if not _embedded(APT_DETECT):
        return
    text = _file_text(APT_CACHE_FILE)
    old = APT_CACHE_OLD.search(text)
    found = old or APT_CACHE_LINE.search(text)
    changed = False
    if found:
        cache = found.group(1)
        changed = place_file(APT_CACHE_SCRIPT, _apt_script(cache=cache), 0o755)
        if old:
            way = f'Proxy-Auto-Detect "{APT_CACHE_SCRIPT}";'
            new = (f"// loco : cache APT {cache} quand il répond, accès direct sinon (script ci-dessous).\n"
                   f"Acquire::http::{way}\nAcquire::https::{way}")
            text = APT_CACHE_OLD.sub(lambda _m: new, text, count=1)
            text = text.replace('Acquire::https::Proxy "DIRECT";\n', "")
            for host in _own_hosts(cache):
                text = re.sub(r"^Acquire::http::Proxy::" + re.escape(host) + r' "DIRECT";\n', "", text, flags=re.M)
            changed = place_file(APT_CACHE_FILE, text) or changed
    relay = APT_RELAY_LINE.search(_file_text(APT_RELAY_FILE))
    relayed = re.search(r'^Acquire::https::Proxy::\S+ "(http://[^"]+)";', _file_text(APT_RELAY_FILE), re.M)
    if relay or relayed:
        remember_relay([], (relay or relayed).group(1))
    if (found or relay or relayed) and not os.path.isdir(APT_MARKS):
        os.makedirs(APT_MARKS, mode=0o755)
        shutil.chown(APT_MARKS, "_apt")                 # le script tourne sous le compte d'APT
    if changed:
        log(t("cache APT : accès direct quand loco ne répond pas", "APT cache: direct access when loco does not answer",
              "caché APT: acceso directo cuando loco no responde"))


RPM_CACHE_FILE = "/etc/yum.repos.d/loco-cache.repo"
RPM_LOCAL_FILE = "/etc/yum.repos.d/loco.repo"
RPM_OFFICIAL = {"rocky": "https://dl.rockylinux.org/pub/rocky/", "almalinux": "https://repo.almalinux.org/almalinux/",
                "epel": "https://dl.fedoraproject.org/pub/epel/"}
DNF_PROGRAM = "/usr/bin/dnf"


def _dnf_plugin_path():
    """Dossier des greffons de dnf 4, demandé à son propre Python ; "" pour dnf 5 (programme compilé)."""
    try:
        with open(DNF_PROGRAM, "rb") as f:
            first = f.readline(200)
    except OSError:
        return ""
    python = re.match(rb"#! *(/\S*python\S*)", first)
    if not python:
        return ""
    code, out = run([python.group(1).decode(), "-c", "import dnf, os; print(os.path.join(os.path.dirname(os.path.dirname(dnf.__file__)), 'dnf-plugins', 'loco.py'))"], timeout=60)
    path = out.strip()
    return path if code == 0 and path.startswith("/") and path.endswith("/dnf-plugins/loco.py") and "\n" not in path else ""


def rpm_fallback(state):
    """Dépôts du cache RPM : l'adresse officielle après celle de loco, dépôt local facultatif, greffon DNF en place."""
    cache, local = _file_text(RPM_CACHE_FILE), _file_text(RPM_LOCAL_FILE)
    if not (cache or local):
        return
    changed = False
    if cache:
        changed = place_file(RPM_CACHE_FILE, re.sub(
            r"^(baseurl=https?://[^/\s]+/rpmcache/(\w+)/(\S+))[ \t]*$",
            lambda m: f"{m.group(1)} {RPM_OFFICIAL[m.group(2)]}{m.group(3)}" if m.group(2) in RPM_OFFICIAL else m.group(0), cache, flags=re.M))
    if re.search(r"^\[loco\]", local, re.M):
        missing = "".join(f"{key}={value}\n" for key, value in (("timeout", 5), ("skip_if_unavailable", 1)) if not re.search(rf"^{key}\s*=", local, re.M))
        if missing:
            changed = place_file(RPM_LOCAL_FILE, local.rstrip("\n") + "\n" + missing) or changed
    plugin = _embedded(DNF_PLUGIN)
    if plugin:
        known = state.get("dnf_plugin") or {}
        path = known.get("path") or ""
        if known.get("version") != VERSION or (path and not os.path.exists(path)):
            path = _dnf_plugin_path()
            state["dnf_plugin"] = {"version": VERSION, "path": path}
        if path:
            changed = place_file(path, plugin) or changed
    if changed:
        log(t("dépôts RPM : accès direct quand loco ne répond pas", "RPM repositories: direct access when loco does not answer",
              "repositorios RPM: acceso directo cuando loco no responde"))


def ensure_fallback(state):
    try:
        if family() == "debian":
            apt_fallback()
        else:
            rpm_fallback(state)
    except (OSError, LookupError, ValueError, subprocess.SubprocessError) as e:
        log(t(f"repli hors du réseau de loco non posé : {e}", f"fallback outside loco's network not set up: {e}", f"acceso alternativo fuera de la red de loco no configurado: {e}"))


FLATHUB_URL = "https://dl.flathub.org/repo/"


def _answers(url, wait=5):
    parts = urllib.parse.urlsplit(url)
    try:
        socket.create_connection((parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)), wait).close()
        return True
    except (OSError, ValueError):
        return False


def _flatpak_remotes():
    """{nom: adresse} des dépôts Flatpak actifs du système."""
    code, out = run(["flatpak", "remotes", "--system", "--columns=name,url"], timeout=60)
    return {name: url.strip() for name, _, url in (line.partition("\t") for line in out.splitlines()) if url} if code == 0 else {}


def _flatpak_modify(name, *options):
    code, out = run(["flatpak", "remote-modify", "--system", *options, name], timeout=60)
    if code:
        log(t(f"dépôt Flatpak {name} non basculé : {out.strip()[:200]}", f"Flatpak remote {name} not switched: {out.strip()[:200]}", f"repositorio Flatpak {name} no cambiado: {out.strip()[:200]}"))
    return code == 0


def flatpak_back(away, server):
    """Flathub et le dépôt local rendus à loco. Une adresse de Flathub changée à la main entre-temps est gardée."""
    done = True
    if away.get("flathub") and _flatpak_remotes().get("flathub", "").rstrip("/") == FLATHUB_URL.rstrip("/"):
        done = _flatpak_modify("flathub", "--url=" + _moved(away["flathub"], away["server"], server))
    if away.get("loco"):
        done = _flatpak_modify("loco", "--enable", "--url=" + _moved(away["loco"], away["server"], server)) and done
    return done


def flatpak_way(conf, state, joined):
    """Flatpak n'essaie qu'une adresse par dépôt, et attend plusieurs minutes un dépôt muet : quand loco ne répond pas,
    l'agent passe Flathub en direct et met le dépôt local en pause ; il les rend à loco au premier contact réussi."""
    away = state.get("flatpak_away")                # {"server", "flathub", "loco"} : adresses d'avant
    if bool(away) != joined or not shutil.which("flatpak"):
        return
    if joined:
        if not flatpak_back(away, conf["server"]):
            return                                  # nouvel essai au contact suivant
        state.pop("flatpak_away", None)
        log(t("Flatpak de nouveau par loco", "Flatpak through loco again", "Flatpak de nuevo por loco"))
    else:
        hosts, ends = _own_hosts(conf["server"]), {"flathub": "/flathub/repo", "loco": "/flatpak/repo"}
        mine = {name: url for name, url in _flatpak_remotes().items()
                if name in ends and url.rstrip("/").endswith(ends[name]) and _url_host(url) in hosts}
        reachable = {}
        for name, url in list(mine.items()):
            endpoint = urllib.parse.urlsplit(url)[:2]
            if endpoint not in reachable:
                reachable[endpoint] = _answers(url)
            if reachable[endpoint]:
                del mine[name]
        if not mine:
            return
        away = {"server": conf["server"]}
        for name, url in mine.items():
            option = "--url=" + FLATHUB_URL if name == "flathub" else "--disable"
            if _flatpak_modify(name, option):
                away[name] = url
        if len(away) == 1:
            return
        state["flatpak_away"] = away
        log(t("loco ne répond pas : Flathub en accès direct, dépôt Flatpak local en pause", "loco does not answer: Flathub accessed directly, local Flatpak remote paused",
              "loco no responde: Flathub en acceso directo, repositorio Flatpak local en pausa"))
    save(STATE, state)


def _relay_failed_sources(code, out):
    """Dépôts HTTPS en panne pour une cause de réseau : un nouvel essai par le relais de loco, gardé s'il les lit."""
    url = apt_relay_url()
    if not url:
        return code, out
    failed = apt_unreachable(out)
    known = _relayed_hosts()
    hosts = sorted({h for source, cause in failed.items() for h in [_source_host(source)]
                    if h and h not in known and h not in _own_hosts() and APT_RELAY_HOST.match(h) and APT_RELAYABLE.search(cause or "")})
    if not hosts:
        return code, out
    options = [arg for h in hosts for arg in ("-o", f"Acquire::https::Proxy::{h}={url}")]
    again_code, again = run(["apt-get", "update", "-q", "-o", "DPkg::Lock::Timeout=60", *options], timeout=1800)
    still = {_source_host(source) for source in apt_unreachable(again)}
    fixed = [h for h in hosts if h not in still]
    if fixed:
        try:
            remember_relay(fixed, url)
            log(t(f"dépôts relayés par loco (injoignables en direct) : {', '.join(fixed)}", f"repositories relayed by loco (unreachable directly): {', '.join(fixed)}",
                  f"repositorios retransmitidos por loco (inaccesibles directamente): {', '.join(fixed)}"))
        except OSError as e:
            log(t(f"relais des dépôts non enregistré : {e}", f"repository relay not saved: {e}", f"relé de repositorios no guardado: {e}"))
    return again_code, again


def apt_update():
    """apt-get update, en patientant jusqu'à ~1 min si un autre apt tient le verrou — évite l'« inventaire incomplet »
    passager juste après l'installation de l'agent ou pendant les mises à jour automatiques du poste
    (DPkg::Lock::Timeout ne couvre pas le verrou de /var/lib/apt/lists, d'où la reprise explicite).
    Aucun dépôt lisible est un échec ; un dépôt en panne parmi d'autres n'empêche pas de mettre à jour le reste."""
    deadline = time.monotonic() + 60
    while True:
        code, out = run(["apt-get", "update", "-q", "-o", "DPkg::Lock::Timeout=60"], timeout=1800)
        if code == 0 or time.monotonic() >= deadline or not _apt_lock_busy(out):
            break
        time.sleep(5)
    if not _apt_lock_busy(out):
        code, out = _relay_failed_sources(code, out)
    failed = apt_unreachable(out)
    readable = _apt_readable(out, failed)
    if code != 0 and failed and readable and _apt_only_repository_errors(out):
        code = 0                # un dépôt périmé ou non signé parmi d'autres : le reste se met à jour, il est signalé à part
    if code == 0 and failed and not readable:
        source, cause = next(iter(failed.items()))
        reason = cause or source
        if not any(line.startswith("Err:") for line in out.splitlines()):
            reason = f"{source} ({cause})" if cause else source     # dépôt refusé (périmé, non signé) : le nommer
        return 100, out.rstrip("\n") + "\n" + t(f"Aucun dépôt joignable : {reason}", f"No repository reachable: {reason}", f"Ningún repositorio accesible: {reason}") + "\n"
    return code, out


def scan_updates(state=None, refresh=True):
    """Partie « mises à jour » de l'inventaire (réseau) : apt-get update / check-update, simulation, et Flatpak.
    refresh=False juste après une action qui vient de relire les dépôts (mise à jour, installation) : la simulation seule
    suffit, et le résultat de l'action part au serveur en quelques secondes au lieu d'attendre une nouvelle lecture."""
    inv = {"updates": [], "flatpak": 0, "error": "", "warning": ""}
    fam = family()
    if fam == "debian":
        code, out = apt_update() if refresh else (0, "")
        if code != 0:
            inv["error"] = "apt-get update : " + out.strip().splitlines()[-1][:300] if out.strip() else "apt-get update"
        else:
            failed = apt_unreachable(out)
            sources = apt_causes(failed)
            if len(failed) == 1:
                inv["warning"] = t(f"Dépôt inutilisable, ses mises à jour ne sont pas comptées : {sources}", f"Repository unusable, its updates are not counted: {sources}", f"Repositorio inutilizable, sus actualizaciones no se cuentan: {sources}")
            elif failed:
                inv["warning"] = t(f"{len(failed)} dépôts inutilisables, leurs mises à jour ne sont pas comptées : {sources}", f"{len(failed)} repositories unusable, their updates are not counted: {sources}", f"{len(failed)} repositorios inutilizables, sus actualizaciones no se cuentan: {sources}")
        inv["updates"] = apt_simulation()
        # Paquets retenus par loco : absents de la simulation, mais le portail doit les voir pour les signaler bloqués.
        patterns = (state or {}).get("blocks") or []
        if patterns:
            seen = {u["name"] for u in inv["updates"]}
            inv["updates"] += [u for u in apt_simulation("--ignore-hold") if u["name"] not in seen and is_blocked(u["name"], patterns)]
            error = sync_holds(patterns, state, [u["name"] for u in inv["updates"]])
            if error:
                log(error)
    elif fam == "rhel":
        tool = "dnf" if shutil.which("dnf") else "yum"
        # -y : accepte l'import de la clé d'un dépôt signé ajouté depuis (dépôt loco du paquet complet, par exemple) ;
        # sans terminal, dnf répondrait non et signalerait une « mauvaise signature ». Rien n'est installé ici.
        code, out = run([tool, "-y", "-q"] + (["--refresh"] if refresh else []) + ["check-update"], timeout=1800)
        if code not in (0, 100):
            inv["error"] = f"{tool} check-update : code {code}"
        security = set()
        scode, sout = run([tool, "-y", "-q", "updateinfo", "list", "--security", "--available"], timeout=600)
        if scode == 0:
            for line in sout.splitlines():
                fields = line.split()
                if len(fields) >= 3:
                    security.add(re.sub(r"-[^-]+-[^-]+$", "", fields[-1]))
        for line in out.splitlines():
            fields = line.split()
            if len(fields) == 3 and "." in fields[0] and not line.startswith(" "):
                name = fields[0].rsplit(".", 1)[0]
                inv["updates"].append({"name": name, "version": fields[1], "security": name in security})
            if line.startswith("Obsoleting"):
                break
    else:
        inv["error"] = t("gestionnaire de paquets non reconnu", "unrecognised package manager", "gestor de paquetes no reconocido")
    inv["flatpak"] = flatpak_updates()
    inv["release"] = release_offer(state)       # nouvelle version majeure du système, ou None
    return inv


def scan_local(fam=None):
    """Partie locale de l'inventaire (sans réseau) : paquets et applications installés, redémarrage, caractéristiques.
    Collectée en premier à l'arrivée d'un poste pour peupler sa fiche tout de suite, avant le comptage des mises à jour."""
    fam = fam or family()
    return {"reboot_required": reboot_required(), "packages": installed_packages(fam),
            "flatpaks": installed_flatpaks(), "snaps": installed_snaps(), "system": system_info(), "hardware": hardware_info()}


def scan(state=None, local=None, refresh=True):
    """Inventaire complet : mises à jour (réseau) et partie locale. `local` réutilise une collecte locale déjà faite ;
    refresh=False : dépôts relus à l'instant par l'action qui se termine (voir scan_updates)."""
    return {**scan_updates(state, refresh), **(local if local is not None else scan_local())}


BLOCK_RE = re.compile(r"[A-Za-z0-9*][A-Za-z0-9+._:*-]{0,127}")


def clean_blocks(patterns):
    return [p for p in patterns or [] if isinstance(p, str) and BLOCK_RE.fullmatch(p)][:500]


def is_blocked(name, patterns):
    """Paquet visé par un blocage de loco (« * » est le seul joker ; libfoo:i386 répond aussi à libfoo)."""
    for pattern in patterns:
        regex = ".*".join(re.escape(part) for part in pattern.split("*"))
        if re.fullmatch(regex, name) or re.fullmatch(regex, name.split(":")[0]):
            return True
    return False


def apt_simulation(*options):
    """Ce qu'une mise à jour installerait : [{name, version, security}]."""
    _, out = run(["apt-get", "-s", "-q", "-o", "Debug::NoLocking=1", *options, "upgrade", "--with-new-pkgs"])
    found = []
    for line in out.splitlines():
        m = re.match(r"^Inst (\S+) (?:\[[^\]]*\] )?\((\S+) ([^)]*)\)", line)
        if m:
            found.append({"name": m.group(1), "version": m.group(2),
                          "security": "-security" in m.group(3) or "Security" in m.group(3)})
    return found


def sync_holds(patterns, state, seen=()):
    """Retient sur le poste les paquets bloqués dans loco (apt-mark hold) : cela vaut aussi pour les mises à jour
    automatiques du système. Seuls ceux que loco a retenus sont relâchés : une retenue posée à la main sur le poste
    n'est jamais touchée. Renvoie le message d'erreur, ou vide."""
    mine = set(state.get("holds") or [])
    if not patterns and not mine:
        return ""
    code, out = run(["apt-mark", "showhold"])
    code2, installed = run(["dpkg-query", "-W", "-f=${binary:Package}\\n"])
    if code or code2:
        return t("Blocages non appliqués : liste des paquets illisible.", "Blocks not applied: cannot read the package list.",
                 "Bloqueos no aplicados: lista de paquetes ilegible.")
    current = set(out.split())
    wanted = {n for n in set(installed.split()) | mine | set(seen) if is_blocked(n, patterns)} - (current - mine)
    hold, release = sorted(wanted - current), sorted(mine - wanted)
    if hold:
        code, out = run(["apt-mark", "hold", *hold])
        if code:
            return t("Blocages non appliqués : ", "Blocks not applied: ", "Bloqueos no aplicados: ") + out.strip()[:300]
        mine |= set(hold)
        state["holds"] = sorted(mine)
    if release:
        code, out = run(["apt-mark", "unhold", *release])
        if code:
            return t("Blocages non levés : ", "Blocks not lifted: ", "Bloqueos no levantados: ") + out.strip()[:300]
    state["holds"] = sorted(wanted)
    return ""


def apply_blocks(answer, state):
    """Mises à jour bloquées dans loco : réappliquées à chaque contact, même sans mise à jour demandée."""
    blocks = answer.get("update_blocks")
    if not isinstance(blocks, dict):
        return                                  # serveur plus ancien : ne rien changer
    patterns = clean_blocks(blocks.get("patterns"))
    if patterns != (state.get("blocks") or []):
        state["rescan"] = True                  # inventaire suivant : nouveaux paquets visés, et l'état réel pour le portail
    state["blocks"] = patterns
    if family() == "debian" and not upgrade_job():     # pendant une mise à niveau, dpkg est à elle
        error = sync_holds(patterns, state)
        if error:
            log(error)


def update(cmd=None, progress=None, state=None):
    """Mises à jour du système (et Flatpak) : toutes, ou seulement celles choisies dans loco (« only » : paquets et
    Flatpak). progress(step, phase, app, index, total, percent) reçoit l'avancement au fil de l'eau. Ce qui est bloqué
    dans loco (« blocks ») n'est jamais installé."""
    cmd = cmd or {}
    send = progress or (lambda *a, **k: None)
    prog = progress if isinstance(progress, Progress) else None    # suivi paquet par paquet si remonté au serveur
    only = cmd.get("only") if isinstance(cmd.get("only"), dict) else None
    names = [] if only is None else [n for n in only.get("packages") or [] if isinstance(n, str) and PACKAGE_RE.fullmatch(n)][:2000]
    patterns = clean_blocks(cmd.get("blocks"))
    names = [n for n in names if not is_blocked(n, patterns)]
    fam = family()
    logs, code = [], 0
    if only is None or names:
        if fam == "debian":
            send("updates", "prepare")
            code, out = apt_update()
            logs.append(out)
            # Avant d'installer : aussi les nouveaux paquets bloqués (nouveau noyau…) que seule cette lecture des dépôts révèle.
            if code == 0 and state is not None and (patterns or state.get("holds")):
                error = sync_holds(patterns, state, [u["name"] for u in apt_simulation("--ignore-hold")])
                if error:
                    code = 1
                    logs.append(error)
            if code == 0:
                # Sélection : « install » prend aussi les nouveaux paquets d'une mise à jour (nouveau noyau…), puis les
                # paquets installés automatiquement le redeviennent (sinon apt les marquerait « manuels »).
                auto = run(["apt-mark", "showauto", *names])[1].split() if names else []
                target = ["install", *names] if only is not None else ["upgrade", "--with-new-pkgs"]
                code, out = run_stream(["apt-get", "-y", "-q", "-o", "APT::Status-Fd=1", "-o", "DPkg::Lock::Timeout=300",
                                        "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold",
                                        *target], _compose(apt_progress(send), apt_items(prog) if prog else None))
                logs.append(out)
                if prog:
                    prog.finalize(code == 0)
                if auto:
                    run(["apt-mark", "auto", *auto])
        elif fam == "rhel":
            send("updates", "prepare")
            # Sans best=False, dnf refuse toute la mise à jour dès qu'une autre dépend d'un paquet exclu.
            excluded = [f"--exclude={p}" for p in patterns] + (["--setopt=best=False"] if patterns else [])
            code, out = run_stream(["dnf" if shutil.which("dnf") else "yum", "-y", "upgrade", *excluded, *names],
                                   _compose(dnf_progress(send), dnf_items(prog) if prog else None))
            logs.append(out)
            if prog:
                prog.finalize(code == 0)
        else:
            code, logs = 1, ["gestionnaire de paquets non reconnu"]
    if (only is None or only.get("flatpak")) and shutil.which("flatpak"):
        send("flatpak")
        fcode, out = run(["flatpak", "update", "-y", "--noninteractive", "--system"], timeout=3600)
        logs.append(out)
        code = code or fcode
        if prog:
            prog.item("Flatpak", "ok" if fcode == 0 else "failed")
            prog("flatpak", force=True)
    return code, "\n".join(logs)


def install_package(cmd):
    """Installe (ou met à niveau) des paquets nommés depuis les dépôts déjà configurés sur le poste (dépôt loco)."""
    names = [n for n in cmd.get("packages", []) if isinstance(n, str) and n]
    if not names:
        return 1, t("Aucun paquet indiqué.", "No package given.", "Ningún paquete indicado.")
    fam = family()
    logs = []
    if fam == "debian":
        code, out = apt_update()
        logs.append(out)
        if code == 0:
            code, out = run(["apt-get", "-y", "-q", "-o", "DPkg::Lock::Timeout=300", "-o", "Dpkg::Options::=--force-confdef",
                             "-o", "Dpkg::Options::=--force-confold", "install", *names])
            logs.append(out)
    elif fam == "rhel":
        code, out = run(["dnf" if shutil.which("dnf") else "yum", "-y", "install", *names])
        logs.append(out)
    else:
        return 1, t("gestionnaire de paquets non reconnu", "unrecognised package manager", "gestor de paquetes no reconocido")
    return code, "\n".join(logs)


# Paquets dont l'agent loco a besoin (son interpréteur, son service, lui-même) : leur retrait est permis, mais loco le
# signale d'abord — le poste ne contacterait plus loco ensuite.
AGENT_NEEDS = re.compile(r"^(python3(\.\d+)?(-minimal)?|libpython3(\.\d+)?(-stdlib|-minimal)?|systemd|libsystemd0|loco-client)(:[a-z0-9_]+)?$")


def removal_plan(fam, names):
    """Paquets que retirerait vraiment la désinstallation de ces paquets (simulation, sans rien changer) : les noms
    demandés et ce qui en dépend. (None, sortie) si la simulation échoue."""
    if fam == "debian":
        code, out = run(["apt-get", "-s", "-q", "-o", "Debug::NoLocking=1", "remove", *names], timeout=300)
        if code != 0:
            return None, out
        return [m.group(1) for m in re.finditer(r"^Remv (\S+)", out, re.M)], out
    tool = "dnf" if shutil.which("dnf") else "yum"
    code, out = run([tool, "remove", "--assumeno", *names], timeout=300)
    return parse_dnf_removal(out, code)


# Sections du tableau de dnf (dnf 4 et 5) et de yum : ce qui part vraiment. Les dépendances devenues inutiles
# (« unused dependencies ») partent aussi mais ne dépendent pas du paquet : elles ne demandent pas de confirmation.
DNF_REMOVED = ("removing", "removing dependent packages", "removing for dependencies")
DNF_SECTIONS = DNF_REMOVED + ("removing unused dependencies", "removing dependencies")


def parse_dnf_removal(out, code):
    plan, section = [], ""
    for line in out.splitlines():
        head = line.strip().rstrip(":").lower()
        if head in DNF_SECTIONS and not line.startswith(" "):
            section = head
            continue
        if not line.strip():
            continue
        if not line.startswith(" "):
            section = ""                       # « Transaction Summary », séparateurs : fin de la section
            continue
        # Une ligne par paquet, décalée d'une espace (« nom  architecture  version  dépôt  taille ») ; un nom trop long
        # est seul sur sa ligne, la suite plus décalée sur la suivante.
        name = re.match(r"^ (\S+)", line)
        if name and section in DNF_REMOVED:
            plan.append(name.group(1))
    # dnf --assumeno se termine toujours en échec quand il y a quelque chose à faire (opération refusée) : c'est le
    # plan qui compte. Sans plan, un échec est un refus de dnf (paquets protégés : dnf, son propre rpm…).
    if not plan and code != 0:
        return None, out
    return plan, out


def remove_package(cmd):
    """Désinstalle des paquets nommés : paquet système (apt/dnf selon la famille) ou application Flatpak (kind=flatpak).
    Paquet système, n'importe lequel : simulation d'abord. Si d'autres paquets partiraient avec lui (ceux qui en
    dépendent), ou des paquets dont l'agent a besoin, rien n'est retiré sans « cascade » : la sortie les nomme (lignes
    « @@also … », « @@vital … ») et loco propose « Désinstaller quand même ». Seules les protections d'apt et de dnf
    eux-mêmes restent (paquets essentiels). Opérations locales, sans réseau."""
    names = [n for n in cmd.get("packages", []) if isinstance(n, str) and n]
    if not names:
        return 1, t("Aucun paquet indiqué.", "No package given.", "Ningún paquete indicado.")
    if cmd.get("kind") == "flatpak":
        if not shutil.which("flatpak"):
            return 1, t("flatpak n'est pas installé.", "flatpak is not installed.", "flatpak no está instalado.")
        return run(["flatpak", "uninstall", "-y", "--system", *names], timeout=600)
    if cmd.get("kind") == "snap":
        if not shutil.which("snap"):
            return 1, t("snap n'est pas installé.", "snap is not installed.", "snap no está instalado.")
        # snapd garde un instantané des données 31 jours (snap saved / snap restore) : rien n'est perdu d'un coup.
        return run(["snap", "remove", *names], timeout=900)
    if cmd.get("kind", "pkg") != "pkg":
        return 1, t("Type de logiciel inconnu de cet agent.", "Software type unknown to this agent.", "Tipo de software desconocido para este agente.")
    fam = family()
    if fam not in ("debian", "rhel"):
        return 1, t("gestionnaire de paquets non reconnu", "unrecognised package manager", "gestor de paquetes no reconocido")
    plan, out = removal_plan(fam, names)
    if plan is None:
        return 1, out.strip()[-3000:] or t("La simulation de la désinstallation a échoué.", "The removal simulation failed.",
                                         "La simulación de la desinstalación falló.")
    if not plan:
        return 0, t("Rien à désinstaller : ce paquet n'est plus installé.", "Nothing to remove: this package is no longer installed.",
                    "Nada que desinstalar: este paquete ya no está instalado.")
    wanted = {n.split(":")[0] for n in names}
    removed = {p.split(":")[0] for p in plan}
    also = sorted(removed - wanted)
    vital = sorted(p for p in removed if AGENT_NEEDS.match(p))
    if (also or vital) and not cmd.get("cascade"):
        # Rien n'est retiré sans confirmation : loco montre ce qui partirait et propose « Désinstaller quand même ».
        lines = [t("Rien n'a été désinstallé : confirmation demandée.", "Nothing was removed: confirmation needed.",
                   "No se desinstaló nada: se pide confirmación.")]
        if also:
            lines.append(t(f"{len(also)} autre(s) paquet(s) en dépendent et partiraient avec : {', '.join(also[:40])}.",
                           f"{len(also)} other package(s) depend on it and would go too: {', '.join(also[:40])}.",
                           f"{len(also)} paquete(s) más dependen de él y se irían también: {', '.join(also[:40])}."))
        if vital:
            lines.append(t(f"L'agent loco a besoin de {', '.join(vital)} : après ce retrait, le poste ne contactera plus loco.",
                           f"The loco agent needs {', '.join(vital)}: after this removal, the machine will no longer contact loco.",
                           f"El agente loco necesita {', '.join(vital)}: tras esta desinstalación, el equipo ya no contactará con loco."))
        return 1, "\n".join(lines) + "\n@@also " + " ".join(also[:200]) + ("\n@@vital " + " ".join(vital) if vital else "")
    if fam == "debian":
        return run(["apt-get", "-y", "-q", "-o", "DPkg::Lock::Timeout=300", "remove", *names], timeout=600)
    return run(["dnf" if shutil.which("dnf") else "yum", "-y", "remove", *names], timeout=600)


# --------------------------------------------------------------------------- nouvelle version majeure du système

# Debian, Ubuntu et Fedora : l'inventaire signale la version majeure suivante dès qu'elle est publiée, et loco la pose
# sur demande. La mise à niveau tourne dans son propre service (systemd-run) : elle survit à un arrêt ou à une relance
# de l'agent comme à la limite de durée de son service. Elle rend compte elle-même au serveur ; l'agent la déclare
# « tenue » à chaque contact, la relance après un redémarrage qu'elle a demandé et la solde si elle s'est arrêtée net.
UPGRADE_DIR = "/var/lib/loco-client/os-upgrade"
UPGRADE_JOB = os.path.join(UPGRADE_DIR, "job.json")
UPGRADE_LOG = os.path.join(UPGRADE_DIR, "upgrade.log")
UPGRADE_KINDS = ("debian", "ubuntu", "fedora")
UPGRADE_EXCLUSIVE = ("scan", "update", "install-package", "remove-package", "wazuh", "reboot", "uninstall")   # refusées pendant une mise à niveau
RELEASE_CHECK_HOURS = 24        # nouvelle version cherchée une fois par jour (résultat gardé entre deux inventaires)
UPGRADE_REBOOT_WAIT = 3600      # redémarrage demandé en cours de mise à niveau : au-delà, elle est dite en échec
DEBIAN_CODENAMES = {11: "bullseye", 12: "bookworm", 13: "trixie", 14: "forky", 15: "duke"}
# Ni question ni relance de services en cours de route (needrestart couperait l'agent ou le réseau) : réponses par
# défaut de debconf, fichiers de configuration modifiés sur le poste gardés tels quels.
UPGRADE_ENV = dict(ENV, APT_LISTCHANGES_FRONTEND="none", APT_LISTBUGS_FRONTEND="none", NEEDRESTART_MODE="l",
                   NEEDRESTART_SUSPEND="1", UCF_FORCE_CONFFOLD="1", RELEASE_UPGRADER_NO_SCREEN="1")
APT_UPGRADE = ["apt-get", "-y", "-q", "-o", "APT::Status-Fd=1", "-o", "DPkg::Lock::Timeout=600",
               "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]
SOURCES_LIST = "/etc/apt/sources.list"
SOURCES_DIR = "/etc/apt/sources.list.d"
LOCO_SOURCES = (os.path.join(SOURCES_DIR, "loco.sources"), os.path.join(SOURCES_DIR, "loco.list"))
ONE_LINE_SOURCE = re.compile(r"^(?P<lead>\s*)(?P<type>deb|deb-src)(?P<sp1>\s+)(?P<opts>\[[^\]]*\]\s+)?(?P<uri>\S+)"
                             r"(?P<sp2>\s+)(?P<suite>\S+)(?P<rest>.*)$")
CODENAME_RE = re.compile(r"[a-z][a-z0-9]{1,30}")


def _major(version):
    found = re.match(r"\s*(\d+)", str(version or ""))
    return int(found.group(1)) if found else None


def _read(path, limit=1024 * 1024):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read(limit)


def boot_id():
    """Identifiant du démarrage en cours (change à chaque redémarrage) ; dans un conteneur, son instant de démarrage
    (l'identifiant du noyau est celui de l'hôte)."""
    if in_container():
        return str(boot_time())
    try:
        return _read("/proc/sys/kernel/random/boot_id").strip()
    except OSError:
        return str(boot_time())


def _url_opener(proxy=""):
    handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})] if proxy else []
    return urllib.request.build_opener(*handlers)


def fetch_small(url, timeout=90, limit=4 * 1024 * 1024, proxy=""):
    """Petit fichier distant (Release d'un dépôt, liste des versions) : son texte, None s'il n'existe pas, OSError si
    le serveur ne répond pas. Lu par APT quand il est là : mêmes mandataires et mêmes autorités que les mises à jour
    (cache APT de loco compris)."""
    helper = "/usr/lib/apt/apt-helper"
    if os.path.exists(helper) and not proxy:
        work = tempfile.mkdtemp(prefix="loco-release-")
        try:
            target = os.path.join(work, "file")
            code, out = run([helper, "-o", "Acquire::http::Timeout=20", "-o", "Acquire::https::Timeout=20",
                             "-o", "Acquire::Retries=0", "download-file", url, target], timeout=timeout)
            if code == 0 and os.path.isfile(target):
                return _read(target, limit)
            if re.search(r"\b40[34]\b|\b410\b|Not Found|File not found|No such file", out):
                return None
            raise OSError((out.strip().splitlines() or [url])[-1][:200])
        finally:
            shutil.rmtree(work, ignore_errors=True)
    request = urllib.request.Request(url, headers={"User-Agent": f"loco-client/{VERSION}"})
    try:
        with _url_opener(proxy).open(request, timeout=30) as r:
            return r.read(limit).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (403, 404, 410):
            return None
        raise OSError(f"HTTP {e.code}")


def release_fields(text):
    """En-tête d'un fichier Release ou InRelease : Suite, Codename, Version…"""
    fields = {}
    for line in (text or "").splitlines():
        if line[:1] in (" ", "\t") or ":" not in line:
            continue
        key, _sep, value = line.partition(":")
        if re.fullmatch(r"[A-Za-z0-9-]+", key):
            fields.setdefault(key, value.strip())
    return fields


def apt_source_files():
    files = [SOURCES_LIST] if os.path.isfile(SOURCES_LIST) else []
    return (files + sorted(glob.glob(os.path.join(SOURCES_DIR, "*.list")))
            + sorted(glob.glob(os.path.join(SOURCES_DIR, "*.sources"))))


def _deb822_stanzas(lines):
    """Paragraphes d'un fichier .sources : [(début, fin)], fin exclue. Les commentaires avant un paragraphe n'en sont pas."""
    found, start = [], None
    for i, line in enumerate(lines):
        if not line.strip():
            if start is not None:
                found.append((start, i))
                start = None
        elif start is None and not line.lstrip().startswith("#"):
            start = i
    if start is not None:
        found.append((start, len(lines)))
    return found


def _deb822_fields(lines, start, end):
    """Champs d'un paragraphe : {nom en minuscules : (première ligne, dernière ligne, valeur)}."""
    fields, key = {}, None
    for i in range(start, end):
        line = lines[i]
        if line.lstrip().startswith("#"):
            continue
        if line[:1] in (" ", "\t") and key:
            first, _last, value = fields[key]
            fields[key] = (first, i, (value + " " + line.strip()).strip())
            continue
        name, sep, value = line.partition(":")
        if sep and re.fullmatch(r"[A-Za-z0-9-]+", name.strip()):
            key = name.strip().lower()
            fields[key] = (i, i, value.strip())
    return fields


def apt_source_entries():
    """Dépôts APT actifs (paquets binaires) : [(adresse, suite, composants)]."""
    entries = []
    for path in apt_source_files():
        try:
            lines = _read(path).split("\n")
        except OSError:
            continue
        if path.endswith(".sources"):
            for start, end in _deb822_stanzas(lines):
                f = _deb822_fields(lines, start, end)
                if f.get("enabled", (0, 0, "yes"))[2].lower() == "no" or "deb" not in f.get("types", (0, 0, ""))[2].split():
                    continue
                for uri in f.get("uris", (0, 0, ""))[2].split():
                    for suite in f.get("suites", (0, 0, ""))[2].split():
                        entries.append((uri, suite, f.get("components", (0, 0, ""))[2].split()))
        else:
            for line in lines:
                m = ONE_LINE_SOURCE.match(line)
                if m and m.group("type") == "deb":
                    entries.append((m.group("uri"), m.group("suite"), m.group("rest").split("#")[0].split()))
    return entries


def suite_for(suite, old, new):
    """Suite d'un dépôt pour la nouvelle version : bookworm → trixie, bookworm-security → trixie-security,
    bullseye/updates → trixie-security ; None pour une suite sans rapport (stable, ./, nom propre d'un éditeur)."""
    if suite == old:
        return new
    if suite == old + "/updates":                   # ancien nom des mises à jour de sécurité de Debian (jusqu'à la 10)
        return new + "-security"
    if suite.startswith(old + "-") and re.fullmatch(r"[a-z]+(-[a-z]+)*", suite[len(old) + 1:]):
        return new + suite[len(old):]
    return None


def flat_uri_for(uri, old, new):
    """Dépôt « plat » (suite ./) rangé par version, comme le dépôt de loco (…/repositories/debian/bookworm/) : la même
    adresse pour la nouvelle version, ou None."""
    scheme, sep, path = uri.partition("://")
    parts = path.split("/")
    if not sep or old not in parts[1:]:
        return None
    return scheme + "://" + "/".join(new if i and part == old else part for i, part in enumerate(parts))


def _disabled_note(old, new):
    return t(f"# loco ({old} → {new}) : rien pour {new} à cette adresse, dépôt désactivé",
             f"# loco ({old} → {new}): nothing for {new} at this address, repository disabled",
             f"# loco ({old} → {new}): nada para {new} en esta dirección, repositorio desactivado")


def _retarget_lines(lines, old, new, exists, moved, disabled):
    changed = False
    for i, line in enumerate(lines):
        m = ONE_LINE_SOURCE.match(line)
        if not m:
            continue
        uri, suite = m.group("uri"), m.group("suite")
        components = m.group("rest").split("#")[0].split()
        if suite.endswith("/"):
            new_uri, new_suite = flat_uri_for(uri, old, new), suite
        else:
            new_uri, new_suite = uri, suite_for(suite, old, new)
        if new_uri is None or new_suite is None:
            continue
        changed = True
        if exists(new_uri, new_suite):
            lines[i] = (m.group("lead") + m.group("type") + m.group("sp1") + (m.group("opts") or "") + new_uri
                        + m.group("sp2") + new_suite + m.group("rest"))
            moved.append({"uri": new_uri, "suite": new_suite, "components": components})
        else:
            lines[i] = _disabled_note(old, new) + "\n# " + line
            disabled.append(f"{new_uri} {new_suite}")
    return changed


def _retarget_deb822(lines, old, new, exists, moved, disabled):
    changed = False
    for start, end in reversed(_deb822_stanzas(lines)):     # de la fin : un ajout ne décale pas les paragraphes à venir
        f = _deb822_fields(lines, start, end)
        if "uris" not in f or "suites" not in f or f.get("enabled", (0, 0, "yes"))[2].lower() == "no":
            continue
        uris, suites = f["uris"][2].split(), f["suites"][2].split()
        components = f.get("components", (0, 0, ""))[2].split()
        edits, keep = {}, True
        if suites and all(s.endswith("/") for s in suites):
            new_uris = [flat_uri_for(u, old, new) or u for u in uris]
            if new_uris == uris:
                continue
            if all(exists(u, suites[0]) for u in new_uris):
                edits["uris"] = " ".join(new_uris)
                moved.extend({"uri": u, "suite": suites[0], "components": components} for u in new_uris)
            else:
                keep = False
                disabled.extend(f"{u} {suites[0]}" for u in new_uris)
        else:
            kept, touched = [], False
            for suite in suites:
                new_suite = suite_for(suite, old, new)
                if new_suite is None:
                    kept.append(suite)
                    continue
                touched = True
                if uris and exists(uris[0], new_suite):
                    kept.append(new_suite)
                    moved.extend({"uri": u, "suite": new_suite, "components": components} for u in uris)
                else:
                    disabled.extend(f"{u} {new_suite}" for u in uris)
            if not touched:
                continue
            if kept:
                edits["suites"] = " ".join(kept)
            else:
                keep = False
        changed = True
        if not keep:
            if "enabled" in f:
                edits["enabled"] = "no"
            else:
                lines[end:end] = [_disabled_note(old, new), "Enabled: no"]
        for key in sorted(edits, key=lambda k: f[k][0], reverse=True):
            first, last, _value = f[key]
            label = lines[first].split(":", 1)[0].strip()
            lines[first:last + 1] = (([_disabled_note(old, new)] if key == "enabled" else []) + [f"{label}: {edits[key]}"])
    return changed


def retarget_sources(texts, old, new, exists):
    """Dépôts APT passés de la version old à new. texts : {fichier : contenu} ; exists(adresse, suite) dit si cette
    suite est publiée à cette adresse. Renvoie ({fichier : contenu} des fichiers changés, [dépôts passés], [dépôts
    désactivés]). Un dépôt sans rien pour la nouvelle version est désactivé (commenté), jamais supprimé."""
    changed, moved, disabled = {}, [], []
    for path, text in texts.items():
        lines = text.split("\n")
        retarget = _retarget_deb822 if path.endswith(".sources") else _retarget_lines
        if retarget(lines, old, new, exists, moved, disabled):
            changed[path] = "\n".join(lines)
    return changed, moved, disabled


def debian_archive(codename):
    """Adresse de l'archive Debian du poste (dépôt « main » de sa version, hors sécurité), ou None."""
    for uri, suite, components in apt_source_entries():
        if suite == codename and "main" in components and "security" not in uri:
            return uri.rstrip("/")
    return None


def debian_offer(rel):
    """Debian : la version suivante, si son archive la publie déjà comme version stable (ou oldstable)."""
    current, codename = _major(rel.get("VERSION_ID")), rel.get("VERSION_CODENAME") or ""
    if current is None or not codename:
        return None                                 # testing, sid : rien à proposer
    base = debian_archive(codename)
    if not base:
        return None
    suites = [DEBIAN_CODENAMES[current + 1]] if current + 1 in DEBIAN_CODENAMES else ["stable", "oldstable"]
    for suite in suites:
        fields = release_fields(fetch_small(f"{base}/dists/{suite}/Release") or "")
        name = fields.get("Codename", "")
        if (_major(fields.get("Version")) == current + 1 and fields.get("Suite") in ("stable", "oldstable", "oldoldstable")
                and CODENAME_RE.fullmatch(name)):
            return {"kind": "debian", "version": str(current + 1), "codename": name, "name": f"Debian {current + 1} ({name})"}
    return None


def _ubuntu_prompt():
    try:
        found = re.search(r"^\s*Prompt\s*=\s*(\w+)", _read("/etc/update-manager/release-upgrades"), re.M)
    except OSError:
        found = None
    return found.group(1).lower() if found else "lts"


def ubuntu_offer(rel):
    """Ubuntu : la version que proposerait do-release-upgrade, selon le réglage du poste (LTS seulement par défaut)."""
    if shutil.which("do-release-upgrade"):
        code, out = run(["do-release-upgrade", "-c"], timeout=180)
        found = re.search(r"New release '([^']{1,40})' available", out)
        version = re.match(r"\d+\.\d+", found.group(1)) if found and code == 0 else None
        return {"kind": "ubuntu", "version": version.group(0), "name": "Ubuntu " + found.group(1).strip()} if version else None
    # Outil absent (image minimale) : la même liste des versions, lue directement.
    prompt = _ubuntu_prompt()
    if prompt == "never":
        return None
    url = "https://changelogs.ubuntu.com/meta-release" + ("-lts" if prompt == "lts" else "")
    current = tuple(int(x) for x in re.findall(r"\d+", rel.get("VERSION_ID") or ""))
    best = None
    for block in (fetch_small(url) or "").split("\n\n"):
        fields = release_fields(block)
        version = tuple(int(x) for x in re.findall(r"\d+", fields.get("Version", "")))
        if (fields.get("Supported") == "1" and version[:2] > current[:2] and (prompt != "lts" or "LTS" in fields.get("Version", ""))
                and (best is None or version < best[0])):
            best = (version, fields)
    if best is None or len(best[0]) < 2:
        return None
    return {"kind": "ubuntu", "version": "%d.%02d" % best[0][:2], "name": "Ubuntu " + best[1].get("Version", "")[:40]}


def _dnf_proxy():
    for path in ("/etc/dnf/dnf.conf", "/etc/yum.conf"):
        try:
            found = re.search(r"^\s*proxy\s*=\s*(\S+)", _read(path), re.M)
        except OSError:
            continue
        if found and found.group(1).lower() not in ("_none_", "none"):
            return found.group(1)
    return ""


def fedora_offer(rel):
    """Fedora : la version suivante, dès qu'elle est publiée (état « current » chez Fedora)."""
    current = _major(rel.get("VERSION_ID"))
    if current is None or os.path.exists("/run/ostree-booted"):    # Silverblue, Kinoite… : rpm-ostree, pas dnf
        return None
    text = fetch_small(f"https://bodhi.fedoraproject.org/releases/F{current + 1}", proxy=_dnf_proxy() or "")
    if text and json.loads(text).get("state") == "current":
        return {"kind": "fedora", "version": str(current + 1), "name": f"Fedora Linux {current + 1}"}
    return None


def release_offer(state):
    """Nouvelle version majeure proposée à ce poste, ou None. Cherchée au plus une fois par jour ; un réseau en panne
    garde la réponse précédente."""
    rel = os_release()
    kind = rel.get("ID", "")
    finder = {"debian": debian_offer, "ubuntu": ubuntu_offer, "fedora": fedora_offer}.get(kind)
    if finder is None or upgrade_job():
        return None
    cached = state.get("release") if isinstance(state, dict) and isinstance(state.get("release"), dict) else {}
    base = f"{kind} {rel.get('VERSION_ID', '')}"
    same = cached.get("base") == base
    if same and time.time() - cached.get("checked", 0) < RELEASE_CHECK_HOURS * 3600:
        return cached.get("offer")
    try:
        offer = finder(rel)
    except Exception as e:      # noqa: BLE001 - cette recherche ne doit jamais faire échouer l'inventaire
        log(t(f"nouvelle version du système non vérifiée : {e}", f"new system version not checked: {e}", f"nueva versión del sistema no comprobada: {e}"))
        return cached.get("offer") if same else None
    if isinstance(state, dict):
        state["release"] = {"base": base, "checked": time.time(), "offer": offer}
    return offer


def upgrade_job():
    job = load(UPGRADE_JOB)
    return job if isinstance(job.get("id"), int) and job.get("kind") in UPGRADE_KINDS else None


def save_job(job):
    os.makedirs(UPGRADE_DIR, mode=0o700, exist_ok=True)
    save(UPGRADE_JOB, job)


def _log_tail(lines=150):
    try:
        with open(UPGRADE_LOG, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200000))
            return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-lines:])
    except OSError:
        return ""


def upgrade_output(notes):
    """Compte rendu d'une mise à niveau : ses étapes, puis la fin de son journal."""
    tail = _log_tail()
    return "\n".join(notes) + ("\n\n" + t(f"Fin du journal ({UPGRADE_LOG}) :", f"End of the log ({UPGRADE_LOG}):", f"Final del registro ({UPGRADE_LOG}):") + "\n" + tail if tail else "")


def finish_job(conf, job, outcome, output):
    """Résultat final de la mise à niveau : gardé sur le disque, puis rendu au serveur (à chaque contact s'il le faut)."""
    job.update(stage="done", finished=time.time(),
               result={"state": outcome, "output": output[-OUTPUT_LIMIT:], "code": 0 if outcome == "success" else 1})
    save_job(job)
    if report(conf, job["id"], outcome, job["result"]["output"], job["result"]["code"]):
        job["reported"] = True
        save_job(job)


def launch_worker(job):
    """Lance la mise à niveau dans son propre service, hors de l'agent. Faux si rien n'a pu la lancer."""
    job.update(stage="running", launched=time.time(), boot=boot_id(), pid=0, launches=job.get("launches", 0) + 1)
    save_job(job)
    program = PROGRAM if os.path.exists(PROGRAM) else os.path.abspath(__file__)
    argv = [sys.executable or "/usr/bin/python3", program, "os-upgrade"]
    if shutil.which("systemd-run") and os.path.isdir("/run/systemd/system"):
        code, out = run(["systemd-run", f"--unit=loco-os-upgrade-{job['id']}-{job['launches']}", "--collect", "--quiet",
                         "--description=loco: system upgrade", *argv], timeout=60)
        if code == 0:
            return True
        log(t(f"systemd-run : {out.strip()[:200]}", f"systemd-run: {out.strip()[:200]}", f"systemd-run: {out.strip()[:200]}"))
    try:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/",
                         close_fds=True, start_new_session=True)
        return True
    except OSError:
        return False


def worker_alive(job):
    if job.get("boot") != boot_id():
        return False                                # le poste a redémarré depuis le lancement
    if not job.get("pid"):
        return time.time() - job.get("launched", 0) < 300
    try:
        with open(f"/proc/{int(job['pid'])}/cmdline", "rb") as f:
            return b"os-upgrade" in f.read()
    except (OSError, ValueError):
        return False


def os_upgrade_start(conf, cmd):
    """Action « os-upgrade » : prépare la mise à niveau et la lance hors de l'agent, qui poursuit ses contacts."""
    target = cmd.get("target") if isinstance(cmd.get("target"), dict) else {}
    rel = os_release()
    kind, version = rel.get("ID", ""), str(target.get("version") or "")
    codename = str(target.get("codename") or "")
    if (kind not in UPGRADE_KINDS or target.get("kind") != kind or not re.fullmatch(r"\d{1,4}(\.\d{1,2})?", version)
            or (kind == "debian" and not CODENAME_RE.fullmatch(codename))):
        report(conf, cmd["id"], "failed", t("Mise à niveau du système non prise en charge sur ce poste.", "System upgrade not supported on this machine.", "Actualización del sistema no admitida en este equipo."), 1)
        return
    if upgrade_job():
        report(conf, cmd["id"], "failed", t("Une mise à niveau du système est déjà en cours sur ce poste.", "A system upgrade is already running on this machine.", "Ya hay una actualización del sistema en curso en este equipo."), 1)
        return
    job = {"id": cmd["id"], "kind": kind, "from": rel.get("PRETTY_NAME", ""), "started": time.time(),
           "target": {"version": version, "codename": codename, "name": str(target.get("name") or "")[:80]}}
    os.makedirs(UPGRADE_DIR, mode=0o700, exist_ok=True)
    with open(UPGRADE_LOG, "a", encoding="utf-8") as f:
        f.write(f"\n===== {datetime.datetime.now():%Y-%m-%d %H:%M:%S} loco {VERSION} : {job['from']} -> {job['target']['name'] or version}\n")
    if not launch_worker(job):
        finish_job(conf, job, "failed", t("Impossible de lancer la mise à niveau sur ce poste.", "Cannot start the upgrade on this machine.", "No se puede iniciar la actualización en este equipo."))


def _fedora_result(job):
    """Fedora, après le redémarrage qui installe la nouvelle version hors ligne : (résultat, compte rendu)."""
    want, rel = _major(job["target"]["version"]), os_release()
    notes = list(job.get("notes") or [])
    if _major(rel.get("VERSION_ID")) == want:
        notes.append(t(f"Passé à {rel.get('PRETTY_NAME')}.", f"Upgraded to {rel.get('PRETTY_NAME')}.", f"Actualizado a {rel.get('PRETTY_NAME')}."))
        return "success", "\n".join(notes)
    _code, journal = run(["journalctl", "-b", "-1", "--no-pager", "-n", "80", "-u", "dnf-system-upgrade.service",
                          "-u", "dnf5-offline-transaction.service"], timeout=60)
    notes.append(t(f"Le poste a redémarré mais reste en {rel.get('PRETTY_NAME')} : l'installation hors ligne n'a pas abouti.",
                   f"The machine restarted but is still on {rel.get('PRETTY_NAME')}: the offline installation did not complete.",
                   f"El equipo se reinició pero sigue en {rel.get('PRETTY_NAME')}: la instalación sin conexión no terminó."))
    return "failed", "\n".join(notes) + "\n\n" + journal.strip()[-20000:]


def os_upgrade_poll(conf):
    """Suivi, à chaque contact, d'une mise à niveau lancée par loco. Renvoie l'identifiant de l'action tant qu'elle n'est
    pas soldée auprès du serveur (l'agent la déclare alors « tenue »), None sinon."""
    job = upgrade_job()
    if not job:
        return None
    stage = job.get("stage")
    if stage == "running" and not worker_alive(job):
        finish_job(conf, job, "failed", t("Mise à niveau interrompue : son processus s'est arrêté sans conclure (poste éteint ou redémarré en cours de route ?). Sur le poste : dpkg --configure -a puis apt-get full-upgrade (ou dnf distro-sync), et le journal ci-dessous.",
                                          "Upgrade interrupted: its process stopped without finishing (machine shut down or restarted midway?). On the machine: dpkg --configure -a then apt-get full-upgrade (or dnf distro-sync), and the log below.",
                                          "Actualización interrumpida: su proceso se detuvo sin terminar (¿equipo apagado o reiniciado a mitad?). En el equipo: dpkg --configure -a y luego apt-get full-upgrade (o dnf distro-sync), y el registro abajo.")
                   + "\n\n" + _log_tail())
    elif stage in ("reboot-first", "offline"):
        if boot_time() > job.get("reboot_at", 0):
            if stage == "offline":
                outcome, output = _fedora_result(job)
                finish_job(conf, job, outcome, output)
            else:
                job["rebooted"] = True
                if not launch_worker(job):
                    finish_job(conf, job, "failed", t("Impossible de reprendre la mise à niveau après le redémarrage.", "Cannot resume the upgrade after the restart.", "No se puede reanudar la actualización tras el reinicio."))
        elif time.time() - job.get("reboot_at", 0) > UPGRADE_REBOOT_WAIT:
            finish_job(conf, job, "failed", t("Le poste n'a pas redémarré comme prévu pendant la mise à niveau.", "The machine did not restart as planned during the upgrade.", "El equipo no se reinició como estaba previsto durante la actualización."))
    job = upgrade_job()
    if job and job.get("stage") == "done":
        result = job.get("result") or {}
        if not job.get("reported") and report(conf, job["id"], result.get("state", "failed"), result.get("output", ""), result.get("code", 1)):
            job["reported"] = True
            save_job(job)
        if job.get("reported"):
            try:
                os.replace(UPGRADE_JOB, UPGRADE_JOB + ".done")      # dernier compte rendu gardé pour mémoire
            except OSError:
                pass
            return None
    return job["id"] if job else None


def _size_text(n):
    value = n / 1e9
    return t(f"{value:.1f} Go".replace(".", ","), f"{value:.1f} GB", f"{value:.1f} GB".replace(".", ","))


def _apt_size(text):
    number, unit = text.split()
    return int(float(number.replace(",", "")) * {"B": 1, "kB": 1e3, "MB": 1e6, "GB": 1e9}.get(unit, 1))


def upgrade_space(out):
    """(octets à télécharger, place supplémentaire) d'après apt-get -o APT::Get::Trivial-Only=true full-upgrade."""
    need = re.search(r"Need to get ([\d.,]+ [kMG]?B)(?:/[\d.,]+ [kMG]?B)? of archives", out)
    after = re.search(r"After this operation, ([\d.,]+ [kMG]?B) (of additional disk space will be used|disk space will be freed)", out)
    download = _apt_size(need.group(1)) if need else 0
    extra = (_apt_size(after.group(1)) * (1 if "additional" in after.group(2) else -1)) if after else 0
    return download, extra


def _mount_of(path):
    path = os.path.realpath(path)
    while not os.path.ismount(path):
        path = os.path.dirname(path)
    return path


class OsUpgrade:
    """Mise à niveau vers la version majeure suivante, menée hors de l'agent (voir launch_worker) : chaque étape est
    écrite dans UPGRADE_LOG, son avancement remonte au serveur. Chaque méthode (debian, ubuntu, fedora) renvoie
    (« success » | « failed » | « reboot-first » | « offline », texte)."""

    def __init__(self, conf, job):
        self.conf, self.job = conf, job
        self.notes = list(job.get("notes") or [])
        self.progress = Progress(lambda data: report(conf, job["id"], "running", progress=data))
        self.phase, self.percent, self.span, self.phases, self.memo = "prepare", 0, (0, 100), ("download", "install"), {}
        self.lines = 0
        self.out = open(UPGRADE_LOG, "a", encoding="utf-8", errors="replace")

    def write(self, text):
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        for line in str(text).rstrip("\n").split("\n"):
            line = line.rstrip("\r").split("\r")[-1]     # ligne réécrite sur place (« Reading database … 5 % ») : son état final
            self.out.write(f"{stamp} {line}\n")
        self.out.flush()

    def note(self, text):
        self.notes.append(text)
        self.write("== " + text)

    def step(self, phase, percent, app=""):
        self.phase, self.percent = phase, percent
        self.progress("os_upgrade", phase, app=app, percent=percent, force=True)

    def cmd(self, argv, timeout=3600):
        self.write("$ " + " ".join(argv))
        code, out = run(argv, timeout=timeout, env=UPGRADE_ENV)
        if out.strip():
            self.write(out)
        if code:
            self.write(f"(code {code})")
        return code, out

    def on_line(self, line):
        """Lignes d'apt (APT::Status-Fd) et de dpkg : avancement et paquet en cours ; le reste va au journal."""
        kind, _sep, rest = line.partition(":")
        if kind in ("dlstatus", "pmstatus"):
            fields = rest.split(":")
            number = next((i for i, f in enumerate(fields) if i and re.fullmatch(r"\d+(\.\d+)?", f)), None)
            if number is not None:
                low, high = self.span
                share = float(fields[number]) / 100
                if kind == "dlstatus":
                    phase, percent = self.phases[0], low + (high - low) * 0.3 * share
                else:
                    phase, percent = self.phases[1], low + (high - low) * (0.3 + 0.7 * share)
                self.phase, self.percent = phase, int(percent)
                self.progress("os_upgrade", phase, app=":".join(fields[:number]).split(":")[0] if kind == "pmstatus" else "",
                              percent=self.percent)
            return True
        self.write(line)
        for regex, state in ((APT_UNPACK_RE, "running"), (APT_SETUP_RE, "ok"), (APT_ERR_RE, "failed")):
            found = regex.match(line)
            if found:
                self.progress.item(found.group(1), state)
                self.progress("os_upgrade", self.phase, app=found.group(1), percent=self.percent, force=state == "failed")
        return False

    def on_free_line(self, line):
        """Sortie sans pourcentage (do-release-upgrade, dnf) : la part accomplie croît avec les paquets vus."""
        self.lines += 1
        low, high = self.span
        if line.startswith(("Get:", "Fetched")) or DNF_DOWNLOAD_RE.match(line) or re.match(r"^\[\s*\d+/\d+\]", line):
            self.phase = self.phases[0]
        elif APT_UNPACK_RE.match(line) or APT_SETUP_RE.match(line) or DNF_STEP_RE.match(line):
            self.phase = self.phases[1]
        self.percent = int(low + (high - low) * (1 - 0.999 ** self.lines))
        self.on_line(line)
        self.progress("os_upgrade", self.phase, percent=self.percent)
        return False

    def apt(self, args, low, high, phases=("download", "install")):
        self.span, self.phases = (low, high), phases
        self.write("$ apt-get " + " ".join(args))
        code, _out = run_stream(APT_UPGRADE + args, self.on_line, timeout=6 * 3600, env=UPGRADE_ENV)
        if code:
            self.write(f"(code {code})")
        return code

    def stream(self, argv, low, high, phases=("download", "install"), timeout=6 * 3600):
        self.span, self.phases, self.lines = (low, high), phases, 0
        self.write("$ " + " ".join(argv))
        code, _out = run_stream(argv, self.on_free_line, timeout=timeout, env=UPGRADE_ENV)
        if code:
            self.write(f"(code {code})")
        return code

    def exists(self, uri, suite):
        """La suite est-elle publiée à cette adresse (fichier Release ou InRelease) ?"""
        key = (uri, suite)
        if key not in self.memo:
            base = uri.rstrip("/")
            prefix = (base if suite in ("./", "/") else f"{base}/{suite.strip('/')}") if suite.endswith("/") else f"{base}/dists/{suite}"
            found = False
            for name in ("InRelease", "Release"):
                try:
                    if fetch_small(f"{prefix}/{name}", limit=1) is not None:
                        found = True
                        break
                except OSError as e:
                    self.write(f"{prefix}/{name} : {e}")
            self.memo[key] = found
        return self.memo[key]

    def apt_update(self):
        code, out = apt_update()
        self.write(out)
        return code, (out.strip().splitlines() or [""])[-1][:300]

    def prepare_apt(self, rel):
        """Version actuelle cohérente et à jour avant de changer de version. Renvoie le texte d'un refus, ou ""."""
        self.step("prepare", 1)
        self.cmd(["dpkg", "--configure", "-a"], timeout=7200)
        code, reason = self.apt_update()
        if code:
            return t(f"Dépôts illisibles avant la mise à niveau : {reason}", f"Repositories unreadable before the upgrade: {reason}", f"Repositorios ilegibles antes de la actualización: {reason}")
        code, out = self.cmd(["apt-mark", "showhold"])
        held = out.split() if code == 0 else []
        if held:
            names = ", ".join(held[:12]) + (" …" if len(held) > 12 else "")
            return t(f"Paquets retenus sur le poste : {names}. Levez ces retenues (et les blocages posés dans loco) avant la mise à niveau : la nouvelle version serait sinon installée à moitié.",
                     f"Packages held on the machine: {names}. Release these holds (and the blocks set in loco) before the upgrade: otherwise the new version would be half installed.",
                     f"Paquetes retenidos en el equipo: {names}. Libere estas retenciones (y los bloqueos de loco) antes de la actualización: si no, la nueva versión quedaría a medias.")
        if self.apt(["full-upgrade"], 2, 10, ("prepare", "prepare")):
            return t("La mise à jour de la version actuelle a échoué : la mise à niveau n'a pas commencé.", "Updating the current version failed: the upgrade did not start.", "La actualización de la versión actual falló: la actualización mayor no empezó.")
        _code, audit = self.cmd(["dpkg", "--audit"])
        if audit.strip():
            return t("dpkg signale des paquets dans un état incohérent (dpkg --audit) : réparez-les avant la mise à niveau.", "dpkg reports packages in an inconsistent state (dpkg --audit): fix them before the upgrade.", "dpkg indica paquetes en un estado incoherente (dpkg --audit): repárelos antes de la actualización.")
        self.note(t(f"{rel.get('PRETTY_NAME')} : version actuelle à jour.", f"{rel.get('PRETTY_NAME')}: current version up to date.", f"{rel.get('PRETTY_NAME')}: versión actual al día."))
        return ""

    def write_sources(self, texts):
        for path, text in texts.items():
            mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o644
            tmp = path + ".loco-tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)

    def backup_sources(self, texts, old):
        """Copie des fichiers de dépôts avant leur changement : UPGRADE_DIR/sources-<ancienne version>/…"""
        folder = os.path.join(UPGRADE_DIR, f"sources-{old}")
        for path, text in texts.items():
            target = folder + path
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if not os.path.exists(target):
                with open(target, "w", encoding="utf-8") as f:
                    f.write(text)
        return folder

    def space_check(self):
        """Place disque pour la nouvelle version (archives à télécharger, place supplémentaire). (refus, texte)."""
        self.cmd(["apt-get", "clean"])
        _code, out = run(["apt-get", "-q", "-o", "APT::Get::Trivial-Only=true", "full-upgrade"], timeout=1800, env=UPGRADE_ENV)
        download, extra = upgrade_space(out)
        need = {}
        for path, amount in (("/var/cache/apt/archives", download), ("/usr", max(extra, 0))):
            try:
                st, device = os.statvfs(path), os.stat(path).st_dev
            except OSError:
                continue
            need.setdefault(device, [_mount_of(path), 0, st.f_bavail * st.f_frsize])[1] += amount
        for mount, amount, free in need.values():
            wanted = int(amount * 1.1) + 300 * 1000 * 1000 if amount else 0
            if wanted > free:
                return True, t(f"Place insuffisante pour la mise à niveau : environ {_size_text(wanted)} nécessaires sur {mount}, {_size_text(free)} libres. Rien n'a été installé.",
                               f"Not enough space for the upgrade: about {_size_text(wanted)} needed on {mount}, {_size_text(free)} free. Nothing was installed.",
                               f"Espacio insuficiente para la actualización: unos {_size_text(wanted)} necesarios en {mount}, {_size_text(free)} libres. No se instaló nada.")
        return False, (t(f"À télécharger : {_size_text(download)}.", f"To download: {_size_text(download)}.", f"Por descargar: {_size_text(download)}.") if download else "")

    def debian(self):
        rel, target = os_release(), self.job["target"]
        want, new = _major(target.get("version")), target.get("codename") or ""
        current, old = _major(rel.get("VERSION_ID")), rel.get("VERSION_CODENAME") or ""
        if current is not None and current == want:
            return "success", t(f"Le poste est déjà en {rel.get('PRETTY_NAME')}.", f"The machine is already on {rel.get('PRETTY_NAME')}.", f"El equipo ya está en {rel.get('PRETTY_NAME')}.")
        if current is None or want != current + 1 or not CODENAME_RE.fullmatch(new) or not CODENAME_RE.fullmatch(old):
            return "failed", t("Seule la version qui suit celle du poste peut être installée.", "Only the version following the machine's one can be installed.", "Solo se puede instalar la versión siguiente a la del equipo.")
        refused = self.prepare_apt(rel)
        if refused:
            return "failed", refused
        self.step("sources", 11)
        texts = {}
        for path in apt_source_files():
            texts[path] = _read(path)
        changed, moved, disabled = retarget_sources(texts, old, new, self.exists)
        if not any(m["suite"] == new and "main" in m["components"] for m in moved):
            return "failed", t(f"Aucun dépôt Debian de {new} trouvé à partir de ceux du poste : rien n'a été changé.", f"No Debian {new} repository found from the machine's repositories: nothing was changed.", f"No se encontró ningún repositorio Debian {new} a partir de los del equipo: no se cambió nada.")
        before = {path: texts[path] for path in changed}
        folder = self.backup_sources(before, old)
        self.write_sources(changed)
        self.note(t(f"Dépôts passés de {old} à {new} (copie des anciens fichiers : {folder}).", f"Repositories moved from {old} to {new} (copy of the old files: {folder}).", f"Repositorios pasados de {old} a {new} (copia de los archivos antiguos: {folder})."))
        for item in disabled:
            self.note(t(f"Dépôt désactivé, rien pour {new} à cette adresse : {item}", f"Repository disabled, nothing for {new} at this address: {item}", f"Repositorio desactivado, nada para {new} en esta dirección: {item}"))
        code, reason = self.apt_update()
        if code == 0:
            refused, text = self.space_check()
        else:
            refused, text = True, t(f"Dépôts de {new} illisibles : {reason}", f"{new} repositories unreadable: {reason}", f"Repositorios de {new} ilegibles: {reason}")
        if refused:
            self.write_sources(before)
            self.apt_update()
            return "failed", text + " " + t("Les dépôts ont été remis comme avant.", "The repositories were put back as before.", "Los repositorios se dejaron como antes.")
        if text:
            self.note(text)
        self.step("download", 15)
        code = self.apt(["upgrade"], 15, 45) or self.apt(["full-upgrade"], 45, 97)
        if code:
            self.note(t("Échec en cours de route : reprise (dpkg --configure -a, apt-get -f install, apt-get full-upgrade).", "Failure midway: retrying (dpkg --configure -a, apt-get -f install, apt-get full-upgrade).", "Fallo a mitad: nuevo intento (dpkg --configure -a, apt-get -f install, apt-get full-upgrade)."))
            self.cmd(["dpkg", "--configure", "-a"], timeout=7200)
            self.apt(["-f", "install"], 90, 94)
            code = self.apt(["full-upgrade"], 94, 98)
        return self.verdict(code, want)

    def verdict(self, code, want):
        rel = os_release()
        reached = (_major(rel.get("VERSION_ID")) == _major(want)) if "." not in str(want) else rel.get("VERSION_ID") == want
        if code == 0 and reached:
            return "success", t(f"Passé à {rel.get('PRETTY_NAME')}. Redémarrage dans une minute.", f"Upgraded to {rel.get('PRETTY_NAME')}. Rebooting in one minute.", f"Actualizado a {rel.get('PRETTY_NAME')}. Reinicio en un minuto.")
        if reached:
            return "failed", t(f"Le poste est passé en {rel.get('PRETTY_NAME')}, mais des paquets n'ont pas pu être installés : voir le journal ci-dessous. Il n'est pas redémarré.", f"The machine is now on {rel.get('PRETTY_NAME')}, but some packages could not be installed: see the log below. It was not restarted.", f"El equipo pasó a {rel.get('PRETTY_NAME')}, pero algunos paquetes no se pudieron instalar: vea el registro abajo. No se reinició.")
        return "failed", t(f"La mise à niveau s'est arrêtée en cours de route (le poste est encore en {rel.get('PRETTY_NAME')}) : voir le journal ci-dessous. Il n'est pas redémarré.", f"The upgrade stopped midway (the machine is still on {rel.get('PRETTY_NAME')}): see the log below. It was not restarted.", f"La actualización se detuvo a mitad (el equipo sigue en {rel.get('PRETTY_NAME')}): vea el registro abajo. No se reinició.")

    def ubuntu(self):
        rel, target = os_release(), self.job["target"]
        want = target.get("version") or ""
        if rel.get("VERSION_ID") == want:
            return "success", t(f"Le poste est déjà en {rel.get('PRETTY_NAME')}.", f"The machine is already on {rel.get('PRETTY_NAME')}.", f"El equipo ya está en {rel.get('PRETTY_NAME')}.")
        refused = self.prepare_apt(rel)
        if refused:
            return "failed", refused
        if not shutil.which("do-release-upgrade") and (self.apt(["install", "ubuntu-release-upgrader-core"], 10, 11, ("prepare", "prepare"))
                                                        or not shutil.which("do-release-upgrade")):
            return "failed", t("L'outil de mise à niveau d'Ubuntu (do-release-upgrade) n'a pas pu être installé.", "Ubuntu's upgrade tool (do-release-upgrade) could not be installed.", "No se pudo instalar la herramienta de actualización de Ubuntu (do-release-upgrade).")
        if reboot_required() and not self.job.get("rebooted"):
            return "reboot-first", t("Redémarrage nécessaire avant la mise à niveau (mises à jour en attente) : le poste redémarre, puis elle reprend.", "A restart is needed before the upgrade (pending updates): the machine restarts, then the upgrade resumes.", "Hace falta reiniciar antes de la actualización (actualizaciones pendientes): el equipo se reinicia y luego continúa.")
        loco = {path: _read(path) for path in LOCO_SOURCES if os.path.exists(path)}
        old = rel.get("VERSION_CODENAME") or ""
        self.step("download", 12)
        code = self.stream(["do-release-upgrade", "-f", "DistUpgradeViewNonInteractive"], 12, 97, timeout=8 * 3600)
        after = os_release()
        new = after.get("VERSION_CODENAME") or ""
        if loco and new and new != old and CODENAME_RE.fullmatch(old):
            # do-release-upgrade désactive les dépôts tiers, dont celui de loco : il est remis, pour la nouvelle version.
            changed, _moved, disabled = retarget_sources(loco, old, new, self.exists)
            restored = dict(loco)
            restored.update(changed)
            self.write_sources(restored)
            for item in disabled:
                self.note(t(f"Dépôt de loco désactivé, rien pour {new} à cette adresse : {item} (créez-le dans Linux › Paquets).", f"loco repository disabled, nothing for {new} at this address: {item} (create it in Linux › Packages).", f"Repositorio de loco desactivado, nada para {new} en esta dirección: {item} (créelo en Linux › Paquetes)."))
            self.apt_update()
        if after.get("VERSION_ID") != want:
            try:
                self.write("--- /var/log/dist-upgrade/main.log\n" + "\n".join(_read("/var/log/dist-upgrade/main.log", 2000000).splitlines()[-120:]))
            except OSError:
                pass
        return self.verdict(code, want)

    def dnf(self, args, low, high, phases=("download", "install")):
        return self.stream(["dnf", "-y", *args], low, high, phases)

    def fedora(self):
        rel, target = os_release(), self.job["target"]
        want, current = _major(target.get("version")), _major(rel.get("VERSION_ID"))
        if current is not None and current == want:
            return "success", t(f"Le poste est déjà en {rel.get('PRETTY_NAME')}.", f"The machine is already on {rel.get('PRETTY_NAME')}.", f"El equipo ya está en {rel.get('PRETTY_NAME')}.")
        if current is None or want != current + 1 or not shutil.which("dnf"):
            return "failed", t("Seule la version qui suit celle du poste peut être installée.", "Only the version following the machine's one can be installed.", "Solo se puede instalar la versión siguiente a la del equipo.")
        self.step("prepare", 1)
        if self.dnf(["upgrade", "--refresh"], 2, 10, ("prepare", "prepare")):
            return "failed", t("La mise à jour de la version actuelle a échoué : la mise à niveau n'a pas commencé.", "Updating the current version failed: the upgrade did not start.", "La actualización de la versión actual falló: la actualización mayor no empezó.")
        self.note(t(f"{rel.get('PRETTY_NAME')} : version actuelle à jour.", f"{rel.get('PRETTY_NAME')}: current version up to date.", f"{rel.get('PRETTY_NAME')}: versión actual al día."))
        dnf5 = "dnf5" in os.path.realpath(shutil.which("dnf"))
        if not dnf5 and run(["rpm", "-q", "python3-dnf-plugin-system-upgrade"])[0] != 0 and self.dnf(["install", "python3-dnf-plugin-system-upgrade"], 10, 11, ("prepare", "prepare")):
            return "failed", t("Le module system-upgrade de dnf n'a pas pu être installé.", "dnf's system-upgrade plugin could not be installed.", "No se pudo instalar el módulo system-upgrade de dnf.")
        self.step("download", 12)
        if self.dnf(["system-upgrade", "download", f"--releasever={want}"], 12, 90, ("download", "download")):
            return "failed", t(f"Les paquets de Fedora {want} n'ont pas pu être préparés (voir le journal) : rien n'a été installé. Un conflit de dépendances se règle sur le poste, par exemple avec dnf system-upgrade download --releasever={want} --allowerasing.",
                               f"Fedora {want} packages could not be prepared (see the log): nothing was installed. A dependency conflict is solved on the machine, for example with dnf system-upgrade download --releasever={want} --allowerasing.",
                               f"No se pudieron preparar los paquetes de Fedora {want} (vea el registro): no se instaló nada. Un conflicto de dependencias se resuelve en el equipo, por ejemplo con dnf system-upgrade download --releasever={want} --allowerasing.")
        return "offline", t(f"Paquets de Fedora {want} téléchargés : le poste redémarre pour les installer hors ligne (plusieurs minutes, poste indisponible), puis loco vérifie la version.",
                            f"Fedora {want} packages downloaded: the machine restarts to install them offline (several minutes, machine unavailable), then loco checks the version.",
                            f"Paquetes de Fedora {want} descargados: el equipo se reinicia para instalarlos sin conexión (varios minutos, equipo no disponible) y luego loco comprueba la versión.")


def os_upgrade_worker():
    """Commande « os-upgrade » (lancée par launch_worker) : la mise à niveau elle-même, jusqu'à son résultat."""
    job = upgrade_job()
    if not job or job.get("stage") != "running":
        return 1
    lock = open(os.path.join(UPGRADE_DIR, "worker.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    job.update(pid=os.getpid(), boot=boot_id())
    save_job(job)
    conf = load(CONFIG)
    work = OsUpgrade(conf, job)
    try:
        outcome, text = getattr(work, job["kind"])()
    except Exception as e:                          # l'action ne doit jamais rester sans résultat
        outcome, text = "failed", t("Erreur inattendue de la mise à niveau : ", "Unexpected upgrade error: ", "Error inesperado de la actualización: ") + f"{type(e).__name__}: {e}"
    work.note(text)
    if outcome in ("reboot-first", "offline"):
        job.update(stage=outcome, reboot_at=time.time(), notes=work.notes)
        save_job(job)
        work.step(outcome, max(work.percent, 12))
        if outcome == "offline":
            work.cmd(["dnf", "-y", "system-upgrade", "reboot"], timeout=600)      # redémarre le poste tout de suite
        else:
            subprocess.run(["shutdown", "-r", "+1", t("loco : redémarrage avant la mise à niveau du système", "loco: reboot before the system upgrade", "loco: reinicio antes de la actualización del sistema")], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return 0
    finish_job(conf, job, outcome, upgrade_output(work.notes))
    if outcome == "success":
        subprocess.run(["shutdown", "-r", "+1", t("loco : redémarrage après la mise à niveau du système", "loco: reboot after the system upgrade", "loco: reinicio tras la actualización del sistema")], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return 0


# --------------------------------------------------------------------------- agent Wazuh (fonctionnalité facultative de loco)

WAZUH_HOME = "/var/ossec"


def wazuh_alive(daemon):
    """Un processus Wazuh tourne : son fichier pid (var/run/<daemon>-<pid>.pid) désigne un processus vivant."""
    try:
        for name in os.listdir(os.path.join(WAZUH_HOME, "var", "run")):
            found = re.fullmatch(re.escape(daemon) + r"-(\d+)\.pid", name)
            if found and os.path.isdir("/proc/" + found.group(1)):
                return True
    except OSError:
        pass
    return False


def wazuh_state():
    """État de l'agent Wazuh du poste, lu sur place : installé, version, service en marche, lien avec le manager,
    identité chez Wazuh. Jamais la clé de l'agent : de client.keys, seuls le numéro et le nom sont lus.
    Sur le manager Wazuh lui-même, /var/ossec est celui du manager : il est dit tel quel (rôle « manager »), et son
    client.keys, qui liste les agents inscrits, n'est pas lu."""
    control = os.path.join(WAZUH_HOME, "bin", "wazuh-control")
    if not os.path.isfile(control):
        return {"installed": False}
    code, text = run([control, "info"], timeout=20)
    info = dict(re.findall(r'^(WAZUH_[A-Z]+)="?([^"\n]*)"?', text, re.M)) if code == 0 else {}
    version = info.get("WAZUH_VERSION", "").strip().lstrip("v")[:20]
    kind = info.get("WAZUH_TYPE") or ("server" if os.path.isfile(os.path.join(WAZUH_HOME, "bin", "wazuh-analysisd")) else "agent")
    if kind == "server":
        return {"installed": False, "role": "manager", "version": version, "active": wazuh_alive("wazuh-remoted")}
    out = {"installed": True, "version": version, "active": wazuh_alive("wazuh-agentd"), "status": "", "manager": "", "id": "", "name": ""}
    try:
        with open(os.path.join(WAZUH_HOME, "var", "run", "wazuh-agentd.state")) as f:
            found = re.search(r"^status='(\w+)'", f.read(), re.M)
        if found and out["active"]:
            out["status"] = found.group(1)
    except OSError:
        pass
    try:
        with open(os.path.join(WAZUH_HOME, "etc", "ossec.conf"), errors="replace") as f:
            found = re.search(r"<client>.*?<address>\s*([^<\s]+)\s*</address>", f.read(), re.S)
        if found:
            out["manager"] = found.group(1)[:255]
    except OSError:
        pass
    try:
        with open(os.path.join(WAZUH_HOME, "etc", "client.keys"), errors="replace") as f:
            fields = f.readline().split()
        if len(fields) >= 2:
            out["id"], out["name"] = fields[0][:8], fields[1][:128]
    except OSError:
        pass
    return out


def wazuh_last_errors(limit=2):
    """Dernières erreurs écrites par l'agent Wazuh dans son journal (nom déjà pris sur le manager, mot de passe refusé,
    manager injoignable…) : elles disent pourquoi l'enrôlement n'aboutit pas."""
    try:
        with open(os.path.join(WAZUH_HOME, "logs", "ossec.log"), "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 16384))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    found = [re.sub(r"^\S+ \S+ ", "", line).strip()[:300] for line in lines if ": ERROR: " in line]
    return list(dict.fromkeys(found))[-limit:]


def wazuh_set_manager(manager):
    """Adresse du manager dans ossec.conf (poste déjà équipé : le paquet ne la réécrit pas à la mise à jour)."""
    path = os.path.join(WAZUH_HOME, "etc", "ossec.conf")
    with open(path, errors="replace") as f:
        text = f.read()
    changed, count = re.subn(r"(<client>.*?<address>)[^<]*(</address>)", lambda m: m.group(1) + manager + m.group(2), text, count=1, flags=re.S)
    if count and changed != text:
        tmp = path + ".loco"
        with open(tmp, "w") as f:
            f.write(changed)
        shutil.copymode(path, tmp)
        shutil.chown(tmp, os.stat(path).st_uid, os.stat(path).st_gid)
        os.replace(tmp, path)
        return True
    return False


def wazuh_apply(server, cmd):
    """Installe l'agent Wazuh remis par loco (paquet vérifié par son empreinte), réglé pour le manager, ou le retire.
    Le mot de passe d'enrôlement va dans le fichier que lit l'agent Wazuh, jamais dans une commande ni dans la sortie."""
    spec = cmd.get("wazuh") if isinstance(cmd.get("wazuh"), dict) else {}
    fam = family()
    if fam not in ("debian", "rhel"):
        return 1, t("gestionnaire de paquets non reconnu", "unrecognised package manager", "gestor de paquetes no reconocido")
    if wazuh_state().get("role") == "manager":
        return 1, t("Ce poste est le manager Wazuh : loco n'y pose ni n'y retire d'agent.",
                    "This machine is the Wazuh manager: loco neither installs nor removes an agent on it.",
                    "Este equipo es el manager de Wazuh: loco no instala ni retira ningún agente en él.")
    logs = []
    if spec.get("op") == "remove":
        if not os.path.isdir(WAZUH_HOME):
            return 0, t("L'agent Wazuh n'est pas installé sur ce poste.", "The Wazuh agent is not installed on this machine.", "El agente Wazuh no está instalado en este equipo.")
        run(["systemctl", "disable", "--now", "wazuh-agent"], timeout=120)
        if fam == "debian":
            code, out = run(["apt-get", "-y", "-q", "-o", "DPkg::Lock::Timeout=300", "purge", "wazuh-agent"])
        else:
            code, out = run(["dnf" if shutil.which("dnf") else "yum", "-y", "remove", "wazuh-agent"])
        logs.append(out)
        if code == 0:
            logs.append(t("Agent Wazuh retiré du poste.", "Wazuh agent removed from the machine.", "Agente Wazuh retirado del equipo."))
        return code, "\n".join(logs)
    package = spec.get("package") if isinstance(spec.get("package"), dict) else {}
    manager, group = str(spec.get("manager") or ""), str(spec.get("group") or "")
    name = os.path.basename(str(package.get("file") or ""))
    if (spec.get("op") != "install" or not re.fullmatch(r"[A-Za-z0-9.:\[\]-]{1,253}", manager) or not re.fullmatch(r"[A-Za-z0-9_.,-]{0,300}", group)
            or not re.fullmatch(r"wazuh-agent[A-Za-z0-9_.-]+\.(deb|rpm)", name) or not str(package.get("url") or "").startswith("/agent/wazuh/")):
        return 1, t("Commande Wazuh incomplète.", "Incomplete Wazuh command.", "Orden Wazuh incompleta.")
    already = os.path.isfile(os.path.join(WAZUH_HOME, "bin", "wazuh-control"))
    work = tempfile.mkdtemp(prefix="loco-wazuh-")
    try:
        data = download(server, package["url"], timeout=900)
        if hashlib.sha256(data).hexdigest() != str(package.get("sha256") or "").lower():
            return 1, t("Paquet de l'agent Wazuh refusé : empreinte SHA-256 incorrecte.", "Wazuh agent package refused: wrong SHA-256 checksum.", "Paquete del agente Wazuh rechazado: suma SHA-256 incorrecta.")
        path = os.path.join(work, name)
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(work, 0o755)                       # apt lit le paquet sous son compte « _apt »
        os.chmod(path, 0o644)
        # Variables de déploiement de Wazuh : lues par le paquet à sa première installation (adresse du manager, groupes).
        env = dict(ENV, WAZUH_MANAGER=manager)
        if group:
            env["WAZUH_AGENT_GROUP"] = group
        if fam == "debian":
            command = ["apt-get", "-y", "-q", "-o", "DPkg::Lock::Timeout=300", "-o", "Dpkg::Options::=--force-confdef",
                       "-o", "Dpkg::Options::=--force-confold", "install", "--allow-downgrades", path]
        else:
            command = ["dnf" if shutil.which("dnf") else "yum", "-y", "install", path]
        try:
            p = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, errors="replace",
                               env=env, timeout=1800, stdin=subprocess.DEVNULL)
            code, out = p.returncode, p.stdout
        except FileNotFoundError:
            code, out = 127, f"{command[0]} introuvable\n"
        except subprocess.TimeoutExpired:
            code, out = 124, t("délai dépassé\n", "timed out\n", "tiempo agotado\n")
        logs.extend(line for line in out.splitlines() if not re.fullmatch(r"\(Reading database \.\.\. \d+%", line.strip()))
        if code != 0:
            return code, "\n".join(logs)
    except (OSError, ValueError) as e:
        return 1, t(f"Paquet de l'agent Wazuh non reçu de loco : {e}", f"Wazuh agent package not received from loco: {e}", f"Paquete del agente Wazuh no recibido de loco: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    try:
        if already and wazuh_set_manager(manager):
            logs.append(t(f"Adresse du manager mise à jour : {manager}", f"Manager address updated: {manager}", f"Dirección del manager actualizada: {manager}"))
        secret = spec.get("password")
        if isinstance(secret, str) and secret:
            target = os.path.join(WAZUH_HOME, "etc", "authd.pass")
            fd = os.open(target + ".loco", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
            with os.fdopen(fd, "w") as f:
                f.write(secret + "\n")
            try:
                shutil.chown(target + ".loco", "root", "wazuh")
            except (LookupError, OSError):
                pass
            os.chmod(target + ".loco", 0o640)
            os.replace(target + ".loco", target)
            logs.append(t("Mot de passe d'enrôlement posé pour l'agent Wazuh.", "Enrollment password set for the Wazuh agent.", "Contraseña de inscripción puesta para el agente Wazuh."))
        elif os.path.exists(os.path.join(WAZUH_HOME, "etc", "authd.pass")):
            # Aucun mot de passe réglé dans loco : l'agent Wazuh ne doit plus en envoyer. Un manager qui n'en attend
            # pas refuse sinon l'enrôlement (« Invalid request for new agent »).
            os.unlink(os.path.join(WAZUH_HOME, "etc", "authd.pass"))
            logs.append(t("Mot de passe d'enrôlement retiré du poste : l'agent Wazuh s'enrôle sans.", "Enrollment password removed from the machine: the Wazuh agent enrolls without one.",
                          "Contraseña de inscripción retirada del equipo: el agente Wazuh se inscribe sin ella."))
    except OSError as e:
        return 1, "\n".join(logs + [t(f"Réglage de l'agent Wazuh impossible : {e}", f"Cannot configure the Wazuh agent: {e}", f"No se puede configurar el agente Wazuh: {e}")])
    run(["systemctl", "daemon-reload"], timeout=120)
    code, out = run(["systemctl", "enable", "wazuh-agent"], timeout=120)
    code, out = run(["systemctl", "restart", "wazuh-agent"], timeout=300)
    if code != 0:
        return code, "\n".join(logs + [out, t("Le service de l'agent Wazuh n'a pas démarré.", "The Wazuh agent service did not start.", "El servicio del agente Wazuh no arrancó.")])
    state = wazuh_state()
    for _wait in range(15):                         # enrôlement puis premier échange avec le manager : quelques secondes
        if state.get("status") == "connected":
            break
        time.sleep(2)
        state = wazuh_state()
    if state.get("status") == "connected":
        logs.append(t(f"Agent Wazuh {state['version']} installé et connecté au manager {manager}" + (f" (agent {state['id']} « {state['name']} »)." if state["id"] else "."),
                      f"Wazuh agent {state['version']} installed and connected to manager {manager}" + (f" (agent {state['id']} “{state['name']}”)." if state["id"] else "."),
                      f"Agente Wazuh {state['version']} instalado y conectado al manager {manager}" + (f" (agente {state['id']} «{state['name']}»)." if state["id"] else ".")))
    else:
        logs.append(t(f"Agent Wazuh {state.get('version', '')} installé et démarré ; pas encore connecté au manager {manager} (ports 1514 et 1515 à vérifier, mot de passe d'enrôlement, groupe).",
                      f"Wazuh agent {state.get('version', '')} installed and started; not connected to manager {manager} yet (check ports 1514 and 1515, the enrollment password, the group).",
                      f"Agente Wazuh {state.get('version', '')} instalado e iniciado; aún no conectado al manager {manager} (compruebe los puertos 1514 y 1515, la contraseña de inscripción, el grupo)."))
        for line in wazuh_last_errors():
            logs.append(t("Journal de l'agent Wazuh : ", "Wazuh agent log: ", "Registro del agente Wazuh: ") + line)
    return 0, "\n".join(logs)


# --------------------------------------------------------------------------- service

def report(conf, cmd_id, state, output="", code=None, inventory=None, progress=None, extra=None):
    data = {"id": cmd_id, "state": state, "output": output[-OUTPUT_LIMIT:], "exit_code": code}
    if extra:
        data.update(extra)
    if inventory is not None:
        data["inventory"] = inventory
    if progress is not None:
        data["progress"] = progress
    try:
        call(conf["server"], "/agent/api/result", data, conf["token"])
        delivered = True
    except urllib.error.HTTPError as e:
        log(t(f"résultat non transmis : {e}", f"result not sent: {e}", f"resultado no transmitido: {e}"))
        delivered = False
        if state != "running" and e.code >= 500:
            keep_result(data)
    except (OSError, ValueError) as e:
        log(t(f"résultat non transmis : {e}", f"result not sent: {e}", f"resultado no transmitido: {e}"))
        delivered = False
        # Compte rendu final gardé et rendu au contact suivant : sans lui, loco concluait à une action « interrompue »
        # alors qu'elle avait abouti.
        if state != "running":
            keep_result(data)
    if state != "running":
        action_done(cmd_id)
    return delivered


def keep_result(data):
    saved = [r for r in load(RESULTS, {"results": []}).get("results", []) if isinstance(r, dict) and r.get("id") != data["id"]]
    save(RESULTS, {"results": (saved + [data])[-20:]})


def flush_results(conf):
    """Comptes rendus restés sur le disque : remis avant le contact. Rend les actions dont le compte rendu attend encore
    (déclarées tenues, pour que loco ne les prenne pas pour des actions perdues)."""
    saved = [r for r in load(RESULTS, {"results": []}).get("results", []) if isinstance(r, dict)]
    if not saved:
        return []
    keep = []
    for data in saved:
        try:
            call(conf["server"], "/agent/api/result", data, conf["token"])
            log(t(f"compte rendu remis : action {data.get('id')}", f"result delivered: action {data.get('id')}", f"resultado entregado: acción {data.get('id')}"))
        except urllib.error.HTTPError as e:
            if e.code >= 500:
                keep.append(data)
        except (OSError, ValueError):
            keep.append(data)
    if keep:
        save(RESULTS, {"results": keep})
    else:
        try:
            os.unlink(RESULTS)
        except OSError:
            pass
    return [d["id"] for d in keep if isinstance(d.get("id"), int)]


def action_started(cmd_id, action):
    try:
        save(CURRENT, {"id": cmd_id, "action": action, "started": time.time(), "boot": boot_time(), "agent": VERSION})
    except OSError:
        pass


def action_done(cmd_id):
    current = load(CURRENT)
    if current.get("id") == cmd_id:
        try:
            os.unlink(CURRENT)
        except OSError:
            pass


def report_interrupted(conf):
    """Action restée « en cours » sur le disque au début d'un contact : l'agent ou le poste s'est arrêté pendant qu'elle
    tournait (un seul agent tourne à la fois). loco reçoit la cause trouvée ; une mise à jour coupée par la mise à jour
    de l'agent repart seule."""
    current = load(CURRENT)
    if not isinstance(current.get("id"), int):
        return
    before, now_boot = current.get("boot") or 0, boot_time()
    planned = False
    if before and now_boot and abs(now_boot - before) > 90:
        when = time.strftime("%H:%M", time.localtime(now_boot))
        why = t(f"Le poste a redémarré pendant l'action (démarrage à {when}).", f"The machine restarted during the action (booted at {when}).",
                f"El equipo se reinició durante la acción (arranque a las {when}).")
    elif current.get("agent") and current["agent"] != VERSION:
        planned = True
        why = t(f"L'agent s'est mis à jour pendant l'action ({current['agent']} → {VERSION}).",
                f"The agent updated itself during the action ({current['agent']} → {VERSION}).",
                f"El agente se actualizó durante la acción ({current['agent']} → {VERSION}).")
    else:
        why = t("L'agent s'est arrêté pendant l'action (service arrêté ou plantage) : journalctl -u loco-client.",
                "The agent stopped during the action (service stopped or crash): journalctl -u loco-client.",
                "El agente se detuvo durante la acción (servicio detenido o fallo): journalctl -u loco-client.")
    data = {"id": current["id"], "state": "interrupted", "output": why, "exit_code": None, "planned": planned}
    log(f"action {current['id']} : {why}")
    try:
        call(conf["server"], "/agent/api/result", data, conf["token"])
    except urllib.error.HTTPError as e:
        if e.code >= 500:
            keep_result(data)
    except (OSError, ValueError):
        keep_result(data)
    try:
        os.unlink(CURRENT)
    except OSError:
        pass


def run_script(cmd):
    """Script de la bibliothèque loco : contenu vérifié par son empreinte, exécuté en root (sh, Python, ou l'interpréteur du #!)."""
    script = cmd.get("script") or {}
    content = script.get("content") or ""
    platform = script.get("platform")
    if platform not in ("linux", "python"):
        return 1, t("Script destiné à un autre système.", "Script intended for another system.", "Script destinado a otro sistema.")
    if hashlib.sha256(content.encode()).hexdigest() != (script.get("sha256") or "").lower():
        return 1, t("Empreinte du script invalide : non exécuté.", "Invalid script fingerprint: not run.", "Huella del script no válida: no ejecutado.")
    python = shutil.which("python3") or shutil.which("python")
    if platform == "python" and not python:
        return 1, t("Python introuvable sur ce poste.", "Python not found on this machine.", "Python no se encuentra en este equipo.")
    fd, path = tempfile.mkstemp(prefix="loco-script-", suffix=".py" if platform == "python" else ".sh")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.chmod(path, 0o700)
        if platform == "python":
            argv = [python, path]
        else:
            argv = [path] if content.startswith("#!") else ["/bin/sh", path]
        try:
            done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                  timeout=1800, cwd="/")
        except subprocess.TimeoutExpired as e:
            return -1, ((e.output or b"").decode("utf-8", "replace") + t("\nArrêté : pas terminé après 1800 s.", "\nStopped: not finished after 1800 s.", "\nDetenido: no terminó tras 1800 s.")).strip()
        except OSError as e:
            return 1, t(f"Exécution impossible : {e}", f"Cannot run: {e}", f"No se puede ejecutar: {e}")
        return done.returncode, done.stdout.decode("utf-8", "replace").strip() or "(aucune sortie)"
    finally:
        os.unlink(path)


def self_update(conf, wanted):
    """Nouvelle version de loco sur le serveur : l'agent se met à jour (code servi par le serveur épinglé). Renvoie True
    si le programme a été remplacé : ce processus, qui garde l'ancien code en mémoire, doit alors céder la place."""
    def key(v):
        return tuple(int(x) for x in re.findall(r"\d+", v or ""))
    if not wanted or key(wanted) <= key(VERSION):
        return False
    try:
        code = download(conf["server"], "/agent/files/loco-client.py").decode()
        compile(code, PROGRAM, "exec")
    except (OSError, ValueError, SyntaxError) as e:
        log(t(f"mise à jour de l'agent impossible : {e}", f"agent update failed: {e}", f"no se pudo actualizar el agente: {e}"))
        return False
    if f'VERSION = "{wanted}"' not in code:
        return False
    tmp = PROGRAM + ".new"
    with open(tmp, "w") as f:
        f.write(code)
    os.chmod(tmp, 0o755)
    os.replace(tmp, PROGRAM)
    log(t(f"agent mis à jour : {VERSION} -> {wanted}", f"agent updated: {VERSION} -> {wanted}", f"agente actualizado: {VERSION} -> {wanted}"))
    return True


def relaunch():
    """Lance tout de suite le programme qui vient d'être installé, à la place de ce processus. Sans cela, l'ancien code
    resterait en mémoire jusqu'à la fin de la fenêtre de contacts rapprochés : il annoncerait l'ancienne version à
    chaque contact et se retéléchargerait à chaque fois. Le verrou est rendu au passage et repris par le nouveau code."""
    try:
        os.execv(PROGRAM, [PROGRAM, *sys.argv[1:]])
    except OSError as e:
        log(t(f"relance de l'agent impossible : {e}", f"agent relaunch failed: {e}", f"no se pudo relanzar el agente: {e}"))
    return 0                    # relance impossible : la minuterie lancera le nouveau code au prochain passage


def remove_local():
    holds = load(STATE).get("holds")
    away = load(STATE).get("flatpak_away")
    if away and shutil.which("flatpak"):        # plus d'agent pour rendre Flatpak à loco : remis comme avant
        flatpak_back(away, away["server"])
    if holds:
        run(["apt-mark", "unhold", *holds])       # plus d'agent pour les relâcher : rendre les paquets au système
    subprocess.run(["systemctl", "disable", "--now", "loco-client-remote.service"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["systemctl", "disable", "--now", "loco-client.timer"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for path in UNITS:
        if os.path.exists(path):
            os.unlink(path)
    subprocess.run(["systemctl", "daemon-reload"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for path in (ETC, os.path.dirname(STATE), os.path.dirname(PROGRAM)):
        shutil.rmtree(path, ignore_errors=True)
    remove_relay()                              # relais tenu par l'agent : il part avec lui
    for link in ("/usr/local/sbin/loco-client",):
        if os.path.islink(link):
            os.unlink(link)


# --------------------------------------------------------------------------- journaux du poste vers syslog (par loco)

LOG_LINES = 500                         # lignes par envoi (limite aussi côté serveur)
LOG_ROUNDS = 6                          # envois au plus par contact : la suite part au contact suivant
LOG_SECONDS = 20
LOG_MESSAGE = 4000


def journal_matches(settings):
    """Filtre journald : gravité minimale, et toute l'authentification si la sécurité est demandée."""
    level = settings.get("min") if isinstance(settings.get("min"), int) else 4
    matches = [f"PRIORITY={p}" for p in range(0, max(0, min(level, 7)) + 1)]
    return matches + (["+", "SYSLOG_FACILITY=4", "+", "SYSLOG_FACILITY=10"] if settings.get("security") else [])


def journal_entry(fields):
    """Ligne de journald (une ligne de « journalctl -o json ») -> entrée remontée à loco ; None si elle n'a pas de texte."""
    text = fields.get("MESSAGE")
    if isinstance(text, list):                  # journald donne les messages non UTF-8 sous forme d'octets
        text = bytes(b for b in text if isinstance(b, int) and 0 <= b < 256).decode("utf-8", "replace")
    if not isinstance(text, str) or not text.strip():
        return None

    def number(key, default):
        try:
            return int(fields.get(key, default))
        except (TypeError, ValueError):
            return default
    return {"t": number("__REALTIME_TIMESTAMP", 0) / 1000000 or time.time(), "p": number("PRIORITY", 6),
            "f": number("SYSLOG_FACILITY", 1), "a": str(fields.get("SYSLOG_IDENTIFIER") or fields.get("_COMM") or "-")[:48],
            "i": str(fields.get("_PID") or fields.get("SYSLOG_PID") or "-")[:16], "m": text[:LOG_MESSAGE]}


def journal_cursor():
    """Position la plus récente de journald : les journaux partent à partir de maintenant, pas tout l'historique."""
    code, out = run(["journalctl", "--no-pager", "-n", "1", "-o", "json"], timeout=30)
    try:
        return json.loads(out.splitlines()[-1]).get("__CURSOR") if code == 0 and out.strip() else None
    except ValueError:
        return None


def read_journal(settings, cursor):
    """Lignes suivant la position : (entrées, nouvelle position, reste-t-il des lignes ?). None si la position n'existe
    plus (journal purgé) : on repart de maintenant."""
    # Pas de -n : avec --after-cursor il donnerait les dernières lignes, et non les suivantes. On lit puis on s'arrête.
    process = subprocess.Popen(["journalctl", "--no-pager", "-o", "json", f"--after-cursor={cursor}", *journal_matches(settings)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=ENV, stdin=subprocess.DEVNULL)
    guard = threading.Timer(LOG_SECONDS, process.kill)
    guard.start()
    entries, last, more = [], cursor, False
    try:
        for raw in process.stdout:
            try:
                fields = json.loads(raw)
            except ValueError:
                continue
            last = fields.get("__CURSOR") or last
            entry = journal_entry(fields)
            if entry:
                entries.append(entry)
            if len(entries) >= LOG_LINES:
                more = True
                break
        if more:
            process.kill()
        code = process.wait()
        failure = process.stderr.read(4000).decode("utf-8", "replace")
    finally:
        guard.cancel()
        process.stdout.close()
        process.stderr.close()
    if not more and code != 0 and not entries and "cursor" in failure.lower():
        return None
    return entries, last, more


def forward_logs(conf, settings, state):
    """Remonte à loco les journaux du poste, si la consigne du serveur le demande. Position avancée seulement quand loco a
    relayé : si le serveur syslog est absent (503), les lignes repartent au prochain contact."""
    if not isinstance(settings, dict):
        state.pop("log_cursor", None)           # envoi coupé : à la reprise, on repart de ce moment
        state.pop("log_error", None)
        return
    if not shutil.which("journalctl"):
        if not state.get("log_error"):
            state["log_error"] = True
            call(conf["server"], "/agent/api/logs", {"entries": [], "error": "journald absent"}, conf["token"], timeout=30)
        return
    cursor = state.get("log_cursor") or journal_cursor()
    state["log_cursor"] = cursor
    if not cursor:
        return
    deadline = time.monotonic() + LOG_SECONDS
    for _round in range(LOG_ROUNDS):
        batch = read_journal(settings, cursor)
        if batch is None:
            state["log_cursor"] = journal_cursor()
            return
        entries, last, more = batch
        if entries:
            answer = call(conf["server"], "/agent/api/logs", {"entries": entries}, conf["token"], timeout=30)
            if answer.get("off"):
                return
        cursor = state["log_cursor"] = last
        save(STATE, state)
        if not more or time.monotonic() > deadline:
            return


def _apply_answer(answer, state):
    """Directives communes du serveur à chaque contact : intervalle de scan, autorités, réveil, blocages."""
    state["scan_hours"] = answer.get("scan_hours", 6)
    apply_trust(answer)
    apply_wake(answer, state)
    apply_blocks(answer, state)
    apply_https_relay(answer, state)


def _run_commands(conf, answer, state):
    """Exécute les commandes reçues du serveur. Renvoie True si l'agent doit s'arrêter là (redémarrage ou retrait)."""
    for cmd in answer.get("commands", []):
        action = cmd.get("action")
        log(t(f"action {cmd.get('id')} : {action}", f"action {cmd.get('id')}: {action}", f"acción {cmd.get('id')}: {action}"))
        report(conf, cmd["id"], "running")
        if action != "os-upgrade":              # la mise à niveau du système suit son cours hors de l'agent
            action_started(cmd["id"], action)
        if action in UPGRADE_EXCLUSIVE and upgrade_job():
            # Le serveur n'en transmet pas pendant une mise à niveau du système ; si cela arrive, rien ne la dérange.
            report(conf, cmd["id"], "failed", t("Mise à niveau du système en cours sur ce poste : action non lancée.", "System upgrade running on this machine: action not started.", "Actualización del sistema en curso en este equipo: acción no iniciada."), 1)
        elif action == "os-upgrade":
            os_upgrade_start(conf, cmd)         # elle suit son cours hors de l'agent et rend compte elle-même
        elif action == "scan":
            inv = scan(state)
            state["last_scan"] = time.time()
            report(conf, cmd["id"], "success" if not inv["error"] else "failed", inv["error"] or t("Inventaire transmis.", "Inventory sent.", "Inventario transmitido."),
                   0, inv)
        elif action == "update":
            code, out = update(cmd, Progress(lambda data, i=cmd["id"]: report(conf, i, "running", progress=data)), state)
            # Fini : loco le dit tout de suite, et l'inventaire sans nouvelle lecture des dépôts rend l'état en secondes.
            report(conf, cmd["id"], "running", progress={"step": "finish"})
            inv = scan(state, refresh=False)
            state["last_scan"] = time.time()
            reboot = cmd.get("reboot") and inv["reboot_required"] and code == 0
            report(conf, cmd["id"], "success" if code == 0 else "failed",
                   out + (t("\nRedémarrage dans une minute.", "\nRebooting in one minute.", "\nReinicio en un minuto.") if reboot else ""), code, inv)
            if reboot:
                save(STATE, state)
                subprocess.run(["shutdown", "-r", "+1", t("loco : redémarrage après mise à jour", "loco: reboot after update", "loco: reinicio tras la actualización")], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                return True
        elif action == "install-package":
            code, out = install_package(cmd)
            inv = scan(state, refresh=False)
            state["last_scan"] = time.time()
            report(conf, cmd["id"], "success" if code == 0 else "failed", out, code, inv)
        elif action == "remove-package":
            code, out = remove_package(cmd)
            inv = scan(state, refresh=False)
            state["last_scan"] = time.time()
            report(conf, cmd["id"], "success" if code == 0 else "failed", out, code, inv)
        elif action == "run-script":
            code, out = run_script(cmd)
            report(conf, cmd["id"], "success" if code == 0 else "failed", out, code)
        elif action == "wazuh":
            code, out = wazuh_apply(conf["server"], cmd)
            report(conf, cmd["id"], "success" if code == 0 else "failed", out, code, extra={"wazuh": wazuh_state()})
        elif action == "wake-relay":
            code, out = relay_wake(cmd.get("wake"))
            report(conf, cmd["id"], "success" if code == 0 else "failed", out, code)
        elif action == "reboot":
            # Tout de suite (« now ») : le résultat est déjà rendu au serveur.
            report(conf, cmd["id"], "success", t("Redémarrage du poste.", "Rebooting the machine.", "Reiniciando el equipo."), 0)
            save(STATE, state)
            subprocess.run(["shutdown", "-r", "now", t("loco : redémarrage demandé", "loco: reboot requested", "loco: reinicio solicitado")], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return True
        elif action == "uninstall":
            report(conf, cmd["id"], "success", t("Agent retiré du poste.", "Agent removed from the machine.", "Agente retirado del equipo."), 0)
            remove_local()
            log(t("agent retiré à la demande du serveur.", "agent removed at the server's request.", "agente retirado a petición del servidor."))
            return True
        else:
            report(conf, cmd["id"], "failed", t(f"Action non prise en charge sur Linux : {action}", f"Action not supported on Linux: {action}", f"Acción no admitida en Linux: {action}"), 1)
    return False


PACKAGE_SCRIPT = "/usr/share/loco-client/install.sh"
KEYLESS_SCRIPT = ("#!/bin/sh\n# loco : clé d’inscription retirée une fois le poste inscrit ; réinstaller le paquet le "
                  "réinscrit.\nexit 0\n")


def forget_package_key(path=PACKAGE_SCRIPT):
    """Poste installé par le paquet .deb ou .rpm : son script d'installation porte la clé d'inscription. Le poste
    inscrit, elle n'a plus à rester sur le disque : le script laisse la place à une note, lisible par root seul.
    Remplacement par renommage : un script encore en cours d'exécution garde son fichier d'origine."""
    try:
        with open(path, "rb") as f:
            if b"enroll --server" not in f.read(4 * 1024 * 1024):
                return False
        tmp = path + ".loco"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(KEYLESS_SCRIPT)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def service():
    conf = load(CONFIG)
    if not conf.get("token"):
        log(t("poste non inscrit : relancez la commande d'installation de l'agent.", "machine not enrolled: run the agent install command again.", "equipo no inscrito: vuelva a ejecutar el comando de instalación del agente."))
        return 1
    forget_package_key()                    # avant le verrou : même pendant une longue mise à jour du poste
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    ensure_remote_service()
    state = load(STATE)
    reapply_wake(state)
    if not upgrade_job():
        ensure_fallback(state)
    # Premier contact d'un poste : peupler sa fiche tout de suite avec la partie locale (paquets, caractéristiques —
    # sans réseau) ; le comptage des mises à jour suit avec l'inventaire complet ci-dessous.
    local = None
    if not state.get("offline") and state.get("last_scan", 0) == 0 and family() in ("debian", "rhel"):
        try:
            local = scan_local()
            first = identity()
            first["wake_error"] = state.get("wake_error", "")
            first["metrics"] = metrics(state)
            checkin(conf, dict(first, inventory=dict(local, partial=True)))
        except Exception:
            local = None            # contact partiel best-effort : s'il échoue, l'inventaire complet suit quand même
    data = identity()
    data["wake_error"] = state.get("wake_error", "")
    data["metrics"] = metrics(state)
    # Mise à niveau du système en cours (hors de l'agent) : déclarée tenue ; ni inventaire ni travail d'APT d'ici là.
    # Avant : l'action coupée par un arrêt (dite avec sa cause) et les comptes rendus restés sur le disque, rendus ;
    # ceux qui attendent encore sont tenus.
    report_interrupted(conf)
    upgrading = os_upgrade_poll(conf)
    data["holding"] = ([upgrading] if upgrading else []) + flush_results(conf)
    last = state.get("last_scan", 0)
    # Inventaire refait après un redémarrage (celui d'avant ne reflète plus les mises à jour installées) et après une
    # mise à jour de l'agent (une nouvelle version peut remonter des informations de plus, comme les paquets installés).
    # Jamais tant que loco ne répond pas : il serait refait, dépôts relus, toutes les deux minutes pour rien.
    if not upgrading and not state.get("offline") and (time.time() - last > state.get("scan_hours", 6) * 3600 or state.get("rescan") or booted_since(last)
                          or state.get("inventory_version") != VERSION):
        # Une lecture Flatpak peut bloquer dix minutes avant même le premier contact.
        flatpak_way(conf, state, joined=False)
        data["inventory"] = scan(state, local=local)
        state.update(last_scan=time.time(), rescan=_apt_lock_busy(data["inventory"].get("error") or ""), inventory_version=VERSION)
    try:
        answer = checkin(conf, data)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            log(t("jeton refusé par le serveur (poste retiré du parc ?) : réinstallez l'agent pour le réinscrire.", "token refused by the server (machine removed from the fleet?): reinstall the agent to re-enroll it.", "token rechazado por el servidor (¿equipo retirado del parque?): reinstale el agente para volver a inscribirlo."))
        else:
            log(t(f"serveur : HTTP {e.code}", f"server: HTTP {e.code}", f"servidor: HTTP {e.code}"))
        save(STATE, state)
        return 1
    except (OSError, ValueError) as e:
        log(t(f"serveur injoignable : {e}", f"server unreachable: {e}", f"servidor inaccesible: {e}"))
        # Inventaire non transmis : à refaire au prochain contact.
        if "inventory" in data:
            state["rescan"] = True
        state["offline"] = True
        save(STATE, state)
        flatpak_way(conf, state, joined=False)
        return 1
    state.pop("offline", None)                  # l'inventaire laissé de côté part au contact suivant
    flatpak_way(conf, state, joined=True)
    _apply_answer(answer, state)
    # La mise à jour de l'agent passe d'abord, comme sous Windows : les actions de cette réponse sont faites par le
    # nouveau code. Le serveur renvoie aussitôt celles que le poste relancé ne tient pas (« holding » vide).
    if self_update(conf, answer.get("agent_version")):
        save(STATE, state)
        return relaunch()
    try:
        forward_logs(conf, answer.get("syslog"), state)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass                                    # serveur syslog absent, 503 : on réessaie au prochain contact, sans bruit
    if _run_commands(conf, answer, state):
        return 0
    save(STATE, state)
    if not upgrade_job():
        ensure_desktop_backend(state)                           # poste KDE/GNOME Wayland : composants du bureau distant prêts
    save(STATE, state)
    # Contacts adaptatifs : tant que le serveur demande un intervalle court (action en attente, enchaînement d'une
    # commande), recontacter vite SANS refaire l'inventaire, jusqu'au retour au repos ou à la fin de la fenêtre active.
    # Ensuite l'agent rend la main et la minuterie systemd reprend la cadence de repos.
    deadline = time.monotonic() + ACTIVE_MAX
    while 0 < answer.get("interval", CHECKIN) < CHECKIN and time.monotonic() < deadline:
        time.sleep(answer["interval"])
        data = identity()
        data["wake_error"] = state.get("wake_error", "")
        data["metrics"] = metrics(state)
        upgrading = os_upgrade_poll(conf)
        data["holding"] = ([upgrading] if upgrading else []) + flush_results(conf)
        try:
            answer = checkin(conf, data)
        except (urllib.error.HTTPError, OSError, ValueError):
            break
        _apply_answer(answer, state)
        if self_update(conf, answer.get("agent_version")):
            save(STATE, state)
            return relaunch()
        try:
            forward_logs(conf, answer.get("syslog"), state)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        if _run_commands(conf, answer, state):
            return 0
        save(STATE, state)
    return 0


def enroll(server, key):
    os.makedirs(ETC, mode=0o700, exist_ok=True)
    conf = load(CONFIG)
    uid = conf.get("uid") or uuid.uuid4().hex
    data = identity()
    if not data["os"]["family"]:
        log(t("système non pris en charge (APT ou DNF requis).", "unsupported system (APT or DNF required).", "sistema no admitido (se requiere APT o DNF)."))
        return 1
    data.update(key=key, uid=uid)
    secret = str(conf.get("token") or "").partition(".")[2]
    if secret:
        # Réinscription : preuve que ce poste détient son jeton actuel (HMAC de son empreinte, jamais le jeton lui-même :
        # elle ne sert à rien à un autre serveur). Le serveur garde alors la fiche du poste ; sans elle, il attribue
        # une identité neuve.
        data["proof"] = hmac.new(hashlib.sha256(secret.encode()).hexdigest().encode(),
                                 f"loco-enroll-v1\n{uid}\n{key}".encode(), hashlib.sha256).hexdigest()
    # Plusieurs adresses (« https://nom:8443,https://IP:8443 ») : essayées dans l'ordre. Un nom DNS peut présenter le
    # certificat d'une autorité d'entreprise que ce poste ne reconnaît pas ; l'IP, celui de loco.
    servers = [u.strip().rstrip("/") for u in server.split(",") if SERVER_RE.match(u.strip().rstrip("/"))][:4]
    if not servers:
        log(t(f"adresse de serveur invalide : {server}", f"invalid server address: {server}", f"dirección de servidor no válida: {server}"))
        return 1
    answer = None
    for candidate in servers:
        try:
            answer = call(candidate, "/agent/api/enroll", data)
        except urllib.error.HTTPError as e:     # le serveur a répondu : ce n'est pas une question d'adresse
            log(t("clé d'inscription refusée.", "enrollment key refused.", "clave de inscripción rechazada.") if e.code == 403 else t(f"inscription refusée : HTTP {e.code}", f"enrollment refused: HTTP {e.code}", f"inscripción rechazada: HTTP {e.code}"))
            return 1
        except (OSError, ValueError) as e:
            log(t(f"serveur injoignable à {candidate} : {e}", f"server unreachable at {candidate}: {e}", f"servidor inaccesible en {candidate}: {e}"))
            continue
        server = candidate
        break
    if answer is None:
        return 1
    others = [u for u in servers if u != server]
    conf = {"server": server, "uid": answer.get("uid") or uid, "token": answer["token"],
            "enrolled": datetime.datetime.now().isoformat(timespec="seconds")}
    if others:
        conf["servers"] = others             # en secours, essayées si l'adresse retenue ne répond plus
    save(CONFIG, conf)
    save(STATE, {"rescan": True})
    log(t(f"poste inscrit auprès de {server}.", f"machine enrolled with {server}.", f"equipo inscrito en {server}."))
    return 0


def status_cmd():
    conf = load(CONFIG)
    state = load(STATE)
    scanned = state.get("last_scan")
    rows = [(t("Agent", "Agent", "Agente"), f"loco-client {VERSION}"),
            (t("Serveur", "Server", "Servidor"), conf.get("server") or t("non inscrit", "not enrolled", "no inscrito"))]
    others = known_servers(conf)[1:] if conf.get("server") else []
    if others:
        rows.append((t("De secours", "Fallback", "De reserva"), " ".join(others)))
    rows.append((t("Identifiant", "ID", "Identificador"), conf.get("uid", "-")))
    rows.append((t("Inventaire", "Inventory", "Inventario"),
                 datetime.datetime.fromtimestamp(scanned).isoformat(timespec="seconds") if scanned else t("jamais", "never", "nunca")))
    job = upgrade_job()
    if job:
        rows.append((t("Mise à niveau", "Upgrade", "Actualización"), f"{job.get('from', '?')} -> {job['target'].get('name') or job['target'].get('version')} "
                     f"({job.get('stage', '?')}, {UPGRADE_LOG})"))
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        print(f"{label.ljust(width)} : {value}")
    return 0



# --------------------------------------------------------------------------- sessions distantes natives

REMOTE_UNIT = """[Unit]
Description=loco : sessions distantes de l'agent
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
ExecStart=/usr/local/lib/loco-client/loco-client.py remote
Restart=always
RestartSec=5
TimeoutStopSec=10
KillMode=control-group
[Install]
WantedBy=multi-user.target
"""


def ensure_desktop_backend(state):
    """Sur un poste KDE ou GNOME en Wayland, installe une seule fois les composants du bureau distant (PyGObject,
    GStreamer PipeWire, et le portail pour KDE) afin d'éviter l'erreur « composants manquants » quand un administrateur
    prend la main. Rien n'est installé sur un poste sans bureau, ni sous wlroots (grim + /dev/uinput), ni sous X11."""
    if family() != "debian" or shutil.which("apt-get") is None:
        return
    try:
        uid = wayland_environment()["uid"]
    except RuntimeError:
        return                                                   # aucune session Wayland ouverte : rien à préparer
    kde = _kde_session(uid)
    if not kde and not _gnome_session(uid):
        return                                                   # wlroots ou autre : ces composants sont inutiles
    want = ["python3-gi", "gir1.2-gstreamer-1.0", "gstreamer1.0-pipewire"] + (["xdg-desktop-portal-kde"] if kde else [])
    _, out = run(["dpkg-query", "-W", "-f", "${Package} ${Status}\n"] + want, timeout=30)
    installed = {line.split(" ", 1)[0] for line in out.splitlines() if line.endswith("install ok installed")}
    missing = [p for p in want if p not in installed]
    if not missing or time.time() - state.get("desktop_deps_at", 0) < 6 * 3600:
        return                                                   # déjà présents, ou tentative récente (ne pas marteler apt)
    state["desktop_deps_at"] = time.time()
    log(t("bureau distant : installation des composants Wayland (%s).", "remote desktop: installing Wayland components (%s).",
          "escritorio remoto: instalando componentes Wayland (%s).") % ", ".join(missing))
    run(["apt-get", "install", "-y", "-q", "-o", "DPkg::Lock::Timeout=120", "--no-install-recommends"] + missing, timeout=600)


def ensure_remote_service():
    path = UNITS[2]
    try:
        with open(path) as f:
            if f.read() == REMOTE_UNIT:
                return
    except OSError:
        pass
    with open(path, "w") as f:
        f.write(REMOTE_UNIT)
    os.chmod(path, 0o644)
    subprocess.run(["systemctl", "daemon-reload"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["systemctl", "enable", "--now", "loco-client-remote.service"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class RemoteProcess:
    """PTY ou flux RFB privé, avec acquittements pour ne pas rejouer une frappe après une coupure."""
    def __init__(self, descriptor):
        self.sid, self.kind = descriptor["id"], descriptor["kind"]
        self.ack, self.seq, self.pending, self.incoming = 0, 0, b"", []
        self.state, self.error, self.process, self.master = "active", "", None, None
        self.consent_pipe, self.consent = None, ""
        try:
            if self.kind == "terminal":
                master, slave = pty.openpty()
                self.master = master
                try:
                    home = pwd.getpwuid(os.geteuid()).pw_dir
                    env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", HOME=home)
                    # Le shell de connexion joue /etc/profile puis le ~/.bashrc du poste (couleurs, alias, invite).
                    # S'il n'en ressort aucune invite colorée, en poser une par défaut pour une vraie allure de
                    # terminal — un PS1 déjà coloré ou un PROMPT_COMMAND du poste restent prioritaires.
                    default_ps1 = r"\[\e[1;32m\]\u@\h\[\e[0m\]:\[\e[1;34m\]\w\[\e[0m\]\$ "
                    env["PROMPT_COMMAND"] = "case \"$PS1\" in *'\\['*) ;; *) PS1='%s' ;; esac" % default_ps1
                    shell = "/bin/bash" if os.path.isfile("/bin/bash") else "/bin/sh"
                    bootstrap = "import fcntl,termios,os; fcntl.ioctl(0,termios.TIOCSCTTY,0); os.execv(%r,[%r,'-l'])" % (shell, shell)
                    self.process = subprocess.Popen([sys.executable, "-c", bootstrap], stdin=slave, stdout=slave, stderr=slave,
                                                    start_new_session=True, close_fds=True, env=env, cwd=home)
                finally:
                    os.close(slave)
                self.reader = self.writer = master
            elif self.kind == "desktop":
                command = [sys.executable, PROGRAM, "desktop"]
                if descriptor.get("terminal_fallback"):
                    command.append("--terminal-fallback")
                keep, reply = (), None
                if isinstance(descriptor.get("consent"), dict):
                    # Réponse de la personne devant le poste : à part, le flux RFB partant tel quel vers le navigateur.
                    self.consent_pipe, reply = os.pipe()
                    os.set_blocking(self.consent_pipe, False)
                    keep = (reply,)
                    command += [f"--consent-fd={reply}", "--consent-by=" + str(descriptor["consent"].get("by") or "")]
                    if descriptor["consent"].get("assistant"):
                        command.append("--consent-assistant")
                self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, start_new_session=True, close_fds=True, pass_fds=keep)
                if reply is not None:
                    os.close(reply)
                self.reader, self.writer = self.process.stdout.fileno(), self.process.stdin.fileno()
            elif self.kind == "files":
                self.process = subprocess.Popen([sys.executable, PROGRAM, "files"], stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                start_new_session=True, close_fds=True)
                self.reader, self.writer = self.process.stdout.fileno(), self.process.stdin.fileno()
            else:
                raise ValueError(t("Type de session inconnu", "Unknown session type", "Tipo de sesión desconocido"))
            for fd in set((self.reader, self.writer)):
                fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_NONBLOCK)
            self.resize(descriptor)
        except Exception as e:
            self.state, self.error = "closed", str(e)[:300]
            self.close()

    def resize(self, descriptor):
        if self.master is not None:
            cols, rows = max(20, min(500, int(descriptor["cols"]))), max(5, min(200, int(descriptor["rows"])))
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def update(self, descriptor):
        if descriptor["ack"] == self.seq:
            self.pending = b""
        if descriptor["state"] == "closed":
            self.close()
            return
        if self.state != "active":
            return
        self.resize(descriptor)
        for packet in descriptor["packets"]:
            seq = packet["seq"]
            if seq <= self.ack or any(seq == item[0] for item in self.incoming):
                continue
            data = base64.b64decode(packet["data"], validate=True)
            if len(data) > 256 * 1024 or sum(len(item[1]) for item in self.incoming) + len(data) > 2 * 1024 * 1024:
                raise ValueError("Saisie distante trop volumineuse")
            self.incoming.append([seq, data])
        while self.incoming:
            item = self.incoming[0]
            try:
                count = os.write(self.writer, item[1])
            except BlockingIOError:
                break
            item[1] = item[1][count:]
            if item[1]:
                break
            self.ack = item[0]
            self.incoming.pop(0)

    def payload(self):
        if self.state == "active" and not self.pending:
            try:
                parts, size, eof = [], 0, False
                while size < 256 * 1024:
                    try:
                        part = os.read(self.reader, 256 * 1024 - size)
                    except BlockingIOError:
                        break
                    if not part:
                        eof = True
                        break
                    parts.append(part); size += len(part)
                data = b"".join(parts)
                if data:
                    self.pending, self.seq = data, self.seq + 1
                elif eof:
                    self.state = "closed"
            except BlockingIOError:
                pass
            except OSError:
                self.state = "closed"
            if self.process.poll() is not None and not self.pending:
                self.state = "closed"
            if self.state == "closed":
                if self.kind in ("desktop", "files") and self.process.stderr:
                    self.error = self.process.stderr.read(1000).decode("utf-8", "replace").strip()[-300:]
                self.error = self.error or t("Session terminée.", "Session ended.", "Sesión finalizada.")
        self.read_consent()                     # après le flux : une image lue ici a forcément été précédée de la réponse
        return {"id": self.sid, "ack": self.ack, "seq": self.seq,
                "data": base64.b64encode(self.pending).decode(), "state": self.state, "error": self.error, "consent": self.consent}

    def waits(self):
        """Descripteurs dont la lecture possible appelle un échange : sortie du processus (rien à attendre tant que le
        paquet précédent n'est pas acquitté), réponse à la demande d'accord."""
        fds = []
        if self.state == "active" and self.process is not None and not self.pending and getattr(self, "reader", None) is not None:
            fds.append(self.reader)
        if self.consent_pipe is not None:
            fds.append(self.consent_pipe)
        return fds

    def read_consent(self):
        if self.consent_pipe is None:
            return
        try:
            self.consent = os.read(self.consent_pipe, 16).decode("ascii", "replace").strip()
        except BlockingIOError:
            return
        except OSError:
            pass
        os.close(self.consent_pipe)
        self.consent_pipe = None

    def close(self):
        self.state = "closed"
        if self.consent_pipe is not None:
            os.close(self.consent_pipe)
            self.consent_pipe = None
        if self.process:
            try:
                os.killpg(self.process.pid, signal.SIGHUP if self.kind == "terminal" else signal.SIGTERM)
                self.process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                if stream:
                    stream.close()
            self.process = None
        if self.master is not None:
            os.close(self.master)
            self.master = None


class RemoteTransport:
    """Connexion HTTPS persistante dédiée au flux distant (CA et nom toujours vérifiés)."""
    def __init__(self):
        self.connection, self.key = None, None

    def close(self):
        if self.connection:
            self.connection.close()
        self.connection, self.key = None, None

    def exchange(self, server, data, token):
        parsed = urllib.parse.urlsplit(server)
        ca_stamp = os.stat(CA).st_mtime_ns if os.path.isfile(CA) else None
        key = (server, ca_stamp)
        try:
            if self.key != key:
                self.close()
                if parsed.scheme == "https":
                    self.connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=10, context=context())
                elif parsed.scheme == "http":
                    self.connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
                else:
                    raise ValueError(t("Adresse du serveur invalide", "Invalid server address", "Dirección del servidor no válida"))
                self.key = key
            self.connection.request("POST", parsed.path.rstrip("/") + "/agent/api/remote", json.dumps(data).encode(),
                                    {"Content-Type": "application/json", "Authorization": "Bearer " + token,
                                     "User-Agent": "loco-client/" + VERSION})
            response = self.connection.getresponse()
            body = response.read(4 * 1024 * 1024 + 1)
            if response.status != 200:
                raise urllib.error.HTTPError(server, response.status, response.reason, response.headers, None)
            if len(body) > 4 * 1024 * 1024:
                raise ValueError(t("Réponse distante trop volumineuse", "Remote response too large", "Respuesta remota demasiado grande"))
            return json.loads(body)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            self.close()
            if isinstance(exc, http.client.HTTPException):
                raise OSError(str(exc)) from exc
            raise


class RemoteSocket:
    """Connexion persistante au relais du serveur (WebSocket, RFC 6455, sur la même liaison TLS vérifiée que les
    échanges HTTPS) : le serveur y prévient l'agent de ce qui arrive. Messages texte entiers, sans extension."""
    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    LIMIT = 8 * 1024 * 1024

    def __init__(self, server, token):
        parsed = urllib.parse.urlsplit(server)
        if parsed.scheme not in ("https", "http"):
            raise ValueError(t("Adresse du serveur invalide", "Invalid server address", "Dirección del servidor no válida"))
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.buffer, self.parts, self.sock = b"", [], socket.create_connection((parsed.hostname, port), timeout=10)
        try:
            if parsed.scheme == "https":
                self.sock = context().wrap_socket(self.sock, server_hostname=parsed.hostname)
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall(("GET %s/agent/relay HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nAuthorization: Bearer %s\r\n"
                               "User-Agent: loco-client/%s\r\n\r\n"
                               % (parsed.path.rstrip("/"), parsed.netloc, key, token, VERSION)).encode("ascii"))
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.sock.recv(4096)
                if not chunk or len(head) > 16384:
                    raise OSError("relais : réponse incomplète")
                head += chunk
            head, _, self.buffer = head.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            headers = dict((name.strip().lower(), value.strip()) for name, _, value in (line.partition(":") for line in lines[1:]))
            expected = base64.b64encode(hashlib.sha1((key + self.GUID).encode()).digest()).decode()
            if lines[0].split(" ")[1:2] != ["101"] or headers.get("sec-websocket-accept") != expected:
                raise OSError("relais indisponible (%s)" % lines[0][:60])
        except BaseException:
            self.close()
            raise

    def fileno(self):
        return self.sock.fileno()

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    @staticmethod
    def mask(data, key):
        if not data:
            return b""
        pad = (key * (len(data) // 4 + 1))[:len(data)]
        return (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(len(data), "big")

    def frame(self, opcode, data):
        key, size = os.urandom(4), len(data)
        head = bytes([0x80 | opcode]) + (bytes([0x80 | size]) if size < 126 else bytes([0x80 | 126]) + struct.pack("!H", size)
                                         if size < 65536 else bytes([0x80 | 127]) + struct.pack("!Q", size))
        self.sock.sendall(head + key + self.mask(data, key))

    def send(self, data):
        self.frame(1, data)

    def parse(self):
        """Message entier déjà reçu, ou None. Sert les pings ; une fermeture lève OSError."""
        while True:
            buffer = self.buffer
            if len(buffer) < 2:
                return None
            size, offset = buffer[1] & 0x7F, 2
            if size == 126:
                if len(buffer) < 4:
                    return None
                size, offset = struct.unpack("!H", buffer[2:4])[0], 4
            elif size == 127:
                if len(buffer) < 10:
                    return None
                size, offset = struct.unpack("!Q", buffer[2:10])[0], 10
            masked = buffer[1] & 0x80
            if size > self.LIMIT or sum(len(part) for part in self.parts) + size > self.LIMIT:
                raise OSError("relais : message trop volumineux")
            end = offset + (4 if masked else 0) + size
            if len(buffer) < end:
                return None
            data = buffer[end - size:end]
            if masked:
                data = self.mask(data, buffer[offset:offset + 4])
            self.buffer = buffer[end:]
            opcode, fin = buffer[0] & 0x0F, buffer[0] & 0x80
            if opcode == 8:
                raise OSError("relais : connexion fermée par le serveur")
            if opcode == 9:
                self.frame(10, data)
            elif opcode <= 2:
                self.parts.append(data)
                if fin:
                    message, self.parts = b"".join(self.parts), []
                    return message

    def recv(self, timeout):
        """Message suivant, ou None si rien d'entier n'est arrivé dans le délai."""
        deadline = time.monotonic() + timeout
        while True:
            message = self.parse()
            if message is not None:
                return message
            if not (hasattr(self.sock, "pending") and self.sock.pending()):
                remaining = deadline - time.monotonic()
                if not select.select([self.sock], [], [], max(0.0, remaining))[0]:
                    return None
            chunk = self.sock.recv(262144)
            if not chunk:
                raise OSError("relais : connexion fermée")
            self.buffer += chunk


class RemoteLink:
    """Échanges du canal distant. Par connexion persistante quand le serveur l'offre : il prévient alors de ce qui arrive
    et l'agent ne fait plus aucun relevé à vide ; sinon par allers-retours HTTPS, comme avant. Le protocole est le même
    dans les deux cas : une session passe de l'un à l'autre sans coupure."""
    def __init__(self):
        self.http, self.socket, self.key, self.woken = RemoteTransport(), None, None, False
        self.retry_at, self.retry_in = 0.0, 30

    @property
    def persistent(self):
        return self.socket is not None

    def drop(self):
        if self.socket is not None:
            self.socket.close()
        self.socket, self.woken = None, False

    def close(self):
        self.drop()
        self.http.close()

    def exchange(self, server, data, token):
        key = (server, token, os.stat(CA).st_mtime_ns if os.path.isfile(CA) else None)
        if self.key != key:
            self.drop()
            self.key, self.retry_at, self.retry_in = key, 0.0, 30
        if self.socket is None and time.monotonic() >= self.retry_at:
            try:
                self.socket, self.retry_in = RemoteSocket(server, token), 30
            except (OSError, ValueError):
                # Serveur sans relais, ou relais injoignable : nouvel essai de plus en plus espacé (30 s à 10 min).
                self.retry_at, self.retry_in = time.monotonic() + self.retry_in, min(600, self.retry_in * 2)
        if self.socket is not None:
            try:
                self.socket.send(json.dumps(data).encode())
                deadline = time.monotonic() + 15
                while True:
                    raw = self.socket.recv(max(0.0, deadline - time.monotonic()))
                    if raw is None:
                        raise OSError("relais : réponse attendue en vain")
                    answer = json.loads(raw.decode("utf-8"))
                    if answer.get("wake"):
                        self.woken = True
                    elif "status" in answer:                 # refus du portail : même erreur que par HTTPS
                        raise urllib.error.HTTPError(server, int(answer["status"]), "relais", None, None)
                    else:
                        return answer
            except urllib.error.HTTPError:
                raise
            except (OSError, ValueError):
                # Canal rompu : le même échange repart par HTTPS (rien n'est rejoué, les paquets sont numérotés).
                self.drop()
                self.retry_at = time.monotonic() + self.retry_in
        return self.http.exchange(server, data, token)

    def wait(self, delay, fds, stopping):
        """Attend au plus delay secondes. Avec le canal persistant, revient dès que le serveur prévient ou qu'un
        processus de session a quelque chose à dire."""
        until = time.monotonic() + delay
        while not stopping[0]:
            remaining = until - time.monotonic()
            if remaining <= 0:
                return
            if self.socket is None:
                time.sleep(min(0.1, remaining))
                continue
            if self.woken:
                self.woken = False
                return
            try:
                if self.socket.buffer or (hasattr(self.socket.sock, "pending") and self.socket.sock.pending()):
                    ready = [self.socket]
                else:
                    ready = select.select([self.socket] + fds, [], [], min(1.0, remaining))[0]
                if self.socket in ready:
                    raw = self.socket.recv(0)
                    if raw is not None and json.loads(raw.decode("utf-8")).get("wake"):
                        return
                if any(fd in ready for fd in fds):
                    return
            except (OSError, ValueError):
                self.drop()
                self.retry_at = time.monotonic() + self.retry_in
                return


def remote_idle_delay(idle):
    """Session ouverte mais silencieuse : relevé rapide juste après une activité, plus espacé ensuite (bien moins de
    requêtes pour une session laissée ouverte ; le premier caractère après une longue pause arrive en ≤ 0,25 s)."""
    return 0.025 if idle < 3 else 0.1 if idle < 30 else 0.25


def remote_rest_delay(answer):
    """Aucune session ouverte : cadence demandée par le serveur — courte quand quelqu'un regarde la fiche du poste ou que
    le parc est petit, pour qu'un terminal s'ouvre sans attendre —, bornée ; 5 s si le serveur n'en dit rien d'utilisable."""
    try:
        wanted = float(answer.get("interval", 5))
    except (TypeError, ValueError):
        return 5
    return min(5.0, max(0.25, wanted)) if wanted == wanted else 5


def remote_service():
    stopping = [False]
    signal.signal(signal.SIGTERM, lambda *_: stopping.__setitem__(0, True))
    signal.signal(signal.SIGINT, lambda *_: stopping.__setitem__(0, True))
    with open("/run/loco-client-remote.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        sessions, last_ok, last_activity, last_checkin = {}, time.monotonic(), time.monotonic(), 0.0
        link = RemoteLink()
        live, sampler, sampled, live_every = False, LiveSampler(), 0.0, 2.0
        loaded = os.stat(PROGRAM)
        signature = (loaded.st_ino, loaded.st_mtime_ns, loaded.st_size)
        try:
            while not stopping[0]:
                current = os.stat(PROGRAM)
                if (current.st_ino, current.st_mtime_ns, current.st_size) != signature:
                    # Le service systemd relance le nouveau code après mise à jour automatique ou réinstallation.
                    break
                delay = 5
                try:
                    conf = load(CONFIG)
                    if not conf.get("token"):
                        break
                    payload = {"sessions": [s.payload() for s in sessions.values()]}
                    # Relevé du direct à son rythme propre, pas à celui des échanges (plusieurs par seconde quand la
                    # fiche est ouverte ou qu'une session tourne) : la moyenne porte toujours sur la même durée.
                    if live and time.monotonic() - sampled >= live_every - 0.15:
                        payload["metrics"], sampled = sampler.sample(), time.monotonic()
                    answer = link.exchange(conf["server"], payload, conf["token"])
                    last_ok = time.monotonic()
                    if answer.get("checkin") and time.monotonic() - last_checkin > 4:
                        # Le serveur signale une action en attente : déclencher tout de suite le contact principal
                        # (sans attendre la minuterie) ; systemd relance le service oneshot, idempotent s'il tourne déjà.
                        last_checkin = time.monotonic()
                        subprocess.run(["systemctl", "start", "--no-block", "loco-client.service"],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    if not answer.get("live"):
                        sampler.previous, sampled = None, 0.0   # prochain direct : repartir d'un relevé frais
                    live = bool(answer.get("live"))
                    if live:
                        live_every = max(1.0, float(answer.get("live") or 2))
                    descriptors = {d["id"]: d for d in answer["sessions"]}
                    for sid in list(sessions):
                        if sid not in descriptors or descriptors[sid]["state"] == "closed":
                            sessions.pop(sid).close()
                    for sid, descriptor in descriptors.items():
                        if descriptor["state"] not in ("waiting", "active"):
                            continue
                        if sid not in sessions:
                            sessions[sid] = RemoteProcess(descriptor)
                            last_activity = time.monotonic()
                        try:
                            sessions[sid].update(descriptor)
                        except (OSError, ValueError) as e:
                            sessions[sid].error = str(e)[:300]
                            sessions[sid].close()
                    busy = any(item.pending for item in sessions.values()) or any(d.get("packets") for d in descriptors.values())
                    if busy:
                        last_activity = time.monotonic()
                    if link.persistent:
                        # Le serveur prévient et la sortie d'un processus réveille : plus de relevé à vide, seulement un
                        # signe de vie (la session est fermée par le serveur après 30 s sans nouvelles de l'agent).
                        stuck = any(item.incoming for item in sessions.values())
                        delay = (0 if busy else 0.025 if stuck else 10) if sessions else 20
                    else:
                        delay = (0 if busy else remote_idle_delay(time.monotonic() - last_activity)) if sessions else remote_rest_delay(answer)
                    if live:                                   # fiche regardée : un relevé toutes les 2 s
                        delay = min(delay, live_every)
                except (OSError, ValueError, KeyError) as e:
                    if getattr(e, "code", 0) == 429:
                        # Le navigateur doit vider sa file : réessayer le même paquet, sans coupure ni rejeu.
                        last_ok, delay = time.monotonic(), 0.05
                    else:
                        log("session distante : " + str(e)[:200])
                        if time.monotonic() - last_ok > 20 or getattr(e, "code", 0) in (401, 403):
                            for item in sessions.values():
                                item.close()
                            sessions.clear()
                link.wait(delay, [fd for item in sessions.values() for fd in item.waits()], stopping)
        finally:
            link.close()
            for item in sessions.values():
                item.close()
    return 0


class XImage(ctypes.Structure):
    _fields_ = [(n, t) for n, t in (("width", ctypes.c_int), ("height", ctypes.c_int), ("xoffset", ctypes.c_int),
                ("format", ctypes.c_int), ("data", ctypes.c_void_p), ("byte_order", ctypes.c_int),
                ("bitmap_unit", ctypes.c_int), ("bitmap_bit_order", ctypes.c_int), ("bitmap_pad", ctypes.c_int),
                ("depth", ctypes.c_int), ("bytes_per_line", ctypes.c_int), ("bits_per_pixel", ctypes.c_int),
                ("red_mask", ctypes.c_ulong), ("green_mask", ctypes.c_ulong), ("blue_mask", ctypes.c_ulong))]


def x11_environment():
    wayland = False
    # Seulement les displays locaux ; aucun hôte / mot de passe fourni par le navigateur.
    candidates = [dict(os.environ)]
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/" + name + "/environ", "rb") as f:
                values = f.read(65536).split(b"\0")
            candidates.append(dict(v.decode("utf-8", "replace").split("=", 1) for v in values if b"=" in v))
        except OSError:
            pass
    wayland_displays = {e.get("DISPLAY") for e in candidates if e.get("XDG_SESSION_TYPE") == "wayland"}
    for env in candidates:
        if env.get("XDG_SESSION_TYPE") == "wayland":
            wayland = True
            continue
        if env.get("DISPLAY") not in wayland_displays and re.fullmatch(r":[0-9]+(?:\.[0-9]+)?", env.get("DISPLAY", "")):
            return env
    raise RuntimeError(t("Bureau Wayland non pris en charge ; une session X11 est nécessaire.", "Wayland desktop not supported; an X11 session is required.", "Escritorio Wayland no admitido; se necesita una sesión X11.") if wayland else
                       t("Aucune session graphique X11 ouverte sur ce poste.", "No X11 graphical session open on this machine.", "Ninguna sesión gráfica X11 abierta en este equipo."))


class XRRMonitorInfo(ctypes.Structure):
    _fields_ = [("name", ctypes.c_ulong), ("primary", ctypes.c_int), ("automatic", ctypes.c_int), ("noutput", ctypes.c_int),
                ("x", ctypes.c_int), ("y", ctypes.c_int), ("width", ctypes.c_int), ("height", ctypes.c_int),
                ("mwidth", ctypes.c_int), ("mheight", ctypes.c_int), ("outputs", ctypes.c_void_p)]


class XFixesCursorImage(ctypes.Structure):
    _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short), ("width", ctypes.c_ushort), ("height", ctypes.c_ushort),
                ("xhot", ctypes.c_ushort), ("yhot", ctypes.c_ushort), ("cursor_serial", ctypes.c_ulong),
                ("pixels", ctypes.POINTER(ctypes.c_ulong))]


def cursor_rect(xhot, yhot, width, height, argb):
    """Pseudo-rectangle « curseur VMware alpha » : pixels RGBA non prémultipliés (pixels X11 ARGB prémultipliés)."""
    if not 1 <= width <= 256 or not 1 <= height <= 256 or len(argb) != width * height:
        raise ValueError("Curseur invalide")
    rgba = bytearray(width * height * 4)
    for i, value in enumerate(argb):
        alpha = (value >> 24) & 255
        if alpha:
            rgba[i * 4:i * 4 + 4] = bytes((min(255, ((value >> 16) & 255) * 255 // alpha),
                                           min(255, ((value >> 8) & 255) * 255 // alpha),
                                           min(255, (value & 255) * 255 // alpha), alpha))
    return struct.pack(">HHHHI", min(xhot, width - 1), min(yhot, height - 1), width, height, 0x574D5664) + b"\x01\x00" + bytes(rgba)


def rfb_frame(data, width, height, previous=None, incremental=True, tight=True, rgb_order=False, cursor=None, pseudo=()):
    """Rectangles natifs modifiés, sans perte ; les buffers restent bornés à une capture.
    cursor : pseudo-rectangle de forme du curseur, joint quand elle change ; pseudo : autres pseudo-rectangles."""
    if not 1 <= width <= 65535 or not 1 <= height <= 65535 or width * height > 16777216 or len(data) != width * height * 4:
        raise ValueError("Capture RFB invalide")
    rectangles = []
    for y in range(0, height, 128):
        for x in range(0, width, 128):
            w, h = min(128, width - x), min(128, height - y)
            offsets = [(row * width + x) * 4 for row in range(y, y + h)]
            if incremental and previous is not None and all(data[p:p + w * 4] == previous[p:p + w * 4] for p in offsets):
                continue
            raw = b"".join(data[p:p + w * 4] for p in offsets)
            header = struct.pack(">HHHHi", x, y, w, h, 7 if tight else 0)
            if tight:
                rgb = bytearray(w * h * 3)
                rgb[0::3], rgb[1::3], rgb[2::3] = raw[2::4], raw[1::4], raw[0::4]
                if rgb == rgb[:3] * (w * h):
                    payload = b"\x80" + rgb[:3]
                elif len(rgb) < 12:
                    payload = b"\x01" + rgb
                else:
                    compressed = zlib.compress(rgb, 1)
                    n = len(compressed)
                    size = bytes([(n & 127) | (128 if n > 127 else 0)])
                    if n > 127:
                        size += bytes([((n >> 7) & 127) | (128 if n > 16383 else 0)])
                    if n > 16383:
                        size += bytes([n >> 14])
                    payload = b"\x01" + size + compressed
            else:
                payload = bytearray(raw)
                if rgb_order:
                    payload[0::4], payload[2::4] = raw[2::4], raw[0::4]
            rectangles.append(header + payload)
    if cursor:
        rectangles.insert(0, cursor)
    rectangles[0:0] = list(pseudo)
    return b"\0\0" + struct.pack(">H", len(rectangles)) + b"".join(rectangles)


def text_console():
    """Bibliothèques libres embarquées, vérifiées avant import ; aucun paquet à télécharger sur le poste."""
    if CONSOLE_LIB.startswith("@"):
        # Sources du dépôt, pour les essais directs avant génération de l'agent autonome.
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "console"))
    else:
        import tempfile
        data = base64.b64decode(CONSOLE_LIB, validate=True)
        digest = hashlib.sha256(data).hexdigest()
        # Répertoire privé au processus : aucun fichier persistant ni collision entre deux consoles.
        with tempfile.TemporaryDirectory(prefix="loco-console-") as directory:
            path = os.path.join(directory, "console.zip")
            with open(path, "wb") as f:
                f.write(data)
            with open(path, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() != digest:
                    raise RuntimeError(t("Bibliothèque de console altérée", "Console library tampered with", "Biblioteca de consola alterada"))
            sys.path.insert(0, path)
            from console_rfb import serve
            return serve(rfb_frame)
    from console_rfb import serve
    return serve(rfb_frame)


# Table X keysym -> code touche evdev (disposition US), pour la saisie Wayland via /dev/uinput.
def _build_evdev_keys():
    k = {}
    letters = {30: "aA", 48: "bB", 46: "cC", 32: "dD", 18: "eE", 33: "fF", 34: "gG", 35: "hH",
               23: "iI", 36: "jJ", 37: "kK", 38: "lL", 50: "mM", 49: "nN", 24: "oO", 25: "pP",
               16: "qQ", 19: "rR", 31: "sS", 20: "tT", 22: "uU", 47: "vV", 17: "wW", 45: "xX",
               21: "yY", 44: "zZ"}
    # chiffres et symboles (base + Maj, disposition US), ponctuation : chaque caractère vise sa touche physique.
    digits = {2: "1!", 3: "2@", 4: "3#", 5: "4$", 6: "5%", 7: "6^", 8: "7&", 9: "8*", 10: "9(", 11: "0)"}
    punct = {12: "-_", 13: "=+", 26: "[{", 27: "]}", 43: "\\|", 39: ";:", 40: "'\"",
             41: "`~", 51: ",<", 52: ".>", 53: "/?", 57: " "}
    for table in (letters, digits, punct):
        for code, chars in table.items():
            for ch in chars:
                k[ord(ch)] = code
    specials = {0xff08: 14, 0xff09: 15, 0xff0d: 28, 0xff1b: 1, 0xffff: 111, 0xff8d: 96,
                0xff50: 102, 0xff51: 105, 0xff52: 103, 0xff53: 106, 0xff54: 108,
                0xff55: 104, 0xff56: 109, 0xff57: 107, 0xff63: 110,
                0xffe1: 42, 0xffe2: 54, 0xffe3: 29, 0xffe4: 97, 0xffe5: 58,
                0xffe7: 125, 0xffe8: 126, 0xffe9: 56, 0xffea: 100, 0xffeb: 125, 0xffec: 126,
                0xff7f: 69, 0xff14: 70, 0xff67: 127, 0xfe03: 100,
                0xffaa: 55, 0xffab: 78, 0xffad: 74, 0xffae: 83, 0xffaf: 98,
                0xffb0: 82, 0xffb1: 79, 0xffb2: 80, 0xffb3: 81, 0xffb4: 75, 0xffb5: 76,
                0xffb6: 77, 0xffb7: 71, 0xffb8: 72, 0xffb9: 73}
    for n in range(12):     # F1..F12
        specials[0xffbe + n] = (59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88)[n]
    k.update(specials)
    return k


EVDEV_KEYS = _build_evdev_keys()

# Pavé numérique : keysyms XK_KP_* ramenés à la touche équivalente du bloc principal. Le chiffre tapé dans le navigateur
# est celui qui arrive, quel que soit l'état de Verr. num. du poste (la touche physique du pavé y donnerait une flèche).
KEYPAD_KEYS = {0xffb0 + n: 0x30 + n for n in range(10)}
KEYPAD_KEYS.update({0xff80: 0x20, 0xff89: 0xff09, 0xff8d: 0xff0d, 0xff95: 0xff50, 0xff96: 0xff51, 0xff97: 0xff52,
                    0xff98: 0xff53, 0xff99: 0xff54, 0xff9a: 0xff55, 0xff9b: 0xff56, 0xff9c: 0xff57, 0xff9e: 0xff63,
                    0xff9f: 0xffff, 0xffaa: 0x2a, 0xffab: 0x2b, 0xffac: 0x2c, 0xffad: 0x2d, 0xffae: 0x2e, 0xffaf: 0x2f,
                    0xffbd: 0x3d})


def _parse_ppm(buf):
    """En-tête PPM binaire (P6) de grim : largeur, hauteur, puis pixels RGB 8 bits."""
    if buf[:2] != b"P6":
        raise RuntimeError(t("Capture Wayland illisible (format inattendu).", "Unreadable Wayland capture (unexpected format).", "Captura Wayland ilegible (formato inesperado)."))
    values, idx = [], 2
    while len(values) < 3:
        while idx < len(buf) and buf[idx:idx + 1].isspace():
            idx += 1
        if idx < len(buf) and buf[idx:idx + 1] == b"#":           # commentaire PPM : jusqu'à la fin de ligne
            while idx < len(buf) and buf[idx:idx + 1] != b"\n":
                idx += 1
            continue
        start = idx
        while idx < len(buf) and not buf[idx:idx + 1].isspace():
            idx += 1
        if start == idx:
            raise RuntimeError(t("Capture Wayland illisible (en-tête tronqué).", "Unreadable Wayland capture (truncated header).", "Captura Wayland ilegible (encabezado truncado)."))
        values.append(int(buf[start:idx]))
    width, height, maxval = values
    data = buf[idx + 1:idx + 1 + width * height * 3]              # un seul espace sépare l'en-tête des pixels
    if maxval != 255 or len(data) != width * height * 3:
        raise RuntimeError(t("Capture Wayland illisible (pixels incomplets).", "Unreadable Wayland capture (incomplete pixels).", "Captura Wayland ilegible (píxeles incompletos)."))
    return width, height, data


def _rgb_to_bgrx(rgb):
    """RGB (grim) -> BGRX attendu par rfb_frame ; copies à pas natif, bornées à une capture."""
    out = bytearray(len(rgb) // 3 * 4)
    out[0::4], out[1::4], out[2::4] = rgb[2::3], rgb[1::3], rgb[0::3]
    return bytes(out)


def _fit_frame(bgrx, width, height, target_w, target_h):
    """Capture ramenée à la taille négociée en RFB (résolution changée en cours de session : rognage/complément)."""
    if (width, height) == (target_w, target_h):
        return bgrx
    out = bytearray(target_w * target_h * 4)
    cols = min(width, target_w) * 4
    for y in range(min(height, target_h)):
        out[y * target_w * 4:y * target_w * 4 + cols] = bgrx[y * width * 4:y * width * 4 + cols]
    return bytes(out)


class UInput:
    """Périphérique d'entrée virtuel (/dev/uinput) : pointeur absolu type tablette + clavier, indépendant du compositeur."""
    EV_SYN, EV_KEY, EV_REL, EV_ABS = 0, 1, 2, 3
    SYN_REPORT, REL_WHEEL, ABS_X, ABS_Y = 0, 8, 0, 1
    ABS_RANGE = 32767                                             # plage d'une tablette absolue (convention machine virtuelle)
    BUTTONS = {1: 0x110, 2: 0x112, 3: 0x111}                      # BTN_LEFT, BTN_MIDDLE, BTN_RIGHT

    def __init__(self, width, height):
        import fcntl
        self._fcntl = fcntl
        self._event = struct.Struct("@llHHi")                    # struct input_event : timeval, type, code, value
        self.width, self.height = width, height
        base = ord("U")
        iow = lambda nr, size: (1 << 30) | (size << 16) | (base << 8) | nr
        self._create, self._destroy = (base << 8) | 1, (base << 8) | 2
        set_evbit, set_keybit, set_relbit, set_absbit = iow(100, 4), iow(101, 4), iow(102, 4), iow(103, 4)
        self._fd = os.open("/dev/uinput", os.O_WRONLY)
        try:
            for ev in (self.EV_SYN, self.EV_KEY, self.EV_REL, self.EV_ABS):
                fcntl.ioctl(self._fd, set_evbit, ev)
            fcntl.ioctl(self._fd, set_relbit, self.REL_WHEEL)
            for axis in (self.ABS_X, self.ABS_Y):
                fcntl.ioctl(self._fd, set_absbit, axis)
            for code in set(range(1, 128)) | set(self.BUTTONS.values()):
                fcntl.ioctl(self._fd, set_keybit, code)
            absmax, absmin, zeros = [0] * 64, [0] * 64, [0] * 64
            absmax[self.ABS_X] = absmax[self.ABS_Y] = self.ABS_RANGE
            setup = (struct.pack("@80sHHHHI", b"loco remote desktop", 0x06, 0x1234, 0x5678, 1, 0)
                     + struct.pack("@64i", *absmax) + struct.pack("@64i", *absmin)
                     + struct.pack("@64i", *zeros) + struct.pack("@64i", *zeros))
            os.write(self._fd, setup)
            fcntl.ioctl(self._fd, self._create)
        except OSError:
            os.close(self._fd)
            raise
        time.sleep(0.4)                                          # laisse le compositeur (libinput) adopter le périphérique

    def _emit(self, etype, code, value):
        os.write(self._fd, self._event.pack(0, 0, etype, code, value))

    def _syn(self):
        self._emit(self.EV_SYN, self.SYN_REPORT, 0)

    def motion(self, x, y):
        self._emit(self.EV_ABS, self.ABS_X, min(self.ABS_RANGE, max(0, round(x * self.ABS_RANGE / max(1, self.width - 1)))))
        self._emit(self.EV_ABS, self.ABS_Y, min(self.ABS_RANGE, max(0, round(y * self.ABS_RANGE / max(1, self.height - 1)))))
        self._syn()

    def button(self, number, down):
        code = self.BUTTONS.get(number)
        if code is not None:
            self._emit(self.EV_KEY, code, 1 if down else 0)
            self._syn()

    def wheel(self, amount):
        self._emit(self.EV_REL, self.REL_WHEEL, amount)
        self._syn()

    def key(self, code, down):
        self._emit(self.EV_KEY, code, 1 if down else 0)
        self._syn()

    def close(self):
        try:
            self._fcntl.ioctl(self._fd, self._destroy)
        except OSError:
            pass
        os.close(self._fd)


def wayland_environment():
    """Session Wayland locale : utilisateur, répertoire d'exécution, socket du compositeur et bus de session.
    Une session ouverte (uid >= 1000) passe avant l'écran de connexion de GDM."""
    found = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/" + name + "/environ", "rb") as f:
                values = f.read(65536).split(b"\0")
            env = dict(v.decode("utf-8", "replace").split("=", 1) for v in values if b"=" in v)
        except OSError:
            continue
        runtime, display = env.get("XDG_RUNTIME_DIR", ""), env.get("WAYLAND_DISPLAY", "")
        match = re.fullmatch(r"/run/user/([0-9]+)", runtime)
        if env.get("XDG_SESSION_TYPE") == "wayland" and match and display:
            socket_path = display if os.path.isabs(display) else runtime.rstrip("/") + "/" + display
            if (os.path.isabs(display) or re.fullmatch(r"wayland-[0-9]+", display)) and os.path.exists(socket_path):
                uid = int(match.group(1))
                entry = found.setdefault(uid, {"uid": uid, "XDG_RUNTIME_DIR": runtime, "WAYLAND_DISPLAY": display,
                                               "DBUS_SESSION_BUS_ADDRESS": ""})
                entry["DBUS_SESSION_BUS_ADDRESS"] = entry["DBUS_SESSION_BUS_ADDRESS"] or env.get("DBUS_SESSION_BUS_ADDRESS", "")
    if found:
        return found[sorted(found, key=lambda uid: (uid < 1000, uid))[0]]
    raise RuntimeError(t("Aucune session Wayland active accessible à l'agent.", "No active Wayland session accessible to the agent.", "Ninguna sesión Wayland activa accesible para el agente."))


def _gnome_session(uid):
    """La session Wayland de cet utilisateur est-elle servie par GNOME Shell (Mutter) ?"""
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            if os.stat("/proc/" + name).st_uid != uid:
                continue
            with open("/proc/" + name + "/comm") as f:
                if f.read().strip() == "gnome-shell":
                    return True
        except OSError:
            continue
    return False


def _kde_session(uid):
    """La session Wayland de cet utilisateur est-elle servie par KWin (KDE Plasma) ?"""
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            if os.stat("/proc/" + name).st_uid != uid:
                continue
            with open("/proc/" + name + "/comm") as f:
                if f.read().strip() == "kwin_wayland":
                    return True
        except OSError:
            continue
    return False


def _login_screen(uid):
    """Session de l'écran de connexion de GDM (aucun utilisateur connecté) ?"""
    import pwd
    try:
        return pwd.getpwuid(uid).pw_name in ("gdm", "gdm3", "Debian-gdm")
    except KeyError:
        return False


def _unlock_session(uid):
    """Déverrouille la session graphique de cet utilisateur si elle est verrouillée : GNOME refuse le bureau à
    distance d'une session verrouillée. Renvoie True si un déverrouillage a eu lieu (re-verrouiller à la fin)."""
    def loginctl(*args):
        return subprocess.run(["loginctl"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              universal_newlines=True, env=ENV, timeout=10).stdout
    try:
        for line in loginctl("list-sessions", "--no-legend").splitlines():
            fields = line.split()
            if len(fields) < 4 or fields[1] != str(uid) or not fields[3].startswith("seat"):
                continue
            if loginctl("show-session", fields[0], "-p", "LockedHint", "--value").strip() != "yes":
                return False
            loginctl("unlock-session", fields[0])
            for _ in range(30):
                time.sleep(0.1)
                if loginctl("show-session", fields[0], "-p", "LockedHint", "--value").strip() == "no":
                    break
            time.sleep(0.5)                                      # fin de l'animation de déverrouillage de GNOME Shell
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _become_session_user(env):
    """Quitter root pour l'utilisateur de la session : son bus D-Bus et son PipeWire n'acceptent que lui."""
    import pwd
    uid = env["uid"]
    pw = pwd.getpwuid(uid)
    if os.getuid() != uid:
        os.setgroups(os.getgrouplist(pw.pw_name, pw.pw_gid))
        os.setgid(pw.pw_gid)
        os.setuid(uid)
    runtime = env["XDG_RUNTIME_DIR"].rstrip("/")
    os.environ.update(HOME=pw.pw_dir, USER=pw.pw_name, LOGNAME=pw.pw_name, XDG_RUNTIME_DIR=runtime,
                      WAYLAND_DISPLAY=env["WAYLAND_DISPLAY"],
                      DBUS_SESSION_BUS_ADDRESS=env.get("DBUS_SESSION_BUS_ADDRESS") or "unix:path=" + runtime + "/bus",
                      # registre GStreamer propre à loco, dans le tmpfs de la session : ni cache périmé, ni écriture dans $HOME
                      GST_REGISTRY=runtime + "/loco-gstreamer-registry.bin")
    os.chdir("/")


# --------------------------------------------------------------------------- saisie : keysym -> touches de la disposition
# Un keysym (« A », « @ », « ê ») se tape avec une touche physique ET un niveau (Maj, AltGr) qui dépendent de la
# disposition du poste : la correspondance est lue dans le clavier réel de la session plutôt que figée en QWERTY.
SHIFT_KEY, LEVEL3_KEY = 42, 100                                  # Maj gauche, AltGr (evdev)
DEAD_KEYS = {0x0300: 0xfe50, 0x0301: 0xfe51, 0x0302: 0xfe52, 0x0303: 0xfe53, 0x0308: 0xfe57, 0x030a: 0xfe58, 0x0327: 0xfe5b}


def _keysym_char(sym):
    if 0x20 <= sym <= 0x7e or 0xa0 <= sym <= 0xff:
        return chr(sym)
    if sym & 0xff000000 == 0x01000000:
        return chr(sym & 0xffffff)
    return None


def _char_keysym(char):
    code = ord(char)
    return code if 0x20 <= code <= 0x7e or 0xa0 <= code <= 0xff else 0x01000000 | code


class KeyPlanner:
    """Keysym -> frappes [(touche, [modificateurs])] : « A » demande Maj, « @ » AltGr en AZERTY, « ê » la touche
    morte ^ puis e. None si la disposition ne sait pas produire ce keysym (l'appelant garde son ancien chemin)."""
    def __init__(self, table):
        self.table = table                                       # keysym -> (touche, (modificateurs…))

    def plan(self, sym):
        found = self.table.get(sym)
        if found:
            return [found]
        char = _keysym_char(sym)
        parts = unicodedata.normalize("NFD", char) if char else ""
        if len(parts) == 2 and ord(parts[1]) in DEAD_KEYS:
            dead, base = self.table.get(DEAD_KEYS[ord(parts[1])]), self.table.get(_char_keysym(parts[0]))
            if dead and base:
                return [dead, base]
        return None


class KeyInjector:
    """Appuis et relâchements planifiés, avec un compteur par touche : un modificateur que le client tient déjà
    (Maj enfoncée dans noVNC) n'est ni rappuyé ni relâché à sa place."""
    def __init__(self, planner, press):
        self.planner, self.press = planner, press
        self.down, self.held = {}, {}

    def _set(self, code, down):
        count = self.down.get(code, 0)
        if down:
            self.down[code] = count + 1
            if not count:
                self.press(code, True)
        elif count:
            if count == 1:
                del self.down[code]
                self.press(code, False)
            else:
                self.down[code] = count - 1

    def key(self, sym, down):
        """False si ce keysym n'est pas pris en charge ici (l'appelant utilise alors son chemin habituel)."""
        if not down:
            held = self.held.pop(sym, None)
            if held is None:
                return False
            code, mods = held
            self._set(code, False)
            for mod in reversed(mods):
                self._set(mod, False)
            return True
        steps = self.planner.plan(sym)
        if not steps:
            return False
        if len(steps) == 1:
            code, mods = steps[0]
            for mod in mods:
                self._set(mod, True)
            self._set(code, True)
            self.held[sym] = (code, mods)
            return True
        for code, mods in steps:                                 # touche morte puis lettre : frappes complètes
            for mod in mods:
                self._set(mod, True)
            self._set(code, True)
            self._set(code, False)
            for mod in reversed(mods):
                self._set(mod, False)
        return True


def _better(table, sym, code, mods, standard):
    """Préférer une touche du bloc de frappe usuel, puis le moins de modificateurs : « € » se tape AltGr+E, pas avec
    une touche multimédia que le clavier n'a pas."""
    old = table.get(sym)
    rank = (code > standard, len(mods), code)
    return old is None or rank < (old[0] > standard, len(old[1]), old[0])


def _level_mods(level, shift, level3):
    """Niveaux usuels d'une touche à quatre niveaux : 1 = Maj, 2 = AltGr, 3 = Maj+AltGr."""
    mods = ((shift,) if level in (1, 3) else ()) + ((level3,) if level in (2, 3) else ())
    return None if None in mods else mods


def xkb_table(layout, variant="", options=""):
    """Table keysym -> (code evdev, modificateurs) d'une disposition XKB, avec libxkbcommon ; None sans la bibliothèque."""
    import ctypes.util
    name = ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0"
    try:
        lib = ctypes.CDLL(name)
    except OSError:
        return None
    ptr, u32 = ctypes.c_void_p, ctypes.c_uint32

    class Names(ctypes.Structure):
        _fields_ = [(n, ctypes.c_char_p) for n in ("rules", "model", "layout", "variant", "options")]

    def bind(fn, result, args):
        f = getattr(lib, fn)
        f.restype, f.argtypes = result, args
        return f
    context_new = bind("xkb_context_new", ptr, [ctypes.c_int])
    keymap_new = bind("xkb_keymap_new_from_names", ptr, [ptr, ctypes.POINTER(Names), ctypes.c_int])
    low, high = bind("xkb_keymap_min_keycode", u32, [ptr]), bind("xkb_keymap_max_keycode", u32, [ptr])
    layouts = bind("xkb_keymap_num_layouts_for_key", u32, [ptr, u32])
    levels = bind("xkb_keymap_num_levels_for_key", u32, [ptr, u32, u32])
    syms_by_level = bind("xkb_keymap_key_get_syms_by_level", ctypes.c_int, [ptr, u32, u32, u32, ctypes.POINTER(ctypes.POINTER(u32))])
    mod_index = bind("xkb_keymap_mod_get_index", u32, [ptr, ctypes.c_char_p])
    mods_for_level = getattr(lib, "xkb_keymap_key_get_mods_for_level", None)   # libxkbcommon 1.0 et plus
    if mods_for_level is not None:
        mods_for_level.restype, mods_for_level.argtypes = ctypes.c_size_t, [ptr, u32, u32, u32, ctypes.POINTER(u32), ctypes.c_size_t]
    context = context_new(0)
    if not context:
        return None
    names = Names(b"evdev", b"pc105", layout.encode(), variant.encode(), options.encode() or None)
    keymap = keymap_new(context, ctypes.byref(names), 0)
    if not keymap:
        bind("xkb_context_unref", None, [ptr])(context)
        return None
    bits = {}
    for mod, code in ((b"Shift", SHIFT_KEY), (b"Mod5", LEVEL3_KEY), (b"LevelThree", LEVEL3_KEY)):
        index = mod_index(keymap, mod)
        if index < 32:
            bits[1 << index] = code
    table = {}
    try:
        for key in range(low(keymap), high(keymap) + 1):
            if not layouts(keymap, key):
                continue
            for level in range(levels(keymap, key, 0)):
                syms = ctypes.POINTER(u32)()
                if syms_by_level(keymap, key, 0, level, ctypes.byref(syms)) != 1:
                    continue
                mods = None
                if mods_for_level is not None:
                    masks = (u32 * 8)()
                    for i in range(min(8, mods_for_level(keymap, key, 0, level, masks, 8))):
                        mask, chosen = masks[i], []
                        for bit, code in bits.items():
                            if mask & bit:
                                mask &= ~bit
                                chosen.append(code)
                        if not mask and (mods is None or len(chosen) < len(mods)):
                            mods = tuple(sorted(set(chosen)))
                else:
                    mods = _level_mods(level, SHIFT_KEY, LEVEL3_KEY)
                sym = syms[0]
                if mods is not None and _better(table, sym, key - 8, mods, 127):
                    table[sym] = (key - 8, mods)
    finally:
        bind("xkb_keymap_unref", None, [ptr])(keymap)
        bind("xkb_context_unref", None, [ptr])(context)
    return unicode_aliases(table)


def unicode_aliases(table):
    """Les clients envoient 0x01000000 + point de code pour un caractère hors Latin-1 (€ : 0x10020ac) ; la disposition
    le nomme par son keysym historique (EuroSign : 0x20ac). Ajoute la forme Unicode de chaque keysym de la table."""
    import ctypes.util
    try:
        to_utf32 = ctypes.CDLL(ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0").xkb_keysym_to_utf32
    except (OSError, AttributeError):
        return table
    to_utf32.restype, to_utf32.argtypes = ctypes.c_uint32, [ctypes.c_uint32]
    for sym, value in list(table.items()):
        point = to_utf32(sym) if sym < 0x01000000 else 0
        if point > 0xff:
            table.setdefault(0x01000000 | point, value)
    return table


def system_layout():
    """Disposition du système (/etc/default/keyboard, sinon localectl) : (disposition, variante, options)."""
    values = {}
    try:
        with open("/etc/default/keyboard") as f:
            for line in f:
                m = re.match(r'\s*(XKBLAYOUT|XKBVARIANT|XKBOPTIONS)\s*=\s*"?([^"\n]*)"?', line)
                if m:
                    values[m.group(1)] = m.group(2).strip()
    except OSError:
        try:
            out = subprocess.run(["localectl", "status"], capture_output=True, text=True, timeout=5).stdout
            for key, label in (("XKBLAYOUT", "X11 Layout"), ("XKBVARIANT", "X11 Variant"), ("XKBOPTIONS", "X11 Options")):
                m = re.search(label + r":\s*(\S+)", out)
                if m:
                    values[key] = m.group(1)
        except (OSError, subprocess.SubprocessError):
            pass
    layout = values.get("XKBLAYOUT", "").split(",")[0] or "us"
    return layout, values.get("XKBVARIANT", "").split(",")[0], values.get("XKBOPTIONS", "")


def gnome_layout():
    """Source de saisie active de la session GNOME (gsettings, en tant qu'utilisateur de la session), sinon système."""
    def get(key):
        try:
            out = subprocess.run(["gsettings", "get", "org.gnome.desktop.input-sources", key], capture_output=True,
                                 text=True, timeout=5)
            return out.stdout if out.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""
    sources = re.findall(r"\('xkb', '([^']+)'\)", get("mru-sources")) or re.findall(r"\('xkb', '([^']+)'\)", get("sources"))
    if not sources:
        return system_layout()
    layout, _, variant = sources[0].partition("+")
    return layout, variant, ",".join(re.findall(r"'([^']+)'", get("xkb-options")))


def keyboard_for(layout, press):
    """Injecteur de frappes pour cette disposition, ou None (bibliothèque absente, disposition inconnue)."""
    try:
        table = xkb_table(*layout)
    except (OSError, ValueError, AttributeError):
        table = None
    return KeyInjector(KeyPlanner(table), press) if table else None


class X11Backend:
    """Capture XGetImage + saisie XTest sur une session X11 locale."""
    interval = 0.04

    def __init__(self, env):
        os.environ["DISPLAY"] = env["DISPLAY"]
        if env.get("XAUTHORITY"):
            os.environ["XAUTHORITY"] = env["XAUTHORITY"]
        x, xt = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXtst.so.6")
        def bind(lib, name, result, args):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, args
            return fn
        ptr, integer, ulong = ctypes.c_void_p, ctypes.c_int, ctypes.c_ulong
        self._d = bind(x, "XOpenDisplay", ptr, [ctypes.c_char_p])(env["DISPLAY"].encode())
        if not self._d:
            raise RuntimeError(t("La session X11 n'est pas accessible à l'agent.", "The X11 session is not accessible to the agent.", "La sesión X11 no es accesible para el agente."))
        self._root = bind(x, "XDefaultRootWindow", ulong, [ptr])(self._d)
        self._screen = bind(x, "XDefaultScreen", integer, [ptr])(self._d)
        self.width = bind(x, "XDisplayWidth", integer, [ptr, integer])(self._d, self._screen)
        self.height = bind(x, "XDisplayHeight", integer, [ptr, integer])(self._d, self._screen)
        if not 1 <= self.width <= 4096 or not 1 <= self.height <= 2160:
            raise RuntimeError(t("Résolution X11 supérieure à 4096 × 2160.", "X11 resolution larger than 4096 × 2160.", "Resolución X11 superior a 4096 × 2160."))
        self._get_image = bind(x, "XGetImage", ctypes.POINTER(XImage), [ptr, ulong, integer, integer, ctypes.c_uint, ctypes.c_uint, ulong, integer])
        self._destroy = bind(x, "XDestroyImage", integer, [ctypes.POINTER(XImage)])
        self._keycode = bind(x, "XKeysymToKeycode", ctypes.c_ubyte, [ptr, ulong])
        self._fkey = bind(xt, "XTestFakeKeyEvent", integer, [ptr, ctypes.c_uint, integer, ulong])
        self._fbutton = bind(xt, "XTestFakeButtonEvent", integer, [ptr, ctypes.c_uint, integer, ulong])
        self._fmotion = bind(xt, "XTestFakeMotionEvent", integer, [ptr, integer, integer, integer, ulong])
        self._flush = bind(x, "XFlush", integer, [ptr])
        self._xfree = bind(x, "XFree", integer, [ptr])
        try:
            # Forme du curseur (XFixes) : facultative, le bureau reste utilisable sans elle.
            self._get_cursor = bind(ctypes.CDLL("libXfixes.so.3"), "XFixesGetCursorImage", ctypes.POINTER(XFixesCursorImage), [ptr])
        except OSError:
            self._get_cursor = None
        try:
            # Écrans du bureau (XRandR 1.5) : facultatif ; sans lui, le bureau entier reste la seule vue.
            xrr = ctypes.CDLL("libXrandr.so.2")
            self._monitors = bind(xrr, "XRRGetMonitors", ctypes.POINTER(XRRMonitorInfo), [ptr, ulong, integer, ctypes.POINTER(integer)])
            self._free_monitors = bind(xrr, "XRRFreeMonitors", None, [ctypes.POINTER(XRRMonitorInfo)])
        except (OSError, AttributeError):
            self._monitors = None
        # Écran montré : 0 pour le bureau entier (tous les écrans côte à côte), sinon le numéro d'un écran.
        self._full, self._origin, self.selected, self._screens, self._screens_at = (self.width, self.height), (0, 0), 0, [], 0.0
        self._close = bind(x, "XCloseDisplay", integer, [ptr])
        self._cursor_shape, self._cursor_serial = False, None
        self._keys = None
        try:
            # Disposition réelle du serveur X : touche ET niveau (Maj, AltGr) de chaque keysym.
            to_sym = bind(x, "XkbKeycodeToKeysym", ulong, [ptr, ctypes.c_ubyte, integer, integer])
            shift, level3 = self._keycode(self._d, 0xffe1) or None, self._keycode(self._d, 0xfe03) or None
            table = {}
            for code in range(8, 256):
                for level in range(4):
                    sym = to_sym(self._d, code, 0, level)
                    mods = _level_mods(level, shift, level3)
                    if sym and mods is not None and _better(table, sym, code, mods, 135):
                        table[sym] = (code, mods)
            if table:
                self._keys = KeyInjector(KeyPlanner(unicode_aliases(table)),
                                         lambda code, down: (self._fkey(self._d, code, down, 0), self._flush(self._d)))
        except (AttributeError, OSError):
            self._keys = None

    def screens(self):
        """Écrans du bureau, dans l'ordre : le principal, puis de gauche à droite et de haut en bas. Relus au plus une
        fois par seconde. Chacun : numéro (id), position et taille dans le bureau entier, principal ou non."""
        if not self._monitors:
            return []
        if time.monotonic() - self._screens_at < 1:
            return self._screens
        count, found = ctypes.c_int(0), []
        monitors = self._monitors(self._d, self._root, 1, ctypes.byref(count))
        if monitors:
            try:
                for i in range(count.value):
                    m = monitors[i]
                    found.append({"x": m.x, "y": m.y, "w": m.width, "h": m.height, "primary": bool(m.primary)})
            finally:
                self._free_monitors(monitors)
        self._screens, self._screens_at = number_screens(found, *self._full), time.monotonic()
        if self.selected and not any(sc["id"] == self.selected for sc in self._screens):
            self.select_screen(0)                                # écran choisi puis débranché : retour au bureau entier
        return self._screens

    def select_screen(self, number):
        """Montre l'écran de ce numéro (0 : le bureau entier). La taille de l'image suit ; la saisie reste juste."""
        chosen = next((sc for sc in self.screens() if sc["id"] == number), None) if number else None
        if chosen is None or len(self._screens) < 2:
            self.selected, self._origin, (self.width, self.height) = 0, (0, 0), self._full
        else:
            self.selected, self._origin, (self.width, self.height) = number, (chosen["x"], chosen["y"]), (chosen["w"], chosen["h"])

    def grab(self):
        image = self._get_image(self._d, self._root, self._origin[0], self._origin[1], self.width, self.height, ctypes.c_ulong(-1).value, 2)
        if not image:
            raise RuntimeError(t("Capture de la session X11 impossible", "Cannot capture the X11 session", "No se puede capturar la sesión X11"))
        try:
            im = image.contents
            if im.bits_per_pixel != 32 or im.byte_order != 0 or (im.red_mask, im.green_mask, im.blue_mask) != (0xff0000, 0xff00, 0xff):
                raise RuntimeError(t("Format X11 non pris en charge (RGB 24/32 bits requis)", "Unsupported X11 format (RGB 24/32-bit required)", "Formato X11 no admitido (se requiere RGB 24/32 bits)"))
            data = ctypes.string_at(im.data, im.bytes_per_line * self.height)
            if im.bytes_per_line != self.width * 4:
                data = b"".join(data[y * im.bytes_per_line:y * im.bytes_per_line + self.width * 4] for y in range(self.height))
        finally:
            self._destroy(image)
        return data

    def key(self, sym, down):
        keys = getattr(self, "_keys", None)
        if keys and keys.key(sym, down):
            return True
        code = self._keycode(self._d, sym)
        if code:
            self._fkey(self._d, code, bool(down), 0)
            return True
        return False

    def motion(self, x, y):
        self._fmotion(self._d, self._screen, x + self._origin[0], y + self._origin[1], 0)

    def button(self, number, down):
        self._fbutton(self._d, number, bool(down), 0)

    def set_cursor(self, enabled):
        self._cursor_shape, self._cursor_serial = enabled, None

    def cursor(self):
        if not (self._cursor_shape and self._get_cursor):
            return None
        image = self._get_cursor(self._d)
        if not image:
            return None
        try:
            im = image.contents
            if im.cursor_serial == self._cursor_serial or not 1 <= im.width <= 256 or not 1 <= im.height <= 256:
                return None
            self._cursor_serial = im.cursor_serial
            return cursor_rect(im.xhot, im.yhot, im.width, im.height, im.pixels[:im.width * im.height])
        finally:
            self._xfree(image)

    def flush(self):
        self._flush(self._d)

    def close(self):
        self._close(self._d)


def number_screens(found, width, height):
    """Écrans utilisables d'un bureau de width × height, numérotés : le principal d'abord, puis de gauche à droite et de
    haut en bas. Un écran qui dépasse du bureau (changement de mode en cours) ou vide est écarté ; les doublons (écrans
    en miroir) ne comptent qu'une fois, et un écran qui couvre à lui seul tout le bureau n'est pas un choix de plus."""
    kept, seen = [], {(0, 0, width, height)} if len(found) > 1 else set()
    for sc in sorted(found, key=lambda sc: (not sc.get("primary"), sc["x"], sc["y"])):
        area = (sc["x"], sc["y"], sc["w"], sc["h"])
        if area in seen or sc["w"] < 1 or sc["h"] < 1 or sc["x"] < 0 or sc["y"] < 0 or sc["x"] + sc["w"] > width or sc["y"] + sc["h"] > height:
            continue
        seen.add(area)
        kept.append({"id": len(kept) + 1, "x": sc["x"], "y": sc["y"], "w": sc["w"], "h": sc["h"], "primary": bool(sc.get("primary"))})
    return kept


def kde_outputs(text):
    """Écrans actifs de KDE Plasma décrits par « kscreen-doctor -j » : (x, y, largeur, hauteur, principal, nom), en
    coordonnées logiques — le mode de l'écran, tourné s'il l'est, divisé par son échelle. [] si c'est illisible."""
    try:
        outputs = json.loads(text).get("outputs") or []
    except (ValueError, AttributeError):
        return []
    rects = []
    for output in outputs:
        if not isinstance(output, dict) or not output.get("enabled") or output.get("connected") is False:
            continue
        modes = [m for m in output.get("modes") or [] if isinstance(m, dict) and m.get("id") == output.get("currentModeId")]
        size, pos, scale = (modes[0] if modes else output).get("size") or {}, output.get("pos") or {}, output.get("scale") or 1
        values = [size.get("width"), size.get("height"), pos.get("x"), pos.get("y"), scale]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values) or min(values[0], values[1], scale) <= 0:
            continue
        w, h = (values[1], values[0]) if output.get("rotation") in (2, 8) else (values[0], values[1])
        primary = output.get("priority") == 1 or output.get("primary") is True      # « primary » : Plasma d'avant les priorités
        rects.append((values[2], values[3], w / scale, h / scale, primary, str(output.get("name") or "")))
    return rects


def _same_shape(width, height, w, h):
    return abs(width * h - height * w) <= 0.03 * height * w


def kde_screens(rects, width, height):
    """Écrans à proposer quand l'image de width × height est le partage « Espace de travail complet » : elle couvre
    alors le rectangle englobant des écrans, et chacun y a sa place. [] s'il n'y a rien à choisir — un seul écran
    actif, ou une image qui n'a pas la forme de l'espace de travail (un seul écran partagé)."""
    if len(rects) < 2:
        return []
    left, top = min(r[0] for r in rects), min(r[1] for r in rects)
    span_w, span_h = max(r[0] + r[2] for r in rects) - left, max(r[1] + r[3] for r in rects) - top
    if not _same_shape(width, height, span_w, span_h):
        return []
    fx, fy, found = width / span_w, height / span_h, []
    for x, y, w, h, primary, _name in rects:
        x0, y0 = min(width - 1, max(0, round((x - left) * fx))), min(height - 1, max(0, round((y - top) * fy)))
        found.append({"x": x0, "y": y0, "w": min(width - x0, round(w * fx)), "h": min(height - y0, round(h * fy)), "primary": primary})
    return number_screens(found, width, height)


def kde_pointer(rects, width, height, shared=""):
    """Place de l'image partagée (width × height) dans l'espace du pointeur virtuel, qui couvre TOUT l'espace de travail
    de Plasma : (décalage x, décalage y, largeur totale, hauteur totale), en pixels de l'image. Espace de travail
    complet, ou un seul écran actif : l'image est cet espace. Un seul écran partagé parmi plusieurs : l'image est cet
    écran-là — celui que nomme le flux (shared), sinon le seul qui a sa forme ; sans certitude, rien ne change."""
    same = (0, 0, width, height)
    if len(rects) < 2:
        return same
    left, top = min(r[0] for r in rects), min(r[1] for r in rects)
    span_w, span_h = max(r[0] + r[2] for r in rects) - left, max(r[1] + r[3] for r in rects) - top
    if _same_shape(width, height, span_w, span_h):
        return same
    shaped = [r for r in rects if _same_shape(width, height, r[2], r[3])]
    named = [r for r in shaped if shared and r[5] == shared]
    shown = named[0] if named else shaped[0] if len(shaped) == 1 else None
    if shown is None:
        return same
    fx, fy = width / shown[2], height / shown[3]
    return (round((shown[0] - left) * fx), round((shown[1] - top) * fy), round(span_w * fx), round(span_h * fy))


def screens_rect(screens, selected):
    """Pseudo-rectangle loco « écrans » : l'écran montré (0 = tous) et la liste, décrite en JSON derrière l'en-tête."""
    body = json.dumps({"selected": selected, "screens": screens}, separators=(",", ":")).encode()
    return struct.pack(">HHHHi", selected, 0, len(screens), 0, RFB_SCREENS) + struct.pack(">I", len(body)) + body


def _grim_bin():
    """grim : celui du système s'il est installé, sinon le binaire embarqué par le paquet loco sous
    /usr/share/loco-client (poste hors-ligne). « grim » en dernier recours → le message d'absence habituel."""
    found = shutil.which("grim")
    if found:
        return found
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), "")
    embedded = f"/usr/share/loco-client/grim-{arch}" if arch else ""
    return embedded if embedded and os.access(embedded, os.X_OK) else "grim"


class WaylandBackend:
    """Bureau Wayland d'un compositeur wlroots (Sway, Hyprland, Wayfire, river…) : capture par grim, saisie par
    périphérique d'entrée virtuel (/dev/uinput). GNOME passe par MutterBackend."""
    interval = 0.1                                               # grim est relancé par trame : ~10 i/s suffisent à l'administration

    def __init__(self, env):
        self._env = dict(os.environ)
        self._env["XDG_RUNTIME_DIR"], self._env["WAYLAND_DISPLAY"] = env["XDG_RUNTIME_DIR"], env["WAYLAND_DISPLAY"]
        self._grim = _grim_bin()                                 # système, sinon binaire embarqué dans le paquet
        width, height, _ = self._grab_grim()
        if not 1 <= width <= 4096 or not 1 <= height <= 2160:
            raise RuntimeError(t("Résolution Wayland supérieure à 4096 × 2160.", "Wayland resolution larger than 4096 × 2160.", "Resolución Wayland superior a 4096 × 2160."))
        self.width, self.height = width, height
        self._uinput = UInput(width, height)
        self._keys = keyboard_for(system_layout(), lambda code, down: self._uinput.key(code, down))

    def _grab_grim(self):
        try:
            proc = subprocess.run([self._grim, "-t", "ppm", "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._env, timeout=10)
        except FileNotFoundError:
            raise RuntimeError(t("grim est requis pour le bureau distant de ce compositeur Wayland (installez le paquet « grim » sur ce poste).",
                                 "grim is required for the remote desktop of this Wayland compositor (install the \"grim\" package on this machine).",
                                 "grim es necesario para el escritorio remoto de este compositor Wayland (instale el paquete «grim» en este equipo)."))
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError(t("Capture Wayland impossible : %s", "Wayland capture failed: %s", "Captura Wayland imposible: %s") % e)
        if proc.returncode != 0 or not proc.stdout:
            detail = proc.stderr.decode("utf-8", "replace").strip()[-200:]
            raise RuntimeError(t("Capture Wayland impossible : ce compositeur ne permet pas la capture d'écran (KDE Plasma : ouvrez une session X11). %s",
                                 "Wayland capture failed: this compositor does not allow screen capture (KDE Plasma: open an X11 session). %s",
                                 "Captura Wayland imposible: este compositor no permite la captura de pantalla (KDE Plasma: abra una sesión X11). %s") % detail)
        w, h, rgb = _parse_ppm(proc.stdout)
        return w, h, _rgb_to_bgrx(rgb)

    def grab(self):
        width, height, bgrx = self._grab_grim()
        return _fit_frame(bgrx, width, height, self.width, self.height)

    def key(self, sym, down):
        keys = getattr(self, "_keys", None)
        if keys and keys.key(sym, down):
            return True
        code = EVDEV_KEYS.get(sym)
        if code is None:
            return False
        self._uinput.key(code, down)
        return True

    def keycode(self, code, down):
        self._uinput.key(code, down)

    def motion(self, x, y):
        self._uinput.motion(x, y)

    def button(self, number, down):
        if number in (4, 5):                                     # molette : une encoche par clic signalé
            if down:
                self._uinput.wheel(1 if number == 4 else -1)
        else:
            self._uinput.button(number, down)

    def set_cursor(self, enabled):
        pass                                                     # curseur local du navigateur conservé (aucune forme renvoyée)

    def cursor(self):
        return None

    def flush(self):
        pass

    def close(self):
        self._uinput.close()


class MutterBackend:
    """Bureau GNOME en Wayland : session RemoteDesktop + ScreenCast de Mutter (l'API du bureau à distance intégré de
    GNOME), images par PipeWire (GStreamer), clavier en keysyms X et pointeur absolu. Pas de fenêtre de consentement :
    GNOME affiche son indicateur de partage d'écran, que la personne devant le poste peut arrêter, pendant la session."""
    interval = 0.04
    RD, SC = "org.gnome.Mutter.RemoteDesktop", "org.gnome.Mutter.ScreenCast"
    BUTTONS = {1: 0x110, 2: 0x112, 3: 0x111}                      # BTN_LEFT, BTN_MIDDLE, BTN_RIGHT (evdev)

    MISSING = ("Composants manquants pour le bureau distant GNOME : installez python3-gi, gir1.2-gstreamer-1.0 et gstreamer1.0-pipewire.",
               "Missing components for the GNOME remote desktop: install python3-gi, gir1.2-gstreamer-1.0 and gstreamer1.0-pipewire.",
               "Faltan componentes para el escritorio remoto GNOME: instale python3-gi, gir1.2-gstreamer-1.0 y gstreamer1.0-pipewire.")

    def __init__(self, env):
        self._rd, self._pipe, self._bus, self._closed, self._relock = None, None, None, False, False
        import importlib.util
        if importlib.util.find_spec("gi") is None:              # vérifier avant de toucher au verrouillage
            raise RuntimeError(t(*self.MISSING))
        # Session verrouillée : GNOME refuse le bureau à distance. Déverrouiller (root, logind), re-verrouiller à la fin.
        self._relock = _unlock_session(env["uid"])
        _become_session_user(env)
        # Touches physiques selon la disposition de la session : contourne le bug de NotifyKeyboardKeysym de Mutter
        # (niveau 4 et touches mortes ignorés : « < » donnait « z » en AZERTY).
        self._keys = keyboard_for(gnome_layout(), lambda code, down: self._send("NotifyKeyboardKeycode", "(ub)", code, bool(down)))
        import gi
        from gi.repository import Gio, GLib
        self._Gio, self._GLib = Gio, GLib
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._ctx = GLib.MainContext.default()
        try:
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
        except (ImportError, ValueError):
            self.close()
            raise RuntimeError(t(*self.MISSING))
        self._Gst = Gst
        rd, sc = self.RD, self.SC
        try:
            for attempt in range(30):                            # juste après un déverrouillage, Mutter refuse encore un instant
                try:
                    self._rd = self._call(rd, "/org/gnome/Mutter/RemoteDesktop", rd, "CreateSession", None, "(o)")[0]
                    break
                except GLib.Error as e:
                    if "inhibited" not in (e.message or "") or attempt == 29:
                        raise
                    time.sleep(0.1)
            sid = self._call(rd, self._rd, "org.freedesktop.DBus.Properties", "Get",
                             GLib.Variant("(ss)", (rd + ".Session", "SessionId")), "(v)")[0]
            session = self._call(sc, "/org/gnome/Mutter/ScreenCast", sc, "CreateSession",
                                 GLib.Variant("(a{sv})", ({"remote-desktop-session-id": GLib.Variant("s", sid)},)), "(o)")[0]
            # Curseur incrusté dans l'image (mode 1) : la position réelle du pointeur reste visible à distance.
            self._stream = self._call(sc, session, sc + ".Session", "RecordMonitor",
                                      GLib.Variant("(sa{sv})", ("", {"cursor-mode": GLib.Variant("u", 1)})), "(o)")[0]
            node = []
            # S'abonner AVANT le démarrage : Mutter émet le signal pendant Start.
            self._bus.signal_subscribe(sc, sc + ".Stream", "PipeWireStreamAdded", self._stream, None,
                                       Gio.DBusSignalFlags.NONE, lambda *a: node.append(a[-1].unpack()[0]))
            self._bus.signal_subscribe(rd, rd + ".Session", "Closed", self._rd, None, Gio.DBusSignalFlags.NONE,
                                       lambda *a: setattr(self, "_closed", True))
            self._call(rd, self._rd, rd + ".Session", "Start")   # démarre aussi la capture liée
        except GLib.Error as e:
            self.close()
            if "inhibited" in (e.message or ""):
                raise RuntimeError(t("GNOME bloque le bureau à distance sur ce poste pour l'instant (session verrouillée ou écran de connexion) : réessayez dans un instant.",
                                     "GNOME is blocking the remote desktop on this machine for now (locked session or login screen): try again in a moment.",
                                     "GNOME bloquea el escritorio remoto en este equipo por ahora (sesión bloqueada o pantalla de inicio): inténtelo de nuevo en un momento."))
            raise RuntimeError(t("Bureau à distance GNOME indisponible : %s", "GNOME remote desktop unavailable: %s",
                                 "Escritorio remoto GNOME no disponible: %s") % e.message)
        deadline = time.monotonic() + 10
        while not node and time.monotonic() < deadline:
            self._ctx.iteration(False)
            time.sleep(0.005)
        Gst.init(None)
        if not node or Gst.ElementFactory.find("pipewiresrc") is None:
            self.close()
            raise RuntimeError(t("Flux d'écran GNOME indisponible (PipeWire) : vérifiez que gstreamer1.0-pipewire est installé.",
                                 "GNOME screen stream unavailable (PipeWire): check that gstreamer1.0-pipewire is installed.",
                                 "Flujo de pantalla GNOME no disponible (PipeWire): compruebe que gstreamer1.0-pipewire está instalado."))
        self._pipe = Gst.parse_launch(
            "pipewiresrc path=%d do-timestamp=true keepalive-time=1000 always-copy=true ! videoconvert ! "
            "video/x-raw,format=BGRx ! appsink name=sink max-buffers=1 drop=true sync=false" % node[0])
        self._sink = self._pipe.get_by_name("sink")
        self._pipe.set_state(Gst.State.PLAYING)
        first = self._pull(10)
        if first is None or not 1 <= first[0] <= 4096 or not 1 <= first[1] <= 2160:
            self.close()
            raise RuntimeError(t("Aucune image exploitable reçue de GNOME (écran absent ou supérieur à 4096 × 2160).",
                                 "No usable image received from GNOME (no screen, or larger than 4096 × 2160).",
                                 "Ninguna imagen utilizable recibida de GNOME (sin pantalla o superior a 4096 × 2160)."))
        self.width, self.height, self._last = first

    def _call(self, name, path, iface, method, params=None, reply=None):
        result = self._bus.call_sync(name, path, iface, method, params, self._GLib.VariantType(reply) if reply else None,
                                     self._Gio.DBusCallFlags.NONE, 10000, None)
        return result.unpack() if result is not None else None

    def _send(self, method, signature, *args):
        """Événement d'entrée sans réponse attendue : ordre conservé, aucun aller-retour par touche."""
        self._bus.call(self.RD, self._rd, self.RD + ".Session", method, self._GLib.Variant(signature, args),
                       None, self._Gio.DBusCallFlags.NONE, -1, None, None)

    def _pull(self, timeout):
        sample = self._sink.emit("try-pull-sample", int(timeout * self._Gst.SECOND))
        if sample is None:
            return None
        caps = sample.get_caps().get_structure(0)
        width, height = caps.get_value("width"), caps.get_value("height")
        buffer = sample.get_buffer()
        data = buffer.extract_dup(0, buffer.get_size())
        stride = len(data) // height if height else 0
        if stride != width * 4:                                  # lignes rembourrées : BGRX contigu pour rfb_frame
            data = b"".join(data[y * stride:y * stride + width * 4] for y in range(height))
        return width, height, data

    def grab(self):
        self._ctx.iteration(False)                               # traite le signal Closed
        if self._closed:
            if self._screen_locked():
                raise RuntimeError(t("L'écran du poste s'est verrouillé : GNOME a fermé la session distante. Rouvrez le bureau distant pour reprendre.",
                                     "The machine's screen locked: GNOME closed the remote session. Reopen the remote desktop to continue.",
                                     "La pantalla del equipo se bloqueó: GNOME cerró la sesión remota. Vuelva a abrir el escritorio remoto para continuar."))
            raise RuntimeError(t("Le partage d'écran a été arrêté depuis le poste.", "Screen sharing was stopped on the machine.",
                                 "El uso compartido de pantalla se detuvo desde el equipo."))
        frame = self._pull(0)
        if frame is not None:                                    # sinon écran inchangé : Mutter n'envoie qu'au changement
            self._last = _fit_frame(frame[2], frame[0], frame[1], self.width, self.height)
        return self._last

    def key(self, sym, down):
        keys = getattr(self, "_keys", None)
        if keys and keys.key(sym, down):
            return True
        self._send("NotifyKeyboardKeysym", "(ub)", sym, bool(down))
        return True

    def keycode(self, code, down):
        self._send("NotifyKeyboardKeycode", "(ub)", code, bool(down))

    def motion(self, x, y):
        self._send("NotifyPointerMotionAbsolute", "(sdd)", self._stream, float(x), float(y))

    def button(self, number, down):
        if number in (4, 5):                                     # molette : une encoche ; positif = vers le bas
            if down:
                self._send("NotifyPointerAxisDiscrete", "(ui)", 0, -1 if number == 4 else 1)
        elif number in self.BUTTONS:
            self._send("NotifyPointerButton", "(ib)", self.BUTTONS[number], bool(down))

    def set_cursor(self, enabled):
        pass                                                     # curseur incrusté dans l'image

    def cursor(self):
        return None

    def flush(self):
        pass

    SCREENSAVER = ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver")

    def _screen_locked(self):
        try:
            return bool(self._call(*self.SCREENSAVER, "GetActive", None, "(b)")[0])
        except Exception:                                        # écran de veille indisponible : inconnu
            return False

    def close(self):
        if self._rd:
            try:
                self._call(self.RD, self._rd, self.RD + ".Session", "Stop")
            except Exception:                                    # session déjà fermée par GNOME
                pass
            self._rd = None
        if self._pipe is not None:
            self._pipe.set_state(self._Gst.State.NULL)
            self._pipe = None
        if self._relock and self._bus is not None:              # ne jamais laisser déverrouillé un poste qui l'était
            self._relock = False
            try:
                self._call(*self.SCREENSAVER, "Lock")
            except Exception:
                pass


class KdePortalBackend:
    """Bureau Wayland via xdg-desktop-portal : capture par le portail ScreenCast (flux PipeWire, comme GNOME) et saisie
    par périphérique d'entrée virtuel (/dev/uinput, comme les compositeurs wlroots). Couvre KDE Plasma (KWin). Le portail
    demande un accord de partage d'écran la première fois, puis un jeton mémorisé le rend silencieux ; la saisie ne passe
    pas par le portail (qui ne sait pas la mémoriser sur KDE), donc elle ne redemande jamais d'accord."""
    interval = 0.04
    PORTAL, PATH = "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"
    SC = "org.freedesktop.portal.ScreenCast"
    SESSION_IFACE, REQUEST_IFACE = "org.freedesktop.portal.Session", "org.freedesktop.portal.Request"
    MONITOR, CURSOR_EMBEDDED, PERSIST = 1, 2, 2                   # source écran ; curseur incrusté ; mémoriser l'accord

    MISSING = ("Composants manquants pour le bureau distant KDE : installez python3-gi, gir1.2-gstreamer-1.0, gstreamer1.0-pipewire et xdg-desktop-portal-kde.",
               "Missing components for the KDE remote desktop: install python3-gi, gir1.2-gstreamer-1.0, gstreamer1.0-pipewire and xdg-desktop-portal-kde.",
               "Faltan componentes para el escritorio remoto KDE: instale python3-gi, gir1.2-gstreamer-1.0, gstreamer1.0-pipewire y xdg-desktop-portal-kde.")

    def __init__(self, env):
        self._session = self._pipe = self._bus = self._uinput = None
        self._closed, self._relock, self._seq = False, False, 0
        # Écran montré : 0 pour toute l'image partagée, sinon le numéro d'un écran de l'espace de travail.
        self.selected, self._origin, self._screens, self._zone, self._node = 0, (0, 0), [], None, None
        import importlib.util
        if importlib.util.find_spec("gi") is None:
            raise RuntimeError(t(*self.MISSING))
        # uinput ouvert en root AVANT de quitter root : le fd reste utilisable après le changement d'utilisateur (le
        # portail n'accepte que l'utilisateur de la session ; uinput exige root — on sépare donc les deux accès).
        self._uinput = UInput(1, 1)
        self._relock = _unlock_session(env["uid"])                # le portail refuse une session verrouillée
        _become_session_user(env)
        # Après le setuid, le noyau rend le processus non dumpable : son /proc/<pid>/root devient inaccessible et le
        # portail, qui le lit pour identifier l'appelant, refuse (AccessDenied). On rétablit l'état dumpable.
        try:
            import ctypes
            ctypes.CDLL(None, use_errno=True).prctl(4, 1, 0, 0, 0)  # PR_SET_DUMPABLE = 1
        except Exception:
            pass
        config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.environ["HOME"], ".config")
        self._token_file = os.path.join(config, "loco", "portal-token")
        import gi
        from gi.repository import Gio, GLib
        self._Gio, self._GLib = Gio, GLib
        try:
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
        except (ImportError, ValueError):
            raise RuntimeError(t(*self.MISSING))
        self._Gst = Gst
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._ctx = GLib.MainContext.default()
        self._sender = self._bus.get_unique_name()[1:].replace(".", "_")
        try:
            self._open()
        except GLib.Error as e:
            self.close()
            raise RuntimeError(t("Bureau à distance KDE indisponible : %s", "KDE remote desktop unavailable: %s",
                                 "Escritorio remoto KDE no disponible: %s") % (e.message or e))
        except Exception:
            self.close()
            raise
        self._full = (self.width, self.height)
        self._pointer = (0, 0) + self._full                      # place de l'image dans l'espace du pointeur virtuel
        self._uinput.width, self._uinput.height = self._full
        self._keys = keyboard_for(system_layout(), lambda code, down: self._uinput.key(code, down))
        threading.Thread(target=self._watch_screens, name="loco-kde-screens", daemon=True).start()

    def _watch_screens(self):
        """Écrans de Plasma, relus toutes les dix secondes hors de la boucle d'images (kscreen-doctor met un instant à
        répondre). Sans l'outil, ou si l'image partagée n'est pas l'espace de travail entier, la liste reste vide."""
        tool = shutil.which("kscreen-doctor")
        env = dict(os.environ, QT_QPA_PLATFORM="wayland")
        shared = self._shared_output() if tool else ""
        while tool and not self._closed and self._uinput is not None:
            try:
                done = subprocess.run([tool, "-j"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=8)
                rects = kde_outputs(done.stdout.decode("utf-8", "replace")) if done.returncode == 0 else []
            except (OSError, subprocess.SubprocessError):
                rects = []
            self._screens, self._pointer = kde_screens(rects, *self._full), kde_pointer(rects, *self._full, shared)
            time.sleep(10)

    def _shared_output(self):
        """Nom de l'écran que montre le flux, tel que KWin le donne à PipeWire (« kwin-screencast-DP-1 ») : le portail
        ne dit pas lequel, et deux écrans de même taille ne se distinguent pas autrement. « » si on ne sait pas."""
        try:
            done = subprocess.run(["pw-dump"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
            for item in json.loads(done.stdout.decode("utf-8", "replace")):
                if isinstance(item, dict) and item.get("id") == self._node:
                    name = str(((item.get("info") or {}).get("props") or {}).get("media.name") or "")
                    return name[len("kwin-screencast-"):] if name.startswith("kwin-screencast-") else ""
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return ""

    def screens(self):
        if self.selected and not any(sc["id"] == self.selected for sc in self._screens):
            self.select_screen(0)                                # écran choisi puis éteint ou déplacé : toute l'image
        return self._screens

    def select_screen(self, number):
        """Montre l'écran de ce numéro (0 : toute l'image partagée) : l'image est rognée, le pointeur décalé d'autant."""
        chosen = next((sc for sc in self._screens if sc["id"] == number), None) if number else None
        if chosen is None:
            self.selected, self._origin, (self.width, self.height) = 0, (0, 0), self._full
        else:
            self.selected, self._origin, (self.width, self.height) = number, (chosen["x"], chosen["y"]), (chosen["w"], chosen["h"])

    def _request(self, iface, method, signature, build, timeout=20):
        """Appel du portail avec le motif Request/Response : renvoie le dict de résultats, lève si refus ou délai.
        On s'abonne au signal Response AVANT l'appel (le chemin de la requête est prévisible) pour éviter la course."""
        GLib, Gio = self._GLib, self._Gio
        self._seq += 1
        token = "loco_%d_%d" % (os.getpid(), self._seq)
        req_path = "%s/request/%s/%s" % (self.PATH, self._sender, token)
        state = {}
        sub = self._bus.signal_subscribe(self.PORTAL, self.REQUEST_IFACE, "Response", req_path, None,
                                         Gio.DBusSignalFlags.NONE,
                                         lambda *a: state.update(code=a[5].unpack()[0], results=a[5].unpack()[1]))
        try:
            self._bus.call_sync(self.PORTAL, self.PATH, iface, method, GLib.Variant(signature, build(token)),
                                GLib.VariantType("(o)"), Gio.DBusCallFlags.NONE, 15000, None)
            deadline = time.monotonic() + timeout
            while "code" not in state and time.monotonic() < deadline:
                self._ctx.iteration(False)
                time.sleep(0.01)
        finally:
            self._bus.signal_unsubscribe(sub)
        if "code" not in state:
            raise RuntimeError(t("Le poste n'a pas répondu à la demande de partage d'écran à temps.",
                                 "The machine did not answer the screen-sharing request in time.",
                                 "El equipo no respondio a la solicitud de compartir pantalla a tiempo."))
        if state["code"] != 0:                                    # 1 = refusé par l'utilisateur, 2 = autre erreur
            raise RuntimeError(t("Le partage d'écran a été refusé sur le poste.", "Screen sharing was refused on the machine.",
                                 "Se rechazo compartir la pantalla en el equipo."))
        return state["results"]

    def _open(self):
        v = self._GLib.Variant
        restore = {"restore_token": v("s", self._load_token())} if self._load_token() else {}
        res = self._request(self.SC, "CreateSession", "(a{sv})",
                            lambda tok: ({"handle_token": v("s", tok), "session_handle_token": v("s", tok)},))
        self._session = res["session_handle"]
        self._bus.signal_subscribe(self.PORTAL, self.SESSION_IFACE, "Closed", self._session, None,
                                   self._Gio.DBusSignalFlags.NONE, lambda *a: setattr(self, "_closed", True))
        self._request(self.SC, "SelectSources", "(oa{sv})",
                      lambda tok: (self._session, dict({"handle_token": v("s", tok), "types": v("u", self.MONITOR),
                                                        "cursor_mode": v("u", self.CURSOR_EMBEDDED),
                                                        "persist_mode": v("u", self.PERSIST)}, **restore)))
        res = self._request(self.SC, "Start", "(osa{sv})",
                            lambda tok: (self._session, "", {"handle_token": v("s", tok)}), timeout=120)
        if res.get("restore_token"):
            self._save_token(res["restore_token"])
        streams = res.get("streams") or []
        if not streams:
            raise RuntimeError(t("Le poste n'a partagé aucun écran.", "The machine shared no screen.",
                                 "El equipo no compartio ninguna pantalla."))
        self._node = streams[0][0]
        fd = self._open_pipewire()
        self._Gst.init(None)
        if self._Gst.ElementFactory.find("pipewiresrc") is None:
            raise RuntimeError(t(*self.MISSING))
        self._pipe = self._Gst.parse_launch(
            "pipewiresrc fd=%d path=%d do-timestamp=true keepalive-time=1000 always-copy=true ! videoconvert ! "
            "video/x-raw,format=BGRx ! appsink name=sink max-buffers=1 drop=true sync=false" % (fd, self._node))
        self._sink = self._pipe.get_by_name("sink")
        self._pipe.set_state(self._Gst.State.PLAYING)
        first = self._pull(10)
        if first is None or not 1 <= first[0] <= 4096 or not 1 <= first[1] <= 2160:
            raise RuntimeError(t("Aucune image exploitable reçue du poste (écran absent ou supérieur à 4096 × 2160).",
                                 "No usable image received from the machine (no screen, or larger than 4096 x 2160).",
                                 "Ninguna imagen utilizable recibida del equipo (sin pantalla o superior a 4096 x 2160)."))
        self.width, self.height, self._last = first

    def _open_pipewire(self):
        result, fds = self._bus.call_with_unix_fd_list_sync(
            self.PORTAL, self.PATH, self.SC, "OpenPipeWireRemote", self._GLib.Variant("(oa{sv})", (self._session, {})),
            self._GLib.VariantType("(h)"), self._Gio.DBusCallFlags.NONE, 10000, None, None)
        return fds.get(result.unpack()[0])

    def _load_token(self):
        try:
            with open(self._token_file) as f:
                return f.read().strip() or None
        except OSError:
            return None

    def _save_token(self, token):
        try:
            os.makedirs(os.path.dirname(self._token_file), mode=0o700, exist_ok=True)
            with os.fdopen(os.open(self._token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write(token)
        except OSError:
            pass

    def _pull(self, timeout):
        sample = self._sink.emit("try-pull-sample", int(timeout * self._Gst.SECOND))
        if sample is None:
            return None
        caps = sample.get_caps().get_structure(0)
        width, height = caps.get_value("width"), caps.get_value("height")
        buffer = sample.get_buffer()
        data = buffer.extract_dup(0, buffer.get_size())
        stride = len(data) // height if height else 0
        if stride != width * 4:                                  # lignes rembourrées : BGRX contigu pour rfb_frame
            data = b"".join(data[y * stride:y * stride + width * 4] for y in range(height))
        return width, height, data

    def grab(self):
        self._ctx.iteration(False)
        if self._closed:
            raise RuntimeError(t("Le partage d'écran a été arrêté depuis le poste.", "Screen sharing was stopped on the machine.",
                                 "El uso compartido de pantalla se detuvo desde el equipo."))
        frame = self._pull(0)
        if frame is not None:
            self._last = _fit_frame(frame[2], frame[0], frame[1], *self._full)
        if not self.selected:
            return self._last
        (x, y), full = self._origin, self._full[0]               # un seul écran : ses lignes, découpées dans l'image entière
        return b"".join(self._last[(row * full + x) * 4:(row * full + x + self.width) * 4] for row in range(y, y + self.height))

    def key(self, sym, down):
        keys = getattr(self, "_keys", None)
        if keys and keys.key(sym, down):
            return True
        code = EVDEV_KEYS.get(sym)
        if code is None:
            return False
        self._uinput.key(code, down)
        return True

    def keycode(self, code, down):
        self._uinput.key(code, down)

    def motion(self, x, y):
        x, y = x + self._origin[0], y + self._origin[1]          # dans l'image partagée entière
        zone = next((sc["id"] for sc in self._screens if sc["x"] <= x < sc["x"] + sc["w"] and sc["y"] <= y < sc["y"] + sc["h"]), 0)
        # Le pointeur virtuel couvre tout l'espace de travail de Plasma, dont l'image n'est parfois qu'un écran.
        left, top, self._uinput.width, self._uinput.height = self._pointer
        x, y = x + left, y + top
        if zone != self._zone:
            # KWin retient le pointeur quand il passe d'un écran à l'autre (« barrière de bord », 100 px par défaut), même
            # pour un pointeur absolu : il s'arrêterait cent pixels trop tôt. Un premier envoi, à un pixel près, franchit
            # la barrière ; le second pose le pointeur où il faut.
            self._zone = zone
            self._uinput.motion(x + (1 if x < self._uinput.width - 1 else -1), y)
        self._uinput.motion(x, y)

    def button(self, number, down):
        if number in (4, 5):                                     # molette : une encoche par clic signalé
            if down:
                self._uinput.wheel(1 if number == 4 else -1)
        else:
            self._uinput.button(number, down)

    def set_cursor(self, enabled):
        pass                                                     # curseur incrusté dans l'image

    def cursor(self):
        return None

    def flush(self):
        pass

    def close(self):
        if self._session and self._bus is not None:
            try:
                self._bus.call_sync(self.PORTAL, self._session, self.SESSION_IFACE, "Close", None, None,
                                    self._Gio.DBusCallFlags.NONE, 5000, None)
            except Exception:
                pass
            self._session = None
        if self._pipe is not None:
            self._pipe.set_state(self._Gst.State.NULL)
            self._pipe = None
        if self._uinput is not None:
            try:
                self._uinput.close()
            except Exception:
                pass
            self._uinput = None
        if self._relock and self._bus is not None:               # ne jamais laisser déverrouillé un poste qui l'était
            self._relock = False
            try:
                self._bus.call_sync("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                                    "org.freedesktop.ScreenSaver", "Lock", None, None, self._Gio.DBusCallFlags.NONE, 5000, None)
            except Exception:
                pass


# Extension « QEMU Extended Key Event » (noVNC) : le navigateur joint au keysym le scancode XT de la touche physique ;
# les touches étendues (préfixe 0xE0) arrivent avec le bit 7 levé. La disposition du poste distant s'applique alors
# telle quelle (touches mortes, AltGr, touche < > des claviers ISO…).
QEMU_EXT_KEYS = -258
RFB_SCREENS = 0x4C4F4302                 # pseudo-encodage loco « LOC\x02 » : liste des écrans et choix de l'écran montré
RFB_DESKTOP_SIZE = -223                  # pseudo-encodage standard : la taille du bureau a changé
_XT_EXTENDED = {0x9c: 96, 0x9d: 97, 0xb5: 98, 0xb7: 99, 0xb8: 100, 0xc7: 102, 0xc8: 103, 0xc9: 104, 0xcb: 105,
                0xcd: 106, 0xcf: 107, 0xd0: 108, 0xd1: 109, 0xd2: 110, 0xd3: 111, 0xdb: 125, 0xdc: 126, 0xdd: 127}


def _xt_to_evdev(code):
    """Scancode XT (convention QEMU) -> code de touche evdev ; 0 si inconnu (repli sur le keysym)."""
    if 1 <= code <= 0x58:                                        # touches de base : evdev = scancode XT
        return code
    return _XT_EXTENDED.get(code, 0)


def _rfb_serve(backend):
    """Serveur RFB 3.8 : relais stdin/stdout branché sur noVNC par le portail ; capture et saisie déléguées au backend."""
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    def read(n):
        data = b""
        while len(data) < n:
            part = inp.read(n - len(data))
            if not part:
                raise EOFError()
            data += part
        return data
    def write(data):
        out.write(data)
        out.flush()
    pressed, mask, tight, last_frame, rgb_order, previous = set(), 0, False, 0, False, None
    # Codes de touches physiques : seulement si le client les propose ET si le backend sait les injecter.
    codes, keycodes, ack_keys = set(), False, False
    # Choix de l'écran : seulement si le client sait suivre un changement de taille ET afficher la liste des écrans.
    screens_on, announced, size = False, None, (backend.width, backend.height)
    def interrupted(_signum, _frame):
        raise EOFError()
    # SIGTERM doit aussi relâcher les modificateurs si la console est fermée pendant une frappe.
    previous_term = signal.signal(signal.SIGTERM, interrupted)
    try:
        write(b"RFB 003.008\n")
        if read(12) != b"RFB 003.008\n":
            raise ValueError(t("Version RFB non prise en charge", "Unsupported RFB version", "Versión RFB no admitida"))
        write(b"\x01\x01")
        if read(1) != b"\x01":
            raise ValueError(t("Négociation RFB invalide", "Invalid RFB negotiation", "Negociación RFB no válida"))
        write(b"\0\0\0\0")
        read(1)
        name = socket.gethostname().encode()
        pixel = struct.pack(">BBBBHHHBBBxxx", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0)
        write(struct.pack(">HH", backend.width, backend.height) + pixel + struct.pack(">I", len(name)) + name)
        while True:
            kind = read(1)[0]
            if kind == 0:
                fmt = read(19)[3:]
                if fmt[:10] != pixel[:10] or fmt[10:13] not in (b"\x10\x08\x00", b"\x00\x08\x10"):
                    raise ValueError(t("Format de pixels RFB non pris en charge", "Unsupported RFB pixel format", "Formato de píxeles RFB no admitido"))
                rgb_order = fmt[10] == 0
            elif kind == 2:
                count = struct.unpack(">xH", read(3))[0]
                if count > 128:
                    raise ValueError("Trop d'encodages RFB")
                encodings = struct.unpack(">" + "i" * count, read(count * 4))
                tight = 7 in encodings
                backend.set_cursor(0x574D5664 in encodings)
                wanted = QEMU_EXT_KEYS in encodings and hasattr(backend, "keycode")
                ack_keys, keycodes = wanted and not keycodes, wanted
                screens_on = RFB_SCREENS in encodings and RFB_DESKTOP_SIZE in encodings and hasattr(backend, "select_screen")
                announced = None
            elif kind == 3:
                incremental = read(9)[0] != 0
                notes = []
                if screens_on:
                    state = (backend.selected, json.dumps(backend.screens(), sort_keys=True))
                    if state != announced:
                        announced = state
                        notes.append(screens_rect(backend.screens(), backend.selected))
                if (backend.width, backend.height) != size:
                    # L'écran montré a changé : annoncer la nouvelle taille seule ; l'image entière part à la demande suivante.
                    size, previous = (backend.width, backend.height), None
                    notes.insert(0, struct.pack(">HHHHi", 0, 0, size[0], size[1], RFB_DESKTOP_SIZE))
                    write(struct.pack(">BxH", 0, len(notes)) + b"".join(notes))
                    continue
                time.sleep(max(0, backend.interval - (time.monotonic() - last_frame)))
                data = backend.grab()
                ack = tuple(notes) + ((struct.pack(">HHHHi", 0, 0, 0, 0, QEMU_EXT_KEYS),) if ack_keys else ())
                write(rfb_frame(data, backend.width, backend.height, previous, incremental, tight, rgb_order, backend.cursor(), ack))
                ack_keys = False
                previous = data
                last_frame = time.monotonic()
            elif kind == 4:
                down, sym = struct.unpack(">BxxI", read(7))
                sym = KEYPAD_KEYS.get(sym, sym)
                if backend.key(sym, down):
                    (pressed.add if down else pressed.discard)(sym)
            elif kind == 5:
                next_mask, pos_x, pos_y = struct.unpack(">BHH", read(5))
                backend.motion(min(backend.width - 1, pos_x), min(backend.height - 1, pos_y))
                for bit, number in ((1, 1), (2, 2), (4, 3)):
                    if (mask ^ next_mask) & bit:
                        backend.button(number, bool(next_mask & bit))
                for bit, number in ((8, 4), (16, 5)):
                    if next_mask & bit and not mask & bit:
                        backend.button(number, True)
                        backend.button(number, False)
                mask = next_mask
            elif kind == 255:                                    # message client QEMU
                if read(1)[0] != 0:
                    raise ValueError(t("Message RFB non pris en charge", "Unsupported RFB message", "Mensaje RFB no admitido"))
                down, sym, code = struct.unpack(">HII", read(10))
                keypad = KEYPAD_KEYS.get(sym)                    # pavé numérique : par son caractère, pas sa touche physique
                sym = keypad or sym
                evdev = _xt_to_evdev(code) if keycodes and keypad is None else 0
                if evdev:
                    backend.keycode(evdev, bool(down))
                    (codes.add if down else codes.discard)(evdev)
                elif backend.key(sym, down):
                    (pressed.add if down else pressed.discard)(sym)
            elif kind == 6:
                length = struct.unpack(">xxxI", read(7))[0]
                if length > 1024 * 1024:
                    raise ValueError("Presse-papiers trop volumineux")
                read(length)
            elif kind == 76:                                     # message loco « L » : sous-type 1 = montrer cet écran (0 : tous)
                sub, number = struct.unpack(">BH", read(3))
                if sub == 1 and screens_on:
                    backend.select_screen(number)
            else:
                raise ValueError(t("Message RFB non pris en charge", "Unsupported RFB message", "Mensaje RFB no admitido"))
            backend.flush()
    except EOFError:
        pass
    finally:
        for sym in pressed:
            backend.key(sym, False)
        for code in codes:
            backend.keycode(code, False)
        for bit, number in ((1, 1), (2, 2), (4, 3)):
            if mask & bit:
                backend.button(number, False)
        backend.flush()
        backend.close()
        signal.signal(signal.SIGTERM, previous_term)


CONSENT_SECONDS = 60


def desktop_users():
    """Comptes ouverts sur un écran, la session active d'abord ; l'écran de connexion n'en est pas un."""
    def loginctl(*args):
        return subprocess.run(["loginctl"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              universal_newlines=True, env=ENV, timeout=10, check=True).stdout
    found = []
    for line in loginctl("list-sessions", "--no-legend").splitlines():
        fields = line.split()
        if not fields:
            continue
        info = dict(item.split("=", 1) for item in loginctl("show-session", fields[0], "-p", "Class", "-p", "Type", "-p", "User", "-p", "State").splitlines() if "=" in item)
        if info.get("Class") == "user" and info.get("Type") in ("x11", "wayland"):
            found.append((info.get("State") != "active", int(info["User"])))
    return [uid for _, uid in sorted(found)]


def _session_environment(uid):
    """Ce qu'il faut pour afficher une fenêtre dans la session de ce compte, lu sur l'un de ses processus."""
    best, score = {}, 0
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            if os.stat("/proc/" + name).st_uid != uid:
                continue
            with open("/proc/" + name + "/environ", "rb") as f:
                values = f.read(65536).split(b"\0")
        except OSError:
            continue
        env = dict(v.decode("utf-8", "replace").split("=", 1) for v in values if b"=" in v)
        points = sum(bool(env.get(k)) for k in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"))
        if (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")) and points > score:
            best, score = env, points
    keep = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XDG_CURRENT_DESKTOP", "LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES")
    return {k: best[k] for k in keep if k in best}


def _consent_command(env, text):
    """Fenêtre de question : (commande, secondes à attendre), selon le bureau ; None si aucun outil n'est installé."""
    accept, refuse = t("Accepter", "Accept", "Aceptar"), t("Refuser", "Decline", "Rechazar")
    title = t("Prise de main à distance", "Remote control request", "Solicitud de control remoto")
    zenity = shutil.which("zenity")
    kdialog = shutil.which("kdialog")
    if kdialog and (not zenity or "KDE" in env.get("XDG_CURRENT_DESKTOP", "")):
        return [kdialog, "--title", title, "--yes-label", accept, "--no-label", refuse, "--yesno", text], CONSENT_SECONDS
    if zenity:
        return [zenity, "--question", "--no-markup", "--width=460", f"--title={title}", f"--text={text}", f"--ok-label={accept}",
                f"--cancel-label={refuse}", f"--timeout={CONSENT_SECONDS}"], CONSENT_SECONDS + 5
    return None


def ask_consent(uid, by, assistant):
    """Pose la question dans la session de ce compte : given, refused, timeout, failed ou no-tool."""
    env = _session_environment(uid)
    if not env:
        return "failed"
    global LANG                                 # la question s'adresse à cette personne : dans la langue de sa session
    session_lang = (env.get("LC_ALL") or env.get("LC_MESSAGES") or env.get("LANG") or "")[:2]
    if session_lang in ("fr", "en", "es"):
        LANG = session_lang
    who = re.sub(r"[^\w .@+-]", "", by)[:64] or t("un administrateur", "an administrator", "un administrador")
    if assistant:
        ask = t(f"Un assistant IA, au nom de {who}, demande à voir et à contrôler cet écran avec loco.",
                f"An AI assistant, on behalf of {who}, asks to view and control this screen with loco.",
                f"Un asistente de IA, en nombre de {who}, solicita ver y controlar esta pantalla con loco.")
    else:
        ask = t(f"{who} demande à voir et à contrôler cet écran avec loco.", f"{who} asks to view and control this screen with loco.",
                f"{who} solicita ver y controlar esta pantalla con loco.")
    text = ask + "\n\n" + t(f"Sans réponse dans {CONSENT_SECONDS} secondes, la demande est refusée.",
                             f"Without an answer within {CONSENT_SECONDS} seconds, the request is declined.",
                             f"Sin respuesta en {CONSENT_SECONDS} segundos, la solicitud se rechaza.")
    command = _consent_command(env, text)
    if command is None:
        return "no-tool"
    pw = pwd.getpwuid(uid)
    child = dict(env, HOME=pw.pw_dir, USER=pw.pw_name, LOGNAME=pw.pw_name, PATH=ENV.get("PATH", "/usr/bin:/bin"))

    def become():
        os.setgroups(os.getgrouplist(pw.pw_name, pw.pw_gid))
        os.setgid(pw.pw_gid)
        os.setuid(uid)
    try:
        code = subprocess.run(command[0], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=child, cwd="/",
                              preexec_fn=become, timeout=command[1]).returncode
    except subprocess.TimeoutExpired:
        return "timeout"
    return {0: "given", 1: "refused", 5: "timeout"}.get(code, "failed")


def require_consent(consent):
    """Avant toute capture : l'accord de la personne devant le poste, si loco le demande. Sans accord, pas de bureau."""
    if not consent:
        return
    try:
        users = desktop_users()
        answer = ask_consent(users[0], consent["by"], consent["assistant"]) if users else "nobody"
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        answer = "failed"
    if answer not in ("given", "nobody"):
        raise RuntimeError({
            "refused": t("La personne devant le poste a refusé l'ouverture du bureau distant.", "The person at the machine declined the remote desktop.", "La persona frente al equipo rechazó el escritorio remoto."),
            "timeout": t("Pas de réponse de la personne devant le poste : bureau distant refusé.", "No answer from the person at the machine: remote desktop declined.", "Sin respuesta de la persona frente al equipo: escritorio remoto rechazado."),
            "no-tool": t("Accord impossible à demander : ni zenity ni kdialog sur ce poste.", "Cannot ask for approval: neither zenity nor kdialog on this machine.", "No se puede solicitar la aprobación: ni zenity ni kdialog en este equipo."),
        }.get(answer, t("La demande d'accord n'a pas pu s'afficher sur ce poste : bureau distant refusé.", "The approval request could not be displayed on this machine: remote desktop declined.", "La solicitud de aprobación no pudo mostrarse en este equipo: escritorio remoto rechazado.")))
    os.write(consent["fd"], answer.encode())
    os.close(consent["fd"])


def consent_arguments(argv):
    """Accord demandé par le service des sessions (voir RemoteProcess) : {fd, by, assistant}, ou None."""
    values = dict(item[2:].split("=", 1) for item in argv if item.startswith("--consent-") and "=" in item)
    if "consent-fd" not in values:
        return None
    return {"fd": int(values["consent-fd"]), "by": values.get("consent-by", ""), "assistant": "--consent-assistant" in argv}


def linux_desktop(terminal_fallback=False, consent=None):
    """Serveur RFB 3.8 intégré, Tight/RGB compressé, sans port VNC : X11/XTest, GNOME Wayland via Mutter, autres Wayland via grim."""
    require_consent(consent)
    try:
        env = x11_environment()
    except RuntimeError as e:
        # Wayland est un bureau existant, pas une machine sans interface graphique.
        if "Wayland" in str(e):
            env = wayland_environment()
            if _login_screen(env["uid"]):
                # Écran de connexion seul : GNOME y refuse le bureau à distance (« Session creation inhibited »).
                if terminal_fallback:
                    return text_console()
                raise RuntimeError(t("Personne n'est connecté sur ce poste (écran de connexion) : le bureau distant s'ouvre sur une session ouverte. Le droit Terminal distant permet d'ouvrir la console texte.",
                                     "Nobody is logged in on this machine (login screen): the remote desktop opens on a logged-in session. The Remote terminal permission allows opening the text console.",
                                     "Nadie ha iniciado sesión en este equipo (pantalla de inicio de sesión): el escritorio remoto se abre en una sesión iniciada. El permiso Terminal remoto permite abrir la consola de texto."))
            # GNOME : API du bureau à distance de Mutter ; KDE Plasma : portail xdg-desktop-portal (ScreenCast +
            # RemoteDesktop) ; compositeurs wlroots : grim + périphérique d'entrée virtuel.
            return _rfb_serve(MutterBackend(env) if _gnome_session(env["uid"])
                              else KdePortalBackend(env) if _kde_session(env["uid"])
                              else WaylandBackend(env))
        if not terminal_fallback:
            raise RuntimeError(t("Aucun bureau X11. Le droit Terminal distant est requis pour ouvrir la console texte noVNC.", "No X11 desktop. The Remote terminal permission is required to open the noVNC text console.", "Ningún escritorio X11. Se requiere el permiso Terminal remoto para abrir la consola de texto noVNC."))
        return text_console()
    return _rfb_serve(X11Backend(env))


# --------------------------------------------------------------------------- gestionnaire de fichiers

# Trame : [u32 longueur en-tête][u32 longueur données] + en-tête JSON + données binaires.
# Les requêtes du navigateur et les réponses de l'agent empruntent le même relais d'octets que les terminaux.
FILE_HEADER_MAX = 64 * 1024
FILE_DATA_MAX = 1024 * 1024
FILE_CHUNK = 256 * 1024
FILE_LIST_MAX = 5000
USAGE_BUDGET = 25               # secondes : temps max d'un relevé d'espace disque (un très gros arbre rend un résultat partiel)


def _readn(fd, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = os.read(fd, n - len(buf))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def _writeall(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _read_frame(fd):
    prefix = _readn(fd, 8)
    if not prefix:
        return None                                  # fin de flux propre : le navigateur a fermé la session
    if len(prefix) < 8:
        raise ValueError("flux interrompu")
    hlen, dlen = struct.unpack(">II", prefix)
    if hlen > FILE_HEADER_MAX or dlen > FILE_DATA_MAX:
        raise ValueError("trame trop grande")
    header, data = _readn(fd, hlen), _readn(fd, dlen)
    if len(header) < hlen or len(data) < dlen:
        raise ValueError("flux interrompu")
    return json.loads(header.decode()), data


def _write_frame(fd, header, data=b""):
    blob = json.dumps(header, ensure_ascii=False).encode()
    _writeall(fd, struct.pack(">II", len(blob), len(data)) + blob + bytes(data))


class FileSession:
    """Opérations de fichiers exécutées en root sur le poste, pour le gestionnaire du portail.

    Chaque opération renvoie (en-tête, données) ; « read » porte un fragment du fichier, « write » reçoit un
    fragment d'un téléversement écrit dans un fichier temporaire renommé à la fin (remplacement atomique)."""
    def __init__(self):
        self.uploads = {}                            # chemin -> (fichier temporaire ouvert, nom temporaire)

    def cleanup(self):
        for handle, tmp in self.uploads.values():
            try:
                handle.close()
                os.unlink(tmp)
            except OSError:
                pass
        self.uploads.clear()

    def handle(self, header, data):
        op = header.get("op")
        method = getattr(self, "op_" + op, None) if isinstance(op, str) and op.isidentifier() else None
        if method is None:
            raise ValueError(t("opération inconnue", "unknown operation", "operación desconocida"))
        return method(header, data)

    # ------------------------------------------------------------------ inspection
    def _entry(self, name, full):
        link = os.path.islink(full)
        try:
            st = os.stat(full)                       # suit le lien : un lien vers un dossier se parcourt
            mode = st.st_mode
            kind = "dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "other"
            size, mtime = st.st_size, int(st.st_mtime)
        except OSError:
            try:
                st = os.lstat(full)
                mode, size, mtime = st.st_mode, st.st_size, int(st.st_mtime)
            except OSError:
                mode, size, mtime = 0, 0, 0
            kind = "other"
        return {"name": name, "type": kind, "size": size, "mtime": mtime, "mode": stat.S_IMODE(mode), "link": link}

    def op_hello(self, h, data):
        info = pwd.getpwuid(os.getuid())
        roots = [{"name": t("Racine", "Root", "Raíz"), "path": "/"}, {"name": t("Dossier personnel", "Home folder", "Carpeta personal"), "path": info.pw_dir}]
        return {"os": "linux", "sep": "/", "home": info.pw_dir, "user": info.pw_name,
                "host": socket.gethostname(), "roots": roots}, b""

    def op_list(self, h, data):
        path = os.path.abspath(h["path"])
        names = sorted(os.listdir(path))
        entries = [self._entry(name, os.path.join(path, name)) for name in names[:FILE_LIST_MAX]]
        entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
        parent = None if path == "/" else os.path.dirname(path)
        return {"path": path, "parent": parent, "entries": entries, "truncated": len(names) > FILE_LIST_MAX}, b""

    def op_stat(self, h, data):
        path = os.path.abspath(h["path"])
        reply = {"path": path, "exists": os.path.lexists(path)}
        if reply["exists"]:
            reply.update(self._entry(os.path.basename(path), path))
        return reply, b""

    def op_usage(self, h, data):
        """Espace disque : taille RÉCURSIVE de chaque élément du dossier, du plus gros au plus petit. Lecture seule,
        bornée dans le temps (un arbre énorme rend « partiel »). Les liens ne sont pas suivis (pas de double comptage)."""
        path = os.path.abspath(h["path"])
        deadline = time.monotonic() + USAGE_BUDGET
        try:
            with os.scandir(path) as it:
                kids = list(it)
        except OSError as e:
            raise ValueError(str(e))
        entries, total, partial = [], 0, len(kids) > FILE_LIST_MAX
        for child in kids[:FILE_LIST_MAX]:
            try:
                if child.is_symlink():
                    kind, size = ("dir" if child.is_dir() else "file"), 0
                elif child.is_dir(follow_symlinks=False):
                    size, part = self._tree_size(child.path, deadline)
                    kind, partial = "dir", partial or part
                else:
                    kind, size = "file", child.stat(follow_symlinks=False).st_size
            except OSError:
                kind, size = "other", 0
            total += size
            entries.append({"name": child.name, "type": kind, "size": size})
        entries.sort(key=lambda c: c["size"], reverse=True)
        return {"path": path, "parent": None if path == "/" else os.path.dirname(path),
                "total": total, "entries": entries, "partial": partial}, b""

    def _tree_size(self, root, deadline):
        """Somme des tailles de fichiers sous « root » (octets), arrêtée au budget ; renvoie (taille, partiel)."""
        total, stack = 0, [root]
        while stack:
            if time.monotonic() > deadline:
                return total, True
            try:
                with os.scandir(stack.pop()) as it:
                    for e in it:
                        try:
                            if e.is_symlink():
                                continue
                            if e.is_dir(follow_symlinks=False):
                                stack.append(e.path)
                            else:
                                total += e.stat(follow_symlinks=False).st_size
                        except OSError:
                            pass
            except OSError:
                pass
        return total, False

    # ------------------------------------------------------------------ modifications
    def op_mkdir(self, h, data):
        os.mkdir(os.path.abspath(h["path"]))
        return {}, b""

    def op_rename(self, h, data):
        path = os.path.abspath(h["path"])
        dest = os.path.join(os.path.dirname(path), os.path.basename(h["name"]))
        if os.path.lexists(dest):
            raise ValueError(t("Un élément porte déjà ce nom.", "An item already has that name.", "Un elemento ya tiene ese nombre."))
        os.rename(path, dest)
        return {"path": dest}, b""

    def op_move(self, h, data):
        path = os.path.abspath(h["path"])
        dest = os.path.join(os.path.abspath(h["to"]), os.path.basename(path))
        if os.path.lexists(dest):
            raise ValueError(t("Un élément porte déjà ce nom à destination.", "An item already has that name at the destination.", "Un elemento ya tiene ese nombre en el destino."))
        shutil.move(path, dest)
        return {"path": dest}, b""

    def op_copy(self, h, data):
        path = os.path.abspath(h["path"])
        dest = os.path.join(os.path.abspath(h["to"]), os.path.basename(path))
        if os.path.lexists(dest):
            raise ValueError(t("Un élément porte déjà ce nom à destination.", "An item already has that name at the destination.", "Un elemento ya tiene ese nombre en el destino."))
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.copytree(path, dest, symlinks=True)
        else:
            shutil.copy2(path, dest, follow_symlinks=False)
        return {"path": dest}, b""

    def op_delete(self, h, data):
        path = os.path.abspath(h["path"])
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
        return {}, b""

    def op_chmod(self, h, data):
        os.chmod(os.path.abspath(h["path"]), int(h["mode"]) & 0o7777)
        return {}, b""

    # ------------------------------------------------------------------ transfert
    def op_read(self, h, data):
        path = os.path.abspath(h["path"])
        offset = max(0, int(h.get("offset", 0)))
        length = max(0, min(int(h.get("length", FILE_CHUNK)), FILE_CHUNK))
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(offset)
            chunk = f.read(length)
        return {"offset": offset, "size": size, "eof": offset + len(chunk) >= size}, chunk

    def op_write(self, h, data):
        path = os.path.abspath(h["path"])
        offset = max(0, int(h.get("offset", 0)))
        entry = self.uploads.get(path)
        if offset == 0:
            if entry:
                entry[0].close()
            tmp = path + ".loco-part"
            entry = (open(tmp, "wb"), tmp)
            self.uploads[path] = entry
        elif entry is None:
            raise ValueError(t("Téléversement sans début.", "Upload without a start.", "Subida sin inicio."))
        handle = entry[0]
        handle.seek(offset)
        handle.write(data)
        if h.get("final"):
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(entry[1], path)
            self.uploads.pop(path, None)
        return {"offset": offset, "written": len(data), "final": bool(h.get("final"))}, b""

    def op_write_cancel(self, h, data):
        path = os.path.abspath(h["path"])
        entry = self.uploads.pop(path, None)
        if entry:
            entry[0].close()
            try:
                os.unlink(entry[1])
            except OSError:
                pass
        return {}, b""


def files_service():
    session = FileSession()
    try:
        while True:
            frame = _read_frame(0)
            if frame is None:
                break
            header, data = frame
            rid = header.get("id")
            try:
                reply, payload = session.handle(header, data)
                reply = dict(reply); reply["id"], reply["ok"] = rid, True
            except (OSError, ValueError, KeyError, TypeError) as e:
                reply = {"id": rid, "ok": False, "error": str(e)[:500], "errno": getattr(e, "errno", None)}
                payload = b""
            _write_frame(1, reply, payload)
    finally:
        session.cleanup()
    return 0


def main(argv):
    if os.geteuid() != 0:
        print(t("loco-client : lancez cette commande en root.", "loco-client: run this command as root.", "loco-client: ejecute este comando como root."), file=sys.stderr)
        return 1
    cmd = argv[0] if argv else "run"
    if cmd == "remote":
        return remote_service()
    if cmd == "desktop":
        try:
            linux_desktop(terminal_fallback="--terminal-fallback" in argv[1:], consent=consent_arguments(argv[1:]))
            return 0
        except Exception as e:
            print(str(e), file=sys.stderr)
            return 1
    if cmd == "files":
        return files_service()
    if cmd == "run":
        return service()
    if cmd == "os-upgrade":
        return os_upgrade_worker()
    if cmd == "enroll" and len(argv) == 5 and argv[1] == "--server" and argv[3] == "--key":
        return enroll(argv[2], argv[4])
    if cmd == "enroll" and len(argv) == 3 and argv[1] == "--server" and os.environ.get("LOCO_ENROLL_KEY"):
        return enroll(argv[2], os.environ["LOCO_ENROLL_KEY"])    # clé hors de la liste des processus
    if cmd == "status":
        return status_cmd()
    if cmd == "remove":
        conf = load(CONFIG)
        remove_local()
        print(t("Agent loco retiré de ce poste.", "loco agent removed from this machine.", "Agente loco retirado de este equipo.")
              + (t(" Retirez-le aussi de la liste du parc dans le portail.", " Also remove it from the fleet list in the portal.", " Retírelo también de la lista del parque en el portal.") if conf.get("token") else ""))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
