"""Alertes et notifications : e-mail (SMTP) et webhook, sur l'état du serveur et du parc.

Simple à configurer (une page, des interrupteurs, un bouton « Tester ») et sans spam : chaque condition a une
clé et un délai de répétition. L'évaluation tourne côté serveur, dans un fil de fond lancé au démarrage du portail.
"""
import datetime
import hashlib
import hmac
import json
import os
import smtplib
import ssl
import threading
import time
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate

from flask import abort, flash, render_template, request

from . import app, config, features
from .i18n import _, n_
from .auth import audit, can, login_required, require
from .db import db, transaction, lease
from .util import sealer

SETTING = "alerts_config"
SEVERITY = {"info": 0, "warning": 1, "critical": 2}
CHANNELS = ("email", "webhook")
SECRET_FIELDS = {"email": "password", "webhook": "secret"}
MASK = "••••••••"                               # affiché à la place d'un secret déjà enregistré

# clé -> libellé, description, groupe, gravité par défaut, champ de seuil (ou None), délai de répétition (s), parc ?
RULES = {
    "service_down":     (lambda: _("Service arrêté"),            lambda: _("Un service de loco (nginx, cache, portail, agent) n'est plus actif."),
                         "server", "critical", None, 1800, False),
    "cert_expiring":    (lambda: _("Certificat HTTPS qui expire"), lambda: _("Le certificat du serveur arrive à expiration."),
                         "server", "warning", ("days", 21, 1, 365, lambda: _("jours")), 86400, False),
    "backup_overdue":   (lambda: _("Sauvegarde en retard"),      lambda: _("Aucune sauvegarde récente (la sauvegarde quotidienne a manqué)."),
                         "server", "warning", None, 86400, False),
    "offsite_failed":   (lambda: _("Copie hors-site en échec"),  lambda: _("La dernière copie de sauvegarde vers le stockage externe a échoué."),
                         "server", "warning", None, 21600, False),
    "syslog_failed":    (lambda: _("Envoi syslog en échec"),     lambda: _("Les journaux n'arrivent plus au serveur syslog depuis plus de 5 minutes."),
                         "server", "warning", None, 21600, False),
    "disk_high":        (lambda: _("Disque presque plein"),      lambda: _("L'espace de stockage des données dépasse le seuil."),
                         "server", "warning", ("percent", 90, 50, 99, lambda: "%"), 21600, False),
    "login_failures":   (lambda: _("Échecs de connexion"),       lambda: _("Beaucoup d'échecs de connexion au portail en 24 h."),
                         "security", "warning", ("count", 10, 1, 1000, lambda: _("échecs / 24 h")), 10800, False),
    "security_updates": (lambda: _("Mises à jour de sécurité en attente"), lambda: _("Des postes du parc ont des mises à jour de sécurité en attente."),
                         "fleet", "warning", ("count", 1, 1, 1000, lambda: _("mises à jour")), 86400, True),
    "devices_offline":  (lambda: _("Postes hors contact"),       lambda: _("Des postes du parc n'ont pas contacté loco récemment."),
                         "fleet", "warning", ("count", 1, 1, 1000, lambda: _("postes")), 21600, True),
    "rollout_paused":   (lambda: _("Déploiement par vagues en pause"), lambda: _("Une vague a échoué : les suivantes attendent une décision."),
                         "fleet", "warning", None, 21600, True),
    "agent_outdated":   (lambda: _("Agents en retard"),          lambda: _("Des postes en contact avec loco gardent un agent plus ancien que le serveur : leur mise à jour n'aboutit pas."),
                         "fleet", "warning", ("hours", 24, 1, 720, lambda: _("heures")), 86400, True),
    "device_disk_high": (lambda: _("Disque d'un poste presque plein"), lambda: _("Un disque d'un poste du parc dépasse le seuil d'occupation."),
                         "fleet", "warning", ("percent", 90, 50, 99, lambda: "%"), 21600, True),
    "device_memory_high": (lambda: _("Mémoire d'un poste saturée"), lambda: _("La mémoire d'un poste dépasse le seuil en moyenne sur 15 minutes."),
                         "fleet", "warning", ("percent", 95, 50, 100, lambda: "%"), 10800, True),
    "device_cpu_high":  (lambda: _("Processeur d'un poste saturé"), lambda: _("Le processeur d'un poste dépasse le seuil en moyenne sur 15 minutes."),
                         "fleet", "warning", ("percent", 95, 50, 100, lambda: "%"), 10800, True),
}
GROUPS = (("server", lambda: _("Serveur")), ("fleet", lambda: _("Parc")), ("security", lambda: _("Sécurité")))


