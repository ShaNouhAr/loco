"""Relais HTTPS des terminaux et flux RFB de l'agent ; aucune connexion au poste depuis le serveur.

Les octets sont acquittés, bornés et supprimés après lecture. Les sessions sont liées au compte ET à sa
connexion ; un changement de droits/mot de passe, une fermeture ou une perte de contact les révoque.
Les transactions courtes fonctionnent avec gunicorn comme avec waitress, sans serveur WebSocket séparé.
"""
import base64
import binascii
import datetime
import hashlib
import os
import secrets
import time

from flask import abort, flash, g, redirect, render_template, request, session, url_for

from . import app, features, fleet, permissions, scope
from .i18n import _, n_
from .auth import audit, can, login_required, require
from .db import db
from .util import back

PACKET = 256 * 1024
BUFFER = 2 * 1024 * 1024
BATCH = 1024 * 1024
OPEN = ("waiting", "active")
# Sessions d'un assistant IA (MCP) : gardées entre deux appels, sans navigateur pour signaler sa présence. Le bureau
# (écran déverrouillé sous GNOME) se ferme plus tôt que le terminal et les fichiers.
MCP_IDLE, MCP_DESKTOP_IDLE = 300, 120
SERVER_SESSIONS, KIND_SESSIONS, DEVICE_SESSIONS = 8, 2, 4    # serveur, poste et type, poste (l'agent Windows n'en sert pas plus)
CONSENT_VERSION = fleet.CONSENT_VERSION
EVENTS_AGENT = fleet.EVENTS_AGENT
# Cadence d'un agent sans session ouverte. Une session demandée attend le prochain relevé de l'agent : c'est le temps
# d'ouverture d'un terminal ou d'un bureau. Poste regardé (fiche ouverte, session en cours ou tout juste fermée) : plusieurs
# relevés par seconde. Sinon, aussi court que le parc le permet sans charger le serveur : IDLE_BUDGET échanges par
# seconde au plus pour tout le parc (≈ 2 ms chacun), entre IDLE_FAST et IDLE_SLOW secondes par poste. Un appareil
# Android au repos garde son rythme (batterie).
IDLE_SLOW, IDLE_FAST, IDLE_ANDROID, IDLE_WATCHED, IDLE_BUDGET = 5, 1, 3, 0.3, 25
WATCH = 30
_watched, _crowd = {}, [0.0, 0]              # en mémoire : un seul processus sert le portail ; à défaut, rythme lent
# Canal distant d'un appareil Android, à part de sa présence (contact régulier toutes les 2 min) : l'application relève
# ses sessions toutes les 20 s au plus (canal persistant), toutes les 3 s sinon. Muet depuis CHANNEL_SILENT s alors que
# l'appareil est en ligne : elle ne prendrait pas une session (fil arrêté, application gelée par la gestion d'énergie
# du téléphone). En mémoire : un portail qui vient de démarrer ne sait rien pendant CHANNEL_GRACE s.
CHANNEL_SILENT, CHANNEL_GRACE = 60, 90
_channel, _started = {}, time.time()
# Appareil sur batterie (application 2.234 et plus) : il annonce à chaque échange (« quiet ») le silence qu'il va garder,
# jusqu'à QUIET_MAX s, au lieu de se réveiller toutes les 20 s. Le relais garde la connexion d'autant (relay.py) et le
# canal n'est dit muet qu'au-delà. QUIET_MAX reste sous fleet.ONLINE_SECONDS : ces signes de vie portent aussi la présence.
QUIET_MAX = 300
_quiet = {}


def quiet_seconds(data):
    """Silence annoncé par un agent, borné ; 0 pour ceux qui n'annoncent rien (signe de vie toutes les 20 s au plus)."""
    value = data.get("quiet") if isinstance(data, dict) else None
    return max(0, min(QUIET_MAX, value)) if isinstance(value, int) and not isinstance(value, bool) else 0


def channel(dev):
    """État du canal distant d'un appareil Android en ligne : {"state": "ok" | "silent", "since": dernier échange (epoch,
    0 si aucun depuis le démarrage du portail)} ; None quand on ne sait pas (autre système, appareil hors ligne,
    portail tout juste démarré)."""
    if dev["os_family"] != "android" or not fleet.is_online(dev):
        return None
    now, last = time.time(), _channel.get(dev["id"], 0)
    if now - last < CHANNEL_SILENT + _quiet.get(dev["id"], 0):
        return {"state": "ok", "since": last}
    if now - _started < CHANNEL_GRACE:
        return None
    return {"state": "silent", "since": last}


