"""Mises à jour bloquées : loco ne les installe plus, quel que soit le chemin (fiche du poste, tout le parc, vagues,
planifications, assistants IA).

Un blocage désigne un paquet (Linux) ou un KB ou un titre (Windows), avec « * » comme joker, sur tout le parc, un
groupe de machines ou un seul poste (2.225.0 : « Ignorer ici » d'un logiciel bloqué, comme un « winget pin »). Le serveur retire ces mises à jour de ses comptes et de ce qu'il demande ; l'agent les écarte aussi
de son côté, car son inventaire a pu changer : Debian et Ubuntu les retiennent (apt-mark hold), Windows les masque, DNF
les exclut à chaque mise à jour. Flatpak et logiciels du catalogue de loco ne sont pas concernés ; sous Windows, les
logiciels mis à jour par winget le sont, par leur nom ou leur identifiant winget."""
import functools
import re

from flask import flash, g, redirect, render_template, request, url_for

from . import app, fleet, scope
from .auth import audit, login_required
from .db import db
from .i18n import _

AGENT_VERSION = (2, 137)        # agents qui respectent les blocages
FAMILIES = ("linux", "windows")
MAX_RULES = 500
LINUX_RE = re.compile(r"[A-Za-z0-9*][A-Za-z0-9+._:*-]{0,127}")
KB_RE = re.compile(r"(?:KB)?([0-9]{6,8})", re.I)


def family_of(dev):
    return "windows" if dev["os_family"] == "windows" else "linux"


def clean_pattern(family, raw):
    """Motif vérifié (KB normalisé) ; ValueError avec le message à afficher."""
    pattern = str(raw or "").strip()
    if family == "windows":
        kb = KB_RE.fullmatch(pattern)
        if kb:
            pattern = "KB" + kb.group(1)
        elif not pattern or len(pattern) > 200 or not pattern.isprintable():
            raise ValueError(_("Indiquez un numéro KB ou le titre de la mise à jour."))
    elif not LINUX_RE.fullmatch(pattern):
        raise ValueError(_("Nom de paquet invalide : lettres, chiffres, « + . _ : - » et le joker « * »."))
    if len(pattern.replace("*", "")) < 3:
        raise ValueError(_("Motif trop large : gardez au moins trois caractères en plus du joker."))
    return pattern


@functools.lru_cache(maxsize=1024)
def _regex(family, pattern):
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")), re.I if family == "windows" else 0)


def _hit(family, pattern, update):
    regex, name = _regex(family, pattern), str(update.get("name") or "")
    if family == "windows":
        return any(regex.fullmatch(text) for text in [name, *str(update.get("version") or "").split()])
    return bool(regex.fullmatch(name) or regex.fullmatch(name.split(":")[0]))


def rule_of(found, family, update):
    """Premier blocage qui vise cette mise à jour, ou None."""
    return next((rule for rule in found if _hit(family, rule["pattern"], update)), None)


def rules(conn):
    return conn.execute("SELECT * FROM update_blocks ORDER BY id").fetchall()


def _applicable(all_rules, family, groups, device_id=None):
    return [r for r in all_rules if r["family"] == family and (r["group_id"] is None or r["group_id"] in groups)
            and (r["device_id"] is None or r["device_id"] == device_id)]


def for_device(conn, dev):
    """Blocages qui concernent ce poste : ceux du parc, de ses groupes et les siens."""
    all_rules = rules(conn)
    groups = set()
    if any(r["group_id"] for r in all_rules):
        groups = {r[0] for r in conn.execute("SELECT group_id FROM device_group_members WHERE device_id=?", (dev["id"],))}
    return _applicable(all_rules, family_of(dev), groups, dev["id"])


def _counts(found, family, inv):
    """(à installer, dont sécurité, bloquées) d'un inventaire : ce qui est bloqué ne compte plus comme en attente, ni ce
    qui est déjà installé et n'attend que le redémarrage (Windows) — le poste demande alors un redémarrage, pas une mise
    à jour."""
    updates = [u for u in inv.get("updates") or [] if isinstance(u, dict) and not u.get("pending_reboot")]
    open_updates = [u for u in updates if not rule_of(found, family, u)]
    flatpak = inv.get("flatpak") if isinstance(inv.get("flatpak"), int) else 0
    return len(open_updates) + flatpak, sum(bool(u.get("security")) for u in open_updates), len(updates) - len(open_updates)


def counts(conn, dev, inv):
    return _counts(for_device(conn, dev), family_of(dev), inv)


def software_rule(found, family, item):
    """Blocage qui vise un logiciel hors catalogue (Windows), par son nom ou son identifiant winget."""
    return rule_of(found, family, {"name": item.get("name")}) or rule_of(found, family, {"name": item.get("id")})


def _software_counts(found, family, inv):
    """(logiciels à mettre à jour, logiciels bloqués) d'un inventaire Windows."""
    items = [s for s in inv.get("software") or [] if isinstance(s, dict)]
    open_items = [s for s in items if not software_rule(found, family, s)]
    return len(open_items), len(items) - len(open_items)