# --------------------------------------------------------------------------- configuration

_seal, _open = sealer(b"loco-alerts-v1")          # secrets scellés avec la clé du serveur


def defaults():
    rules = {}
    for key, spec in RULES.items():
        rules[key] = {"on": True}
        if spec[4]:
            rules[key][spec[4][0]] = spec[4][1]
    return {
        "email": {"enabled": False, "host": "", "port": 587, "security": "starttls", "username": "",
                  "password": "", "sender": "", "recipients": "", "min_severity": "warning"},
        "webhook": {"enabled": False, "url": "", "secret": "", "min_severity": "info"},
        "rules": rules,
    }


def load(conn=None):
    """Configuration effective (secrets déchiffrés), fusionnée avec les valeurs par défaut."""
    cfg = defaults()
    row = (conn or db()).execute("SELECT value FROM settings WHERE key=?", (SETTING,)).fetchone()
    if row:
        try:
            stored = json.loads(row[0])
        except (TypeError, ValueError):
            stored = {}
        for channel in CHANNELS:
            cfg[channel].update({k: v for k, v in (stored.get(channel) or {}).items() if k in cfg[channel]})
            cfg[channel][SECRET_FIELDS[channel]] = _open(cfg[channel][SECRET_FIELDS[channel]])
        for key, rule in (stored.get("rules") or {}).items():
            if key in cfg["rules"] and isinstance(rule, dict):
                cfg["rules"][key].update({k: v for k, v in rule.items() if k in cfg["rules"][key]})
    return cfg


def save(cfg, conn=None):
    stored = json.loads(json.dumps(cfg))         # copie, pour sceller sans toucher l'appelant
    for channel in CHANNELS:
        stored[channel][SECRET_FIELDS[channel]] = _seal(cfg[channel].get(SECRET_FIELDS[channel], ""))
    (conn or db()).execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (SETTING, json.dumps(stored)))


def configured(cfg):
    return any(cfg[c]["enabled"] for c in CHANNELS)


# --------------------------------------------------------------------------- évaluation des règles

def _rule_on(cfg, key):
    return bool(cfg["rules"].get(key, {}).get("on"))


def _threshold(cfg, key):
    field = RULES[key][4][0]
    return cfg["rules"].get(key, {}).get(field, RULES[key][4][1])


def _expected_services():
    from .system import UNITS
    units = [u for u, _label in UNITS]
    if not (config.CONTAINER or config.ALPINE or config.WINDOWS) and os.path.exists("/etc/squid/squid.conf"):
        units.append("squid")
    return units


def every_rule(conn):
    """Réglages avec toutes les règles actives : la vue d'ensemble ne dépend pas du choix des notifications."""
    cfg = load(conn)
    return dict(cfg, rules={key: dict(cfg["rules"].get(key, {}), on=True) for key in RULES})