@app.template_global("channel_since")
def channel_text(state):
    """Heure du dernier échange d'un canal muet (« 20:24 »), "" si aucun depuis le démarrage du portail."""
    if not state or not state.get("since"):
        return ""
    return time.strftime("%H:%M", time.localtime(state["since"]))


def watch(dev_id, seconds=WATCH):
    """Quelqu'un s'intéresse à ce poste : son agent relève le canal distant plusieurs fois par seconde."""
    now = time.time()
    if len(_watched) > 256:
        for key, until in list(_watched.items()):
            if until < now:
                _watched.pop(key, None)
    _watched[dev_id] = max(_watched.get(dev_id, 0), now + seconds)


def idle_interval(conn, dev):
    """Secondes entre deux relevés du canal distant par un agent sans session (agents 2.157 et plus ; les précédents
    restent à 5 s)."""
    now = time.time()
    if _watched.get(dev["id"], 0) > now:
        return IDLE_WATCHED
    if now - _crowd[0] > 60:
        recent = (datetime.datetime.now() - datetime.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        _crowd[:] = [now, conn.execute("SELECT COUNT(*) FROM devices WHERE state='active' AND last_seen>=?", (recent,)).fetchone()[0]]
    floor = IDLE_ANDROID if dev["os_family"] == "android" else IDLE_FAST
    return min(IDLE_SLOW, max(floor, round(_crowd[1] / IDLE_BUDGET, 1)))


def _owner():
    return hashlib.sha256(session["csrf"].encode()).hexdigest()


def asks_consent(dev, kind, requested=False):
    """Bureau distant soumis à l'accord de la personne devant le poste : exigé sur ce poste, ou demandé pour cette session."""
    return kind == "desktop" and (bool(dev["remote_consent"]) or requested)


def consent_ready(dev):
    """Un agent plus ancien ouvrirait le bureau sans rien demander : la session est alors refusée, jamais ouverte sans accord."""
    return fleet.version_key(dev["agent_version"]) >= CONSENT_VERSION


def _close(sid, reason, username="loco"):
    row = db().execute("SELECT s.state,s.kind,COALESCE(d.hostname, s.target) AS hostname FROM remote_sessions s "
                       "LEFT JOIN devices d ON d.id=s.device_id WHERE s.id=?", (sid,)).fetchone()
    if row is not None and row["state"] != "closed":
        db().execute("INSERT INTO audit(at,username,ip,action,detail) VALUES (?,?,?,?,?)",
                     (fleet._now(), username, request.remote_addr or "", "parc.session.fermeture",
                      f"{row['hostname']} : {row['kind']}, {sid} ({reason[:300]})"))
    db().execute("UPDATE remote_sessions SET state='closed', error=? WHERE id=?", (reason[:300], sid))
    db().execute("DELETE FROM remote_packets WHERE session_id=?", (sid,))


def _expiry_reason(conn, sid, now):
    """Pourquoi une session se ferme seule : l'appareil ne l'a jamais prise (et pourquoi, quand loco le sait), ou ne
    répond plus ; sinon expiration ou droits retirés. Le navigateur affiche ce motif au lieu de rester sans réponse."""
    row = conn.execute("SELECT s.*, d.os_family FROM remote_sessions s LEFT JOIN devices d ON d.id=s.device_id WHERE s.id=?",
                       (sid,)).fetchone()
    if row is None or row["device_id"] is None or row["expires"] < now:
        return "Session expirée ou accès révoqué."
    dev = conn.execute("SELECT * FROM devices WHERE id=?", (row["device_id"],)).fetchone()
    if dev is None or dev["state"] != "active":
        return "Session expirée ou accès révoqué."
    if row["agent_seen"] and row["agent_seen"] < now - 30:
        return "L'appareil ne répond plus depuis 30 s (veille, réseau perdu ou application arrêtée) : session fermée."
    if not row["agent_seen"] and row["created"] < now - 30:
        if not fleet.is_online(dev):
            return f"Le poste n'a pas pris la session : il est hors ligne (dernier contact {fleet.ago_text(dev['last_seen'])})."
        state = channel(dev)
        if state and state["state"] == "silent":
            since = channel_text(state)
            return ("L'appareil n'a pas pris la session : son application loco ne relève plus ses sessions"
                    + (f" depuis {since}" if since else "") + " alors que son contact régulier passe (veille ou gestion "
                    "d'énergie du téléphone ; sur un Honor ou un Huawei, réglage « Lancement en arrière-plan » de "
                    "l'application loco). Elle relance son canal au contact suivant : réessayez dans deux minutes.")
        return "Le poste n'a pas pris la session en 30 s : il est peut-être en veille ou son réseau est lent ; réessayez."
    return "Session expirée ou accès révoqué."


def _prune():
    now = time.time()
    conn = db()
    expired = conn.execute(
        "SELECT s.id FROM remote_sessions s JOIN users u ON u.id=s.user_id LEFT JOIN devices d ON d.id=s.device_id "
        "WHERE s.state IN ('waiting','active') AND (s.expires<? OR s.browser_seen<(CASE WHEN s.owner NOT LIKE 'mcp:%' THEN ? "
        "WHEN s.kind='desktop' THEN ? ELSE ? END) OR (s.agent_seen>0 AND s.agent_seen<?) OR (s.agent_seen=0 AND s.created<?) OR "
        "u.disabled=1 OR u.pw_version!=s.pw_version OR (d.id IS NOT NULL AND d.state!='active'))",
        (now, now - 60, now - MCP_DESKTOP_IDLE, now - MCP_IDLE, now - 30, now - 30)).fetchall()
    for row in expired:
        _close(row["id"], _expiry_reason(conn, row["id"], now))
    fleets = {}
    for row in conn.execute("SELECT s.id,s.kind,s.terminal_fallback,s.device_id,s.target,u.role FROM remote_sessions s "
                            "JOIN users u ON u.id=s.user_id WHERE s.state IN ('waiting','active')").fetchall():
        grants = permissions.role_permissions(conn, row["role"])
        if row["device_id"] is None:            # session hors du parc : terminal d'un Home Assistant, d'un Proxmox, d'un équipement réseau
            feature = target_feature(row["target"])
            if not {feature + ".view", feature + ".shell"} <= grants or not features.enabled(feature):
                _close(row["id"], "Droit d'accès distant révoqué.")
            continue
        if ("fleet.view" not in grants or "remote." + row["kind"] not in grants
                or row["terminal_fallback"] and "remote.terminal" not in grants):
            _close(row["id"], "Droit d'accès distant révoqué.")
            continue
        if row["role"] not in fleets:
            fleets[row["role"]] = scope.resolve(conn, row["role"])
        if fleets[row["role"]] is not None and row["device_id"] not in fleets[row["role"]]:
            _close(row["id"], "Poste sorti du parc du profil.")
    conn.execute("DELETE FROM remote_sessions WHERE state='closed' AND browser_seen<?", (now - 120,))


def make_room(dev, kind, mine=None):
    """Libère la place d'une nouvelle session en fermant d'abord les sessions d'assistant IA inactives (aucun appel en
    cours : un appel relit la session toutes les 50 ms) : une personne passe avant l'assistant, qui rouvrira la sienne
    au besoin. mine (propriétaire « mcp:<accès> ») : l'assistant ne ferme que les siennes."""
    conn, now = db(), time.time()
    owners = ("(owner=? OR owner LIKE ?)", (mine, mine + ":%")) if mine else ("owner LIKE 'mcp:%'", ())
    limits = [("device_id=? AND kind=?", (dev["id"], kind), KIND_SESSIONS), ("1", (), SERVER_SESSIONS)]
    if dev["os_family"] == "windows":
        limits.append(("device_id=?", (dev["id"],), DEVICE_SESSIONS))
    for where, args, limit in limits:
        excess = conn.execute(f"SELECT COUNT(*) FROM remote_sessions WHERE state IN ('waiting','active') AND {where}",
                              args).fetchone()[0] - limit + 1
        if excess > 0:
            for row in conn.execute(f"SELECT id FROM remote_sessions WHERE state IN ('waiting','active') AND {where} AND "
                                    f"{owners[0]} AND browser_seen<? ORDER BY browser_seen LIMIT ?",
                                    (*args, *owners[1], now - 3, excess)).fetchall():
                _close(row["id"], "Session MCP inactive fermée pour laisser la place à une autre session.")


def _relay_transaction():
    """Transaction du relais : paquets et état de session éphémères (exclus des sauvegardes). Sans fsync à chaque
    validation (WAL + synchronous=NORMAL), elle reste cohérente après un arrêt brutal et coûte deux fois moins par requête."""
    conn = db()
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("BEGIN IMMEDIATE")
    _prune()
    return conn


def _integer(value, low, high):
    try:
        number = int(value)
    except (TypeError, ValueError):
        abort(400)
    if not low <= number <= high:
        abort(400)
    return number


def _append(row, direction, seq, encoded):
    if not isinstance(encoded, str) or len(encoded) > (PACKET * 4 // 3 + 8):
        abort(413)
    if not encoded:
        return
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        abort(400)
    if len(data) > PACKET:
        abort(413)
    key = "input_seq" if direction == "in" else "output_seq"
    seq = _integer(seq, 1, 2**53 - 1)
    if seq <= row[key]:  # retransmission après une réponse perdue : ne jamais rejouer une saisie
        return
    if seq != row[key] + 1:
        abort(409)
    size = db().execute("SELECT COALESCE(SUM(length(data)),0) FROM remote_packets WHERE session_id=? "
                        "AND direction=?", (row["id"], direction)).fetchone()[0]
    if size + len(data) > BUFFER:
        abort(429)
    db().execute("INSERT INTO remote_packets VALUES (?,?,?,?)", (row["id"], direction, seq, data))
    db().execute(f"UPDATE remote_sessions SET {key}=? WHERE id=?", (seq, row["id"]))


def _read(row, direction, ack):
    key = "input_seq" if direction == "in" else "output_seq"
    ack = _integer(ack, 0, row[key])
    db().execute("DELETE FROM remote_packets WHERE session_id=? AND direction=? AND seq<=?",
                 (row["id"], direction, ack))
    packets, size = [], 0
    limit = BATCH if direction == "out" else PACKET
    for packet in db().execute("SELECT seq,data FROM remote_packets WHERE session_id=? AND direction=? "
                               "ORDER BY seq", (row["id"], direction)):
        if size and size + len(packet["data"]) > limit:
            break
        packets.append({"seq": packet["seq"], "data": base64.b64encode(packet["data"]).decode()})
        size += len(packet["data"])
    return packets


def open_server_session(target, label, audit_action, key_dir, known_line, argv_for, env):
    """Terminal tenu par le serveur loco lui-même (Home Assistant, Proxmox, équipement réseau) : session distante
    « ssh » vers target (« proxmox:3 »…), dans les mêmes limites que les autres. Le fichier des clés d'hôte de la
    session est écrit depuis la base (dossier d'état privé) et retiré à la fin ; argv_for(chemin) donne la commande."""
    from . import adb
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    _prune()
    if conn.execute("SELECT COUNT(*) FROM remote_sessions WHERE state IN ('waiting','active')").fetchone()[0] >= SERVER_SESSIONS:
        abort(409, _('Huit sessions sont déjà ouvertes.'))
    if conn.execute("SELECT COUNT(*) FROM remote_sessions WHERE target=? AND state IN ('waiting','active')", (target,)).fetchone()[0] >= KIND_SESSIONS:
        abort(409, _('Deux sessions de ce type sont déjà ouvertes sur ce poste.'))
    sid, now = secrets.token_hex(16), time.time()
    conn.execute("INSERT INTO remote_sessions (id,user_id,owner,pw_version,kind,created,browser_seen,expires,target) VALUES (?,?,?,?,?,?,?,?,?)",
                 (sid, g.user["id"], _owner(), g.user["pw_version"], "ssh", now, now, now + 3600, target))
    audit(audit_action, f"{label}, {sid}")
    os.makedirs(key_dir, mode=0o700, exist_ok=True)
    known = os.path.join(key_dir, "session-" + sid)
    with open(os.open(known, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="ascii") as f:
        f.write(known_line)

    def tidy():
        try:
            os.unlink(known)
        except OSError:
            pass
    adb.start_command(sid, argv_for(known), env, "ssh", after=tidy)
    return redirect(url_for("remote_session", sid=sid, **({"view": "console"} if request.form.get("view") == "console" else {})))


def close_server_sessions(conn, target, reason):
    """Sessions ouvertes vers target fermées (liaison retirée, équipement oublié…)."""
    for row in conn.execute("SELECT id FROM remote_sessions WHERE target=? AND state!='closed'", (target,)).fetchall():
        conn.execute("UPDATE remote_sessions SET state='closed', error=? WHERE id=?", (reason, row["id"]))


def target_feature(target):
    """Fonctionnalité dont relève une session hors du parc, d'après sa cible (« proxmox:3 », « net:5 »…)."""
    return {"proxmox": "proxmox", "net": "network"}.get((target or "").partition(":")[0], "homeassistant")


def _browser_session(sid):
    row = db().execute("SELECT s.*,COALESCE(d.hostname, h.name, p.name, n.name, '') AS hostname,COALESCE(d.os_family, '') AS os_family "
                       "FROM remote_sessions s LEFT JOIN devices d ON d.id=s.device_id "
                       "LEFT JOIN homeassistant_hosts h ON s.target = 'homeassistant:' || h.id "
                       "LEFT JOIN proxmox_hosts p ON s.target = 'proxmox:' || p.id "
                       "LEFT JOIN net_devices n ON s.target = 'net:' || n.id "
                       "WHERE s.id=? AND s.user_id=? AND s.owner=? AND s.pw_version=?",
                       (sid, g.user["id"], _owner(), g.user["pw_version"])).fetchone()
    if row is None:
        abort(404)
    if row["kind"] == "ssh":
        require(target_feature(row["target"]) + ".shell")
    else:
        require("remote." + row["kind"])
    return row


def _origin(row):
    """D'où vient une session, et la route qui en ouvre une autre : la fiche du poste — ou, pour une session hors du
    parc, la page Home Assistant."""
    if row["device_id"] is None and row["target"].startswith("net:"):
        dev_id = row["target"].partition(":")[2]
        if dev_id.isdigit():
            return {"back": url_for("network_device", dev_id=int(dev_id)), "label": _("Retour à l'équipement"), "page": _("Équipements réseau"),
                    "open": url_for("network_shell", dev_id=int(dev_id))}
        return {"back": url_for("network"), "label": _("Retour aux équipements"), "page": _("Équipements réseau"), "open": url_for("network")}
    if row["device_id"] is None and row["target"].startswith("proxmox:"):
        host_id = row["target"].partition(":")[2]
        if host_id.isdigit():
            return {"back": url_for("proxmox_system_host", host_id=int(host_id)), "label": _("Retour à Proxmox"), "page": "Proxmox",
                    "open": url_for("proxmox_shell", host_id=int(host_id))}
        return {"back": url_for("fleet"), "label": _("Retour à Mon parc"), "page": "Proxmox", "open": url_for("fleet")}
    if row["device_id"] is None:
        host_id = row["target"].partition(":")[2]
        return {"back": url_for("homeassistant"), "label": _("Retour à Home Assistant"), "page": "Home Assistant",
                "open": url_for("homeassistant_shell", host_id=int(host_id)) if host_id.isdigit() else url_for("homeassistant")}
    return {"back": url_for("fleet_device", dev_id=row["device_id"]), "label": _("Retour au poste"), "page": _("Fiche du poste"),
            "open": url_for("remote_open", dev_id=row["device_id"])}


@app.route("/fleet/<int:dev_id>/session", methods=["POST"])
@login_required
def remote_open(dev_id):
    dev = fleet._get(dev_id)
    kind = request.form.get("kind")
    if kind not in ("terminal", "desktop", "files", "adb", "events", "services") or dev["state"] != "active":
        abort(400)
    if kind in ("events", "services") and dev["os_family"] != "windows":
        abort(400)                                  # observateur d'événements et services : Windows seulement
    require("remote." + kind)
    from . import reservations
    held = reservations.guard(dev, kind)            # poste réservé par un autre compte : son mot de passe d'abord
    if held is not None:
        return reservations.refuse(dev, held, kind)
    serial = ""
    if kind == "adb":
        # Terminal adb : loco se connecte lui-même à l'appareil (réseau local) ; l'application loco n'y prend pas part.
        from . import adb
        if dev["os_family"] != "android":
            abort(400)
        if not features.enabled("android"):
            abort(403)
        try:
            serial = adb.ensure(dev)
        except ValueError as e:
            abort(409, str(e))
    minimum = (0,) if kind == "adb" else (2, 23) if kind == "files" else EVENTS_AGENT if kind == "events" else fleet.SERVICES_AGENT if kind == "services" else (2, 4)
    if fleet.version_key(dev["agent_version"]) < minimum:
        abort(409, _("L'agent doit être mis à jour vers la version %(v)s.0.", v='.'.join(map(str, minimum))))
    consent = asks_consent(dev, kind, request.form.get("consent") == "1")
    if consent and not consent_ready(dev):
        abort(409, _("Demander l'accord de l'utilisateur exige l'agent %(v)s.0 ou plus récent sur ce poste (il se met à jour seul).",
                     v='.'.join(map(str, CONSENT_VERSION))))
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    _prune()
    make_room(dev, kind)
    if conn.execute("SELECT COUNT(*) FROM remote_sessions WHERE state IN ('waiting','active')").fetchone()[0] >= SERVER_SESSIONS:
        abort(409, _('Huit sessions sont déjà ouvertes.'))
    if conn.execute("SELECT COUNT(*) FROM remote_sessions WHERE device_id=? AND kind=? AND state IN ('waiting','active')",
                    (dev_id, kind)).fetchone()[0] >= KIND_SESSIONS:
        abort(409, _('Deux sessions de ce type sont déjà ouvertes sur ce poste.'))
    sid, now = secrets.token_hex(16), time.time()
    conn.execute("INSERT INTO remote_sessions (id,device_id,user_id,owner,pw_version,kind,created,browser_seen,expires,terminal_fallback,consent) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (sid, dev_id, g.user["id"], _owner(), g.user["pw_version"], kind,
                                                now, now, now + 3600,
                                                int(kind == "desktop" and dev["os_family"] != "windows" and can("remote.terminal")),
                                                "pending" if consent else ""))
    audit("parc.session.ouverture", f"{dev['hostname']} : {kind}, {sid}{', accord demandé' if consent else ''}")
    watch(dev_id, 120)                        # une session en appelle souvent une autre (console, fichiers, reprise)
    if kind == "adb":
        from . import adb
        adb.start(sid, serial)
    if kind in ("files", "events"):           # onglets intégrés à la fiche du poste : pas de page dédiée (audit a validé)
        return {"sid": sid, "io": url_for("remote_io", sid=sid)}
    if kind == "services":
        from . import winservices
        return {"sid": sid, "io": url_for("remote_io", sid=sid), **winservices.access(dev)}
    return redirect(url_for("remote_session", sid=sid, **({"view": "console"} if request.form.get("view") == "console" else {})))


@app.route("/fleet/session/<sid>")
@login_required
def remote_session(sid):
    db().execute("BEGIN IMMEDIATE")
    _prune()
    row = _browser_session(sid)
    if row["browser_attached"] and row["state"] in OPEN:
        _close(sid, "Page rechargée : ouvrez une nouvelle session.", g.user["username"])
    else:
        db().execute("UPDATE remote_sessions SET browser_attached=1 WHERE id=?", (sid,))
    row = _browser_session(sid)
    db().commit()
    unlock = None
    if row["kind"] == "desktop" and row["os_family"] == "android" and row["device_id"]:
        from . import unlock_codes                       # code de déverrouillage retenu par cet utilisateur (sa nature)
        unlock = unlock_codes.saved(g.user["id"], row["device_id"])
    # Canal des sessions déjà muet à l'ouverture : la page le dit tout de suite, au lieu d'attendre 15 s.
    state = None
    if row["device_id"] and row["kind"] != "adb":
        dev = db().execute("SELECT * FROM devices WHERE id=?", (row["device_id"],)).fetchone()
        state = channel(dev) if dev is not None else None
    return render_template("remote_session.html", remote=row, origin=_origin(row), detached=request.args.get("view") == "console",
                           unlock=unlock, channel_silent=state if state and state["state"] == "silent" else None)


@app.route("/fleet/session/<sid>/io", methods=["POST"])
@login_required
def remote_io(sid):
    if (request.content_length or 0) > 400000:
        abort(413)
    conn = _relay_transaction()
    row = _browser_session(sid)
    if request.form.get("close") == "1":
        _close(sid, "Session fermée par l'administrateur.", g.user["username"])
        conn.commit()
        return {"state": "closed", "packets": [], "ack": row["input_seq"]}
    if row["state"] in OPEN:
        if row["device_id"] is not None:
            watch(row["device_id"], 60)       # session fermée puis rouverte : la reprise ne fait pas attendre
        seq, data = request.form.get("seq", 0), request.form.get("data", "")
        if row["kind"] == "services":         # seul flux lu avant d'être transmis : droit de gérer et journal
            from . import winservices
            data = winservices.check(row, seq, data)
        _append(row, "in", seq, data)
        cols = _integer(request.form.get("cols", row["cols"]), 20, 500)
        rows = _integer(request.form.get("rows", row["rows"]), 5, 200)
        conn.execute("UPDATE remote_sessions SET browser_seen=?,cols=?,rows=? WHERE id=?", (time.time(), cols, rows, sid))
    packets = _read(row, "out", request.form.get("ack", 0))
    row = conn.execute("SELECT * FROM remote_sessions WHERE id=?", (sid,)).fetchone()
    conn.commit()
    response = {"state": row["state"], "error": row["error"], "packets": packets, "ack": row["input_seq"], "consent": row["consent"]}
    return response, 200, {"Cache-Control": "no-store"}


@app.route("/agent/api/remote", methods=["POST"])
def remote_agent():
    dev, data = fleet._device(), fleet._json()
    if dev["state"] != "active":
        abort(403)
    _channel[dev["id"]] = time.time()                # canal distant vivant (état montré à part de la présence)
    _quiet[dev["id"]] = quiet_seconds(data)
    updates = data.get("sessions", [])
    if not isinstance(updates, list) or len(updates) > 8:
        abort(400)
    conn = _relay_transaction()
    requested, acks, finished, agreed = [], {}, [], []
    for update in updates:
        if not isinstance(update, dict) or not isinstance(update.get("id"), str):
            abort(400)
        sid = update["id"]
        row = conn.execute("SELECT * FROM remote_sessions WHERE id=? AND device_id=? AND kind!='adb'", (sid, dev["id"])).fetchone()
        if row is None:
            continue
        requested.append(sid)
        if row["state"] not in OPEN:
            continue
        if row["consent"] == "pending":
            answer = update.get("consent")
            if answer in ("given", "nobody"):
                conn.execute("UPDATE remote_sessions SET consent=? WHERE id=?", (answer, sid))
                agreed.append(f"{dev['hostname']} : {sid}, " + ("accepté sur le poste" if answer == "given" else "personne de connecté à qui demander"))
            elif update.get("data"):            # jamais d'image du poste vers le navigateur sans cette réponse
                _close(sid, "Bureau envoyé par l'agent sans l'accord demandé.")
                continue
        _append(row, "out", update.get("seq", 0), update.get("data", ""))
        acks[sid] = update.get("ack", 0)
        state = update.get("state", "active")
        if state not in ("active", "closed"):
            abort(400)
        error = str(update.get("error", ""))[:300]
        conn.execute("UPDATE remote_sessions SET state=?,error=?,agent_seen=? WHERE id=?", (state, error, time.time(), sid))
        if state == "closed":
            finished.append(f"{dev['hostname']} : {row['kind']}, {sid} ({error})")
    # Une session active absente de la mémoire de l'agent ne peut pas reprendre un flux PTY/RFB à mi-parcours.
    # Cela arrive après un redémarrage du service ou une mise à jour de l'agent.
    for row in conn.execute("SELECT id FROM remote_sessions WHERE device_id=? AND state='active' AND kind!='adb'", (dev["id"],)).fetchall():
        if row["id"] not in requested:
            _close(row["id"], "Agent redémarré : ouvrez une nouvelle session.")
    output = []
    # Terminal adb : relayé par loco lui-même, jamais par l'application de l'appareil.
    for row in conn.execute("SELECT * FROM remote_sessions WHERE device_id=? AND kind!='adb'", (dev["id"],)).fetchall():
        if row["state"] not in OPEN and row["id"] not in requested:
            continue
        packets = _read(row, "in", acks.get(row["id"], 0)) if row["state"] in OPEN else []
        output.append({"id": row["id"], "kind": row["kind"], "state": row["state"], "packets": packets,
                       "terminal_fallback": bool(row["terminal_fallback"]),
                       "ack": row["output_seq"], "cols": row["cols"], "rows": row["rows"],
                       "expires_in": max(0, int(row["expires"] - time.time()))})
        if row["consent"] == "pending":
            requester = conn.execute("SELECT username FROM users WHERE id=?", (row["user_id"],)).fetchone()
            output[-1]["consent"] = {"by": requester["username"] if requester else "", "assistant": row["owner"].startswith("mcp:")}
    from . import monitoring
    if isinstance(data.get("metrics"), dict):            # relevé en direct (agents 2.71 et plus)
        monitoring.record_live(conn, dev["id"], data["metrics"])
    live = monitoring.live_wanted(dev)
    fleet.record_contact(dev, conn)
    conn.commit()
    for detail in agreed:
        audit("parc.session.accord", detail, username="agent")
    for detail in finished:
        audit("parc.session.fin", detail, username="agent")
    idle = idle_interval(conn, dev)
    answer = {"sessions": output, "interval": 0.025 if output else (min(idle, monitoring.LIVE_INTERVAL) if live else idle)}
    if live:
        answer["live"] = monitoring.LIVE_INTERVAL
    if dev["os_family"] == "android":
        answer["quiet"] = QUIET_MAX                  # silence accepté d'un appareil sur batterie
    # Une action attend ce poste : par ce canal déjà ouvert (toutes les 5 s), on lui demande un contact principal tout
    # de suite, au lieu d'attendre la minuterie de deux minutes — l'action part ainsi en quelques secondes, sans pour
    # autant multiplier les contacts au repos.
    if fleet.deliverable(conn, dev) and conn.execute(
            "SELECT 1 FROM device_commands WHERE device_id=? AND state='queued' AND (run_after='' OR run_after<=?) "
            "LIMIT 1", (dev["id"], fleet._now())).fetchone():
        answer["checkin"] = True
    return answer, 200, {"Cache-Control": "no-store"}


@app.route("/fleet/<int:dev_id>/remote-consent", methods=["POST"])
@login_required
def fleet_remote_consent(dev_id):
    """Exiger, ou non, l'accord de la personne devant ce poste avant chaque bureau distant."""
    dev = fleet._get(dev_id)
    enabled = request.form.get("enabled") == "1"
    db().execute("UPDATE devices SET remote_consent=? WHERE id=?", (int(enabled), dev_id))
    audit("parc.accord-reglage", f"{dev['hostname']} : {'exigé' if enabled else 'plus exigé'}", commit=False)
    db().commit()
    flash(_("%(dev)s : la personne devant le poste devra accepter chaque ouverture du bureau distant.", dev=dev["hostname"]) if enabled
          else _("%(dev)s : le bureau distant s'ouvre de nouveau sans demander d'accord.", dev=dev["hostname"]), "ok")
    return back("fleet_device", dev_id=dev_id)


@app.route("/fleet/groups/<int:group_id>/remote-consent", methods=["POST"])
@login_required
def fleet_group_remote_consent(group_id):
    """Exiger, ou non, l'accord de la personne devant le poste avant le bureau distant, sur tous les postes d'un groupe."""
    from . import groups
    group = groups._group("device", group_id)
    enabled = request.form.get("enabled") == "1"
    cur = db().execute("UPDATE devices SET remote_consent=? WHERE state='active' "
                       "AND id IN (SELECT device_id FROM device_group_members WHERE group_id=?)" + scope.sql(),
                       (int(enabled), group_id))
    n = cur.rowcount
    audit("parc.accord-reglage", f"groupe {group['name']} : {n} poste(s), {'exigé' if enabled else 'plus exigé'}", commit=False)
    db().commit()
    if not n:
        flash(_("Aucun poste actif dans le groupe %(name)s.", name=group["name"]), "error")
    else:
        flash(n_("Accord avant le bureau distant exigé sur %(num)s poste du groupe %(name)s.", "Accord avant le bureau distant exigé sur %(num)s postes du groupe %(name)s.", n, name=group["name"]) if enabled
              else n_("Accord avant le bureau distant retiré sur %(num)s poste du groupe %(name)s.", "Accord avant le bureau distant retiré sur %(num)s postes du groupe %(name)s.", n, name=group["name"]), "ok")
    return back("fleet_groups", _anchor=f"group-{group_id}")