def software_counts(conn, dev, inv):
    return _software_counts(for_device(conn, dev), family_of(dev), inv)


def annotate_software(conn, dev, items):
    found, family = for_device(conn, dev), family_of(dev)
    out = []
    for item in items:
        rule = software_rule(found, family, item) if isinstance(item, dict) else None
        out.append(dict(item, blocked={"id": rule["id"], "pattern": rule["pattern"], "reason": rule["reason"]}) if rule else item)
    return out


def annotate(conn, dev, updates):
    """Mises à jour d'un inventaire, avec « blocked » (le blocage) pour celles qui sont bloquées."""
    found, family = for_device(conn, dev), family_of(dev)
    out = []
    for update in updates:
        rule = rule_of(found, family, update) if isinstance(update, dict) else None
        out.append(dict(update, blocked={"id": rule["id"], "pattern": rule["pattern"], "reason": rule["reason"]}) if rule else update)
    return out


def recount(conn):
    """Après un changement de blocages ou de groupes : ce que chaque poste a d'effectivement à installer."""
    all_rules, members = rules(conn), {}
    for device_id, group_id in conn.execute("SELECT device_id, group_id FROM device_group_members"):
        members.setdefault(device_id, set()).add(group_id)
    for dev in conn.execute("SELECT id, os_family, inventory FROM devices WHERE state != 'removed'").fetchall():
        family = family_of(dev)
        found, inv = _applicable(all_rules, family, members.get(dev["id"], set()), dev["id"]), fleet.inventory(dev)
        total, security, blocked = _counts(found, family, inv)
        soft, soft_blocked = _software_counts(found, family, inv)
        conn.execute("UPDATE devices SET updates=?, security_updates=?, blocked_updates=?, software_updates=? WHERE id=?",
                     (total, security, blocked + soft_blocked, soft, dev["id"]))


def recount_grouped(conn):
    """Après un changement de membres d'un groupe : utile seulement si un blocage vise un groupe."""
    if conn.execute("SELECT 1 FROM update_blocks WHERE group_id IS NOT NULL LIMIT 1").fetchone():
        recount(conn)


def patterns_for(conn, dev):
    return [r["pattern"] for r in for_device(conn, dev)]


def trim(conn, dev, only):
    """Sélection d'une commande sans ce qui a été bloqué depuis qu'elle est en attente."""
    found, family = for_device(conn, dev), family_of(dev)
    if not found:
        return only
    if family == "windows":
        inv = fleet.inventory(dev)
        barred = {u.get("id") for u in inv.get("updates") or [] if rule_of(found, family, u)}
        barred_software = {s.get("id") for s in inv.get("software") or [] if isinstance(s, dict) and software_rule(found, family, s)}
        kept = dict(only, updates=[i for i in only.get("updates") or [] if i not in barred])
        if "software" in only:
            kept["software"] = [i for i in only["software"] if i not in barred_software]
        return kept
    return dict(only, packages=[n for n in only.get("packages") or [] if not rule_of(found, family, {"name": n})])


@app.route("/fleet/blocks")
@login_required
def update_blocks():
    conn = db()
    all_rules = rules(conn)
    group_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM device_groups")}
    members = {}
    for device_id, group_id in conn.execute("SELECT device_id, group_id FROM device_group_members"):
        members.setdefault(group_id, set()).add(device_id)
    devices = [(d, fleet.inventory(d)) for d in conn.execute("SELECT id, hostname, os_family, inventory FROM devices "
                                                             "WHERE state != 'removed'" + scope.sql()).fetchall()]
    host_names = {d["id"]: d["hostname"] for d, _inv in devices}
    rows = []
    for rule in all_rules:
        if rule["device_id"] is not None and rule["device_id"] not in host_names:
            continue                            # poste hors du parc de ce profil : son blocage ne le regarde pas
        hit, security = [], False
        for dev, inv in devices:
            if (family_of(dev) != rule["family"] or (rule["group_id"] is not None and dev["id"] not in members.get(rule["group_id"], ()))
                    or (rule["device_id"] is not None and dev["id"] != rule["device_id"])):
                continue
            matched = [u for u in inv.get("updates") or [] if isinstance(u, dict) and _hit(rule["family"], rule["pattern"], u)]
            matched += [s for s in inv.get("software") or [] if isinstance(s, dict) and software_rule([rule], rule["family"], s)]
            if matched:
                hit.append(dev["hostname"])
                security = security or any(u.get("security") for u in matched)
        where = (_("Poste %(name)s", name=host_names[rule["device_id"]]) if rule["device_id"] is not None
                 else group_names.get(rule["group_id"], ""))
        rows.append({"rule": rule, "where": where, "hosts": sorted(hit), "security": security})
    family = request.args.get("family") if request.args.get("family") in FAMILIES else "linux"
    device = None
    if request.args.get("device", "").isdigit():
        found = conn.execute("SELECT id, hostname, label FROM devices WHERE id=? AND state != 'removed'" + scope.sql(),
                             (int(request.args["device"]),)).fetchone()
        device = found
    return render_template("update_blocks.html", rows=rows, groups=group_names, family=family, pattern=request.args.get("pattern", "")[:200],
                           device=device)