def evaluate(conn, cfg=None, devices=""):
    """Conditions actuellement en alerte : liste de {key, severity, subject, body}. N'envoie rien.
    devices : filtre SQL du parc visible (« AND id IN (…) ») ; vide : tout le parc."""
    from .util import service_active, disk_usage
    from .system import cert_info, list_backups, _age
    cfg = cfg or load(conn)
    fleet_on = "fleet" not in features.disabled(conn)
    fired = []

    def add(key, body, severity=None):
        fired.append({"key": key, "severity": severity or RULES[key][3],
                      "subject": RULES[key][0](), "body": body})

    if _rule_on(cfg, "service_down"):
        down = [u for u in _expected_services() if not service_active(u)]
        if down:
            add("service_down", _("Services arrêtés : %(list)s.", list=", ".join(down)))

    if _rule_on(cfg, "cert_expiring"):
        # Le certificat du portail, et celui de l'autorité d'entreprise quand il est servi par nom (SNI).
        paths = [os.path.join(config.TLS_DIR, "server.crt")]
        try:
            with open(os.path.join(config.TLS_DIR, "mode"), "rb") as f:
                if f.read().strip() == b"enterprise":
                    paths.append(os.path.join(config.TLS_DIR, "enterprise.crt"))
        except OSError:
            pass
        found = [d for d in ((cert_info(p) or {}).get("end", {}).get("days") for p in paths) if d is not None]
        days = min(found) if found else None
        if days is not None and days <= _threshold(cfg, "cert_expiring"):
            add("cert_expiring", _("Le certificat HTTPS expire dans %(n)s jour.", n=days) if days == 1 else _("Le certificat HTTPS expire dans %(n)s jours.", n=days),
                "critical" if days <= 7 else "warning")

    if _rule_on(cfg, "backup_overdue"):
        backups = list_backups()
        if not backups:
            add("backup_overdue", _("Aucune sauvegarde n'a encore été faite."))
        elif _age(backups[0]["mtime"])["late"]:
            add("backup_overdue", _("La dernière sauvegarde remonte à %(age)s.", age=_age(backups[0]["mtime"])["text"]))

    if _rule_on(cfg, "offsite_failed"):
        from . import offsite
        st = offsite.state(conn)
        if offsite.configured(offsite.load(conn)) and st.get("last_error") and st.get("last_failed", "") > st.get("last_ok", ""):
            add("offsite_failed", _("La dernière copie hors-site a échoué : %(error)s", error=st["last_error"][:200]))

    if _rule_on(cfg, "syslog_failed"):
        from . import logforward
        reason = logforward.failure(conn)
        if reason:
            add("syslog_failed", _("Les journaux n'arrivent plus au serveur syslog : %(error)s", error=reason[:200]))

    if _rule_on(cfg, "disk_high"):
        pct = disk_usage()["pct"]
        if pct >= _threshold(cfg, "disk_high"):
            add("disk_high", _("Le stockage des données est à %(n)s %%.", n=pct), "critical" if pct >= 97 else "warning")

    if _rule_on(cfg, "login_failures"):
        since = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        n = conn.execute("SELECT COUNT(*) FROM audit WHERE at >= ? AND (action LIKE '%echec' OR action LIKE '%bloquee')",
                         (since,)).fetchone()[0]
        if n >= _threshold(cfg, "login_failures"):
            add("login_failures", _("%(n)s échec de connexion au portail en 24 h.", n=n) if n == 1 else _("%(n)s échecs de connexion au portail en 24 h.", n=n))

    if fleet_on and _rule_on(cfg, "security_updates"):
        n = conn.execute("SELECT COALESCE(SUM(security_updates),0) FROM devices WHERE state != 'removed'" + devices).fetchone()[0]
        if n >= _threshold(cfg, "security_updates"):
            add("security_updates", _("%(n)s mise à jour de sécurité en attente sur le parc.", n=n) if n == 1 else _("%(n)s mises à jour de sécurité en attente sur le parc.", n=n))

    if fleet_on and _rule_on(cfg, "devices_offline"):
        from .fleet import ONLINE_SECONDS
        cutoff = (datetime.datetime.now() - datetime.timedelta(seconds=ONLINE_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
        n = conn.execute("SELECT COUNT(*) FROM devices WHERE state != 'removed' AND last_seen != '' AND last_seen < ?" + devices,
                         (cutoff,)).fetchone()[0]
        if n >= _threshold(cfg, "devices_offline"):
            add("devices_offline", n_("%(num)s poste sans contact depuis plus de %(m)s min.", "%(num)s postes sans contact depuis plus de %(m)s min.",
                                     n, m=ONLINE_SECONDS // 60))

    if fleet_on and _rule_on(cfg, "agent_outdated"):
        # Un agent se met à jour seul au premier contact : s'il reste en retard des heures alors que le poste parle
        # à loco, c'est que son installation échoue (voir la fiche du poste). Un poste éteint, lui, ne compte pas.
        from .fleet import ONLINE_SECONDS, version_key
        seen = (datetime.datetime.now() - datetime.timedelta(seconds=ONLINE_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
        late = (datetime.datetime.now() - datetime.timedelta(hours=_threshold(cfg, "agent_outdated"))).strftime("%Y-%m-%d %H:%M:%S")
        behind = [row["hostname"] for row in
                  conn.execute("SELECT hostname, agent_version FROM devices WHERE state != 'removed' AND agent_version != '' "
                               "AND last_seen >= ? AND enrolled_at <= ?" + devices + " ORDER BY hostname", (seen, late)).fetchall()
                  if version_key(row["agent_version"]) < version_key(config.VERSION)]
        if behind:
            add("agent_outdated", n_("%(num)s poste garde un agent plus ancien que loco %(v)s : %(list)s.",
                                     "%(num)s postes gardent un agent plus ancien que loco %(v)s : %(list)s.",
                                     len(behind), v=config.VERSION, list=", ".join(behind[:10])))

    if fleet_on and not devices and _rule_on(cfg, "rollout_paused"):     # la vue d'ensemble filtre elle-même selon le parc du compte
        for row in conn.execute("SELECT title,waves FROM deployments WHERE waves LIKE '%\"paused\"%' AND state='queued' AND cancel_requested=0").fetchall():
            pause = json.loads(row["waves"])["paused"]
            add("rollout_paused", n_("Déploiement « %(title)s » en pause à la vague %(wave)s : %(num)s échec.",
                                     "Déploiement « %(title)s » en pause à la vague %(wave)s : %(num)s échecs.",
                                     pause["failed"], title=row["title"], wave=pause["wave"]))

    device_rules = [k for k in ("device_disk_high", "device_memory_high", "device_cpu_high") if _rule_on(cfg, k)]
    if fleet_on and device_rules:
        from . import monitoring
        averages = monitoring.recent_averages(conn)
        found = {k: [] for k in device_rules}
        for row in conn.execute("SELECT id, hostname, metrics FROM devices WHERE state != 'removed' AND metrics != ''" + devices +
                                " ORDER BY hostname").fetchall():
            m = monitoring.latest(row)
            if not m or m["stale"]:
                continue                                  # poste hors contact : signalé par « Postes hors contact »
            if "device_disk_high" in found:
                for d in m["disks"]:
                    if d["pct"] is not None and d["pct"] >= _threshold(cfg, "device_disk_high"):
                        found["device_disk_high"].append(f"{row['hostname']} ({d['mount']} {d['pct']:.0f} %)")
            avg = averages.get(row["id"])
            if avg and avg["n"] >= 3:                     # au moins 3 relevés : jamais sur un simple pic
                for key, field in (("device_memory_high", "mem"), ("device_cpu_high", "cpu")):
                    if key in found and avg[field] is not None and avg[field] >= _threshold(cfg, key):
                        found[key].append(f"{row['hostname']} ({avg[field]:.0f} %)")
        bodies = {"device_disk_high": lambda v: _("Disques presque pleins : %(list)s.", list=v),
                  "device_memory_high": lambda v: _("Mémoire saturée (moyenne sur 15 min) : %(list)s.", list=v),
                  "device_cpu_high": lambda v: _("Processeur saturé (moyenne sur 15 min) : %(list)s.", list=v)}
        for key, items in found.items():
            if items:
                add(key, bodies[key](", ".join(items[:20]) + (" …" if len(items) > 20 else "")))

    return fired


# --------------------------------------------------------------------------- envoi

def _targets(cfg, severity):
    return [c for c in CHANNELS if cfg[c]["enabled"] and SEVERITY[severity] >= SEVERITY[cfg[c]["min_severity"]]]


def send_email(cfg, subject, body):
    channel = cfg["email"]
    recipients = [r.strip() for r in channel["recipients"].replace(";", ",").split(",") if r.strip()]
    if not channel["host"] or not recipients:
        raise ValueError("serveur SMTP ou destinataires manquants")
    message = EmailMessage()
    message["From"] = channel["sender"] or channel["username"] or "loco@localhost"
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message.set_content(body)
    context = ssl.create_default_context()
    port = int(channel["port"] or (465 if channel["security"] == "tls" else 587))
    if channel["security"] == "tls":
        server = smtplib.SMTP_SSL(channel["host"], port, timeout=20, context=context)
    else:
        server = smtplib.SMTP(channel["host"], port, timeout=20)
    try:
        if channel["security"] == "starttls":
            server.starttls(context=context)
        if channel["username"]:
            server.login(channel["username"], channel["password"])
        server.send_message(message)
    finally:
        server.quit()


def send_webhook(cfg, subject, body, severity):
    channel = cfg["webhook"]
    if not channel["url"]:
        raise ValueError("URL de webhook manquante")
    payload = json.dumps({"source": "loco", "host": config.HOST, "severity": severity,
                          "subject": subject, "text": body,
                          "sent_at": datetime.datetime.now().isoformat(timespec="seconds")}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "loco"}
    if channel["secret"]:
        headers["X-Loco-Signature"] = "sha256=" + hmac.new(channel["secret"].encode(), payload, hashlib.sha256).hexdigest()
    req = urllib.request.Request(channel["url"], data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status >= 300:
            raise ValueError(f"réponse HTTP {resp.status}")


def _deliver(cfg, channel, subject, body, severity):
    if channel == "email":
        send_email(cfg, subject, body)
    else:
        send_webhook(cfg, subject, body, severity)


# --------------------------------------------------------------------------- aiguilleur (fil de fond)

CLAIM_SECONDS = 300             # envoi en cours : l'entrée reste réservée ce temps-là, puis redevient due (arrêt brutal)
MAX_ATTEMPTS = 12


def enqueue(conn):
    """Évalue les règles et met en file les alertes dues (hors délai de répétition). N'envoie rien."""
    cfg = load(conn)
    if not configured(cfg) or "alerts" in features.disabled(conn):
        return False
    now = time.time()
    for alert in evaluate(conn, cfg):
        targets = _targets(cfg, alert["severity"])
        if not targets:
            continue
        row = conn.execute("SELECT last_fired FROM alert_state WHERE key=?", (alert["key"],)).fetchone()
        interval = RULES[alert["key"]][5]
        if row and row[0] and now - float(row[0]) < interval:
            continue
        conn.execute("INSERT INTO alert_state (key, last_fired) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET last_fired=excluded.last_fired", (alert["key"], str(now)))
        conn.execute("INSERT INTO alert_outbox (created, severity, subject, body, channels, next_try) "
                     "VALUES (?, ?, ?, ?, ?, '0')",
                     (datetime.datetime.now().isoformat(timespec="seconds"), alert["severity"],
                      "[loco] " + alert["subject"], alert["body"], json.dumps(targets)))
    return True


def _claim(entry):
    """Réserve une entrée due avant de l'envoyer ; None si elle ne l'est pas (ou plus). Un autre passage ne l'enverra
    pas pendant ce temps, et une réservation laissée par un arrêt brutal expire d'elle-même."""
    now = time.time()
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM alert_outbox WHERE id=?", (entry,)).fetchone()
        if row is None or (row["next_try"] and float(row["next_try"]) > now):
            return None
        conn.execute("UPDATE alert_outbox SET next_try=? WHERE id=?", (str(now + CLAIM_SECONDS), entry))
        return row


def _settle(row, remaining, error):
    """Solde une entrée après l'envoi : retirée si tout est parti (ou après trop d'essais), sinon reprogrammée."""
    with transaction() as conn:
        if not remaining or row["attempts"] + 1 >= MAX_ATTEMPTS:
            conn.execute("DELETE FROM alert_outbox WHERE id=?", (row["id"],))
        else:
            backoff = min(60 * 2 ** row["attempts"], 3600)
            conn.execute("UPDATE alert_outbox SET channels=?, attempts=attempts+1, next_try=?, last_error=? WHERE id=?",
                         (json.dumps(remaining), str(time.time() + backoff), error, row["id"]))


def drain():
    """Envoie ce qui attend dans la file. Le réseau (SMTP, webhook : jusqu'à 20 s par canal) reste hors de toute
    transaction : un serveur de messagerie qui ne répond pas ne doit jamais retenir la base, donc les contacts des agents
    et les actions du portail. Chaque entrée est réservée, envoyée, puis soldée, dans deux transactions courtes."""
    with transaction() as conn:
        cfg = load(conn)
        entries = [r["id"] for r in conn.execute("SELECT id FROM alert_outbox ORDER BY id")]
    for entry in entries:
        row = _claim(entry)
        if row is None:
            continue
        remaining, error = [], ""
        for channel in json.loads(row["channels"]):
            try:
                _deliver(cfg, channel, row["subject"], row["body"], row["severity"])
            except Exception as e:              # réseau, SMTP, DNS… : on retentera
                remaining.append(channel)
                error = f"{channel}: {e}"[:300]
        _settle(row, remaining, error)


def dispatch():
    """Un passage de l'aiguilleur : alertes dues mises en file (validées), puis file envoyée hors transaction."""
    with transaction() as conn:
        ready = enqueue(conn)
    if ready:
        drain()


_started = False


def _tick():
    from .deployments import advance_rollouts
    from .fleet import expire_commands
    with transaction() as conn:
        expire_commands(conn)
        advance_rollouts(conn)
    dispatch()


def start_dispatcher():
    """Lance l'aiguilleur dans un fil de fond (une seule fois par processus ; loco tourne en un seul worker)."""
    global _started
    if _started or config.WINDOWS and os.environ.get("LOCO_NO_ALERTS"):
        return
    _started = True

    def loop():
        time.sleep(15)                          # laisser le serveur finir de démarrer
        from . import ha
        while True:
            try:
                if not ha.skip_background() and lease():   # un seul processus agit ; jamais le serveur de secours
                    _tick()
            except Exception:                    # un fil de fond ne doit jamais faire tomber le serveur
                pass
            time.sleep(60)

    threading.Thread(target=loop, name="loco-alerts", daemon=True).start()


# --------------------------------------------------------------------------- page et routes

def _public(cfg):
    """Configuration pour l'affichage : secrets masqués, jamais renvoyés au navigateur."""
    out = json.loads(json.dumps(cfg))
    for channel in CHANNELS:
        out[channel][SECRET_FIELDS[channel]] = MASK if cfg[channel].get(SECRET_FIELDS[channel]) else ""
    return out


def _rules_view(cfg):
    view = []
    for key, spec in RULES.items():
        rule = {"key": key, "label": spec[0](), "description": spec[1](), "group": spec[2],
                "severity": spec[3], "on": _rule_on(cfg, key), "threshold": None}
        if spec[4]:
            rule["threshold"] = {"field": spec[4][0], "value": _threshold(cfg, key),
                                 "min": spec[4][2], "max": spec[4][3], "unit": spec[4][4]()}
        view.append(rule)
    return view


@app.route("/alerts")
@login_required
def alerts():
    cfg = load()
    groups = [(key, label()) for key, label in GROUPS]
    pending = db().execute("SELECT COUNT(*) FROM alert_outbox").fetchone()[0]
    last_error = db().execute("SELECT last_error FROM alert_outbox WHERE last_error != '' ORDER BY id DESC LIMIT 1").fetchone()
    return render_template("alerts.html", cfg=_public(cfg), rules=_rules_view(cfg), groups=groups,
                           severities=list(SEVERITY), channels=CHANNELS, configured=configured(cfg),
                           pending=pending, last_error=last_error[0] if last_error else "",
                           can_edit=can("alerts.configure"))


def _form_config():
    """Lit le formulaire et renvoie une configuration validée (secrets inchangés si laissés masqués)."""
    cfg = load()
    for channel in CHANNELS:
        section = cfg[channel]
        section["enabled"] = request.form.get(f"{channel}_enabled") == "1"
        sev = request.form.get(f"{channel}_min_severity", "")
        if sev in SEVERITY:
            section["min_severity"] = sev
    email = cfg["email"]
    email["host"] = request.form.get("email_host", "").strip()
    email["port"] = max(1, min(65535, int(request.form.get("email_port") or 587) if request.form.get("email_port", "").isdigit() else 587))
    if request.form.get("email_security") in ("none", "starttls", "tls"):
        email["security"] = request.form["email_security"]
    email["username"] = request.form.get("email_username", "").strip()
    email["sender"] = request.form.get("email_sender", "").strip()
    email["recipients"] = request.form.get("email_recipients", "").strip()
    cfg["webhook"]["url"] = request.form.get("webhook_url", "").strip()
    for channel in CHANNELS:                     # secret : conservé si laissé masqué, effacé si vidé
        field, value = SECRET_FIELDS[channel], request.form.get(f"{channel}_{SECRET_FIELDS[channel]}", "")
        if value != MASK:
            cfg[channel][field] = value
    for key, spec in RULES.items():
        rule = cfg["rules"][key]
        rule["on"] = request.form.get(f"rule_{key}") == "1"
        if spec[4]:
            field, low, high = spec[4][0], spec[4][2], spec[4][3]
            raw = request.form.get(f"rule_{key}_{field}", "")
            if raw.isdigit():
                rule[field] = max(low, min(high, int(raw)))
    return cfg


@app.route("/alerts", methods=["POST"])
@login_required
def alerts_save():
    require("alerts.configure")
    save(_form_config())
    audit("alertes.configuration", _("Alertes et notifications"))
    flash(_("Réglages des alertes enregistrés."), "ok")
    from .util import back
    return back("alerts")


@app.route("/alerts/test", methods=["POST"])
@login_required
def alerts_test():
    require("alerts.configure")
    channel = request.form.get("channel")
    if channel not in CHANNELS:
        abort(400)
    cfg = _form_config()                         # teste les valeurs à l'écran, sans les enregistrer
    subject = _("Test d'alerte loco")
    body = _("Ceci est une notification de test envoyée depuis loco (%(host)s).", host=config.HOST)
    try:
        _deliver(cfg, channel, "[loco] " + subject, body, "info")
        return {"ok": True, "message": _("Message de test envoyé.")}
    except Exception as e:
        return {"ok": False, "message": _("Échec : %(error)s", error=str(e)[:200])}