@app.route("/fleet/blocks", methods=["POST"])
@login_required
def update_block_add():
    conn, form = db(), request.form
    family = form.get("family")
    group_id = device = None
    try:
        if family not in FAMILIES:
            raise ValueError(_("Choisissez le système concerné."))
        pattern = clean_pattern(family, form.get("pattern"))
        where = form.get("device") or form.get("group") or ""
        if where.startswith("device:") or form.get("device"):
            # Un seul poste (« Ignorer ici » depuis sa fiche, ou « Ce poste » dans la liste) : du parc de ce profil.
            ident = where.split(":", 1)[-1]
            device = conn.execute("SELECT id, hostname, os_family FROM devices WHERE id=? AND state != 'removed'" + scope.sql(),
                                  (int(ident) if ident.isdigit() else -1,)).fetchone()
            if device is None:
                raise ValueError(_("Ce poste n'existe plus."))
            if family_of(device) != family:
                raise ValueError(_("Ce poste n'est pas sous ce système."))
        elif where:
            row = conn.execute("SELECT id FROM device_groups WHERE id=?", (where,)).fetchone()
            if row is None:
                raise ValueError(_("Ce groupe n'existe plus."))
            group_id = row["id"]
        if conn.execute("SELECT COUNT(*) FROM update_blocks").fetchone()[0] >= MAX_RULES:
            raise ValueError(_("Trop de blocages : levez-en d'abord."))
        if conn.execute("SELECT 1 FROM update_blocks WHERE family=? AND pattern=? AND COALESCE(group_id, 0)=? AND COALESCE(device_id, 0)=?",
                        (family, pattern, group_id or 0, device["id"] if device else 0)).fetchone():
            raise ValueError(_("Cette mise à jour est déjà bloquée ici."))
    except ValueError as e:
        flash(str(e), "error")
        if form.get("return_device", "").isdigit():
            return redirect(url_for("fleet_device", dev_id=int(form["return_device"]), _anchor="maj"))
        return redirect(url_for("update_blocks", family=family if family in FAMILIES else "linux", pattern=form.get("pattern", "")[:200]))
    reason = " ".join(form.get("reason", "").split())[:300]
    conn.execute("INSERT INTO update_blocks (family, pattern, reason, group_id, device_id, created_at, created_by) VALUES (?,?,?,?,?,?,?)",
                 (family, pattern, reason, group_id, device["id"] if device else None, fleet._now(), g.user["username"]))
    recount(conn)
    place = f", poste {device['hostname']}" if device else (f", groupe {group_id}" if group_id else "")
    audit("parc.blocage", f"{family} : {pattern}{place}{f' ({reason})' if reason else ''}", commit=False)
    conn.commit()
    if device:
        flash(_("« %(pattern)s » est ignorée sur %(name)s : loco ne l'y installe plus et elle ne compte plus dans sa pastille. "
                "Levez le blocage dans Mon parc › Blocages pour la reprendre.", pattern=pattern, name=device["hostname"]), "ok")
    else:
        flash(_("« %(pattern)s » est bloquée : loco ne l'installe plus. Les agents appliquent le blocage à leur prochain contact (moins de %(v)s min).",
                pattern=pattern, v=fleet.CHECKIN // 60), "ok")
    if form.get("return_device", "").isdigit():
        return redirect(url_for("fleet_device", dev_id=int(form["return_device"]), _anchor="maj"))
    return redirect(url_for("update_blocks"))


@app.route("/fleet/blocks/<int:rule_id>/remove", methods=["POST"])
@login_required
def update_block_remove(rule_id):
    conn = db()
    rule = conn.execute("SELECT * FROM update_blocks WHERE id=?", (rule_id,)).fetchone()
    if rule is None:
        flash(_("Ce blocage n'existe plus."), "error")
        return redirect(url_for("update_blocks"))
    conn.execute("DELETE FROM update_blocks WHERE id=?", (rule_id,))
    recount(conn)
    audit("parc.deblocage", f"{rule['family']} : {rule['pattern']}", commit=False)
    conn.commit()
    flash(_("« %(pattern)s » n'est plus bloquée : elle peut de nouveau s'installer.", pattern=rule["pattern"]), "ok")
    return redirect(url_for("update_blocks"))


def group_blocks(conn, group_id):
    """Nombre de blocages portés par un groupe : le supprimer les lèverait sans qu'on l'ait demandé."""
    return conn.execute("SELECT COUNT(*) FROM update_blocks WHERE group_id=?", (group_id,)).fetchone()[0]

