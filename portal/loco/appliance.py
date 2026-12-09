"""Mises à jour du serveur (système ; loco sur l'appliance Alpine) et réglages de l'appliance, exécutés par l'agent
root (locoadmin) : le portail dépose les demandes, l'agent les revalide et les applique."""

import datetime
import ipaddress
import os
import re
import socket
import subprocess

from flask import abort, flash, g, render_template, request

from . import app, config
from .i18n import L_, _, locale
from .auth import audit, login_required, require
from .system import _alpine_release
from .util import back

if config.SERVER_UPDATES:
    import locoadmin

ACTION_LABELS = {"check": L_("Vérification des mises à jour"), "update-loco": L_("Mise à jour de loco"),
                 "update-system": L_("Mise à jour du système"), "update-security": L_("Correctifs de sécurité"),
                 "configure": L_("Réglages"), "reboot": L_("Redémarrage"), "set-repo": L_("Source des mises à jour"),
                 "set-https-port": L_("Port de l'interface web"), "set-portal-url": L_("Adresse du portail"), "set-internal-hosts": L_("Noms internes"),
                 "set-time": L_("Heure du serveur"), "install-qemu-agent": L_("Installation de l'agent invité QEMU"),
                 "restore": L_("Restauration d'une sauvegarde"), "set-backup-keep": L_("Conservation des sauvegardes"),
                 "delete-backup": L_("Suppression d'une sauvegarde"), "set-shell": L_("Shell root du serveur"),
                 "renew-cert": L_("Renouvellement du certificat HTTPS"), "import-cert": L_("Import d'un certificat HTTPS"),
                 "remove-imported-cert": L_("Retrait du certificat importé")}


def job_detail(job):
    """Résumé lisible des paramètres d'une opération (au lieu de « clé=valeur »)."""
    p, action = job.get("params") or {}, job.get("action")
    if action == "set-shell":
        return _("activation (effective au redémarrage)") if p.get("enabled") == "1" else _("désactivation")
    if action == "set-backup-keep":
        return _("%(n)s sauvegardes conservées", n=p.get("keep", "?"))
    if action == "set-portal-url":
        return p.get("url") or _("celle des agents")
    if action == "set-internal-hosts":
        return p.get("name", "")
    if action == "set-https-port":
        return _("fermeture de l'ancien port") if p.get("close") else _("nouveau port : %(port)s", port=p.get("port", "?"))
    if action == "set-time":
        ntp = _("NTP %(s)s", s=p.get("ntp_server") or _("serveurs par défaut")) if p.get("ntp") else _("NTP désactivé")
        return " · ".join(x for x in (p.get("timezone", ""), ntp) if x)
    if action in ("restore", "delete-backup"):
        return p.get("archive") or p.get("name") or (_("fichier téléversé") if p.get("upload") else "")
    if action == "set-repo":
        return p.get("repo", "")
    return " ".join(f"{k}={v}" for k, v in p.items())
TAG_LABELS = {"noyau": "noyau", "loco": L_("service loco"), "socle": "socle"}
# Gravité des avis de sécurité (APK, DNF, APT n'emploient pas les mêmes mots) : les plus graves d'abord.
SEVERITY_RANK = {"critical": 0, "important": 1, "high": 1, "moderate": 2, "medium": 2, "low": 3}


def _reboot_text(r):
    """Raison de redémarrage (code renvoyé par l'agent) en toutes lettres, dans la langue de la personne."""
    if isinstance(r, str):  # État conservé avant les messages structurés, jusqu'à la prochaine vérification.
        return r
    code = r.get("code")
    if code == "kernel-modules":
        return _("noyau mis à jour (les modules du noyau en cours ont été remplacés)")
    if code == "kernel-newer":
        return _("noyau %(installed)s installé, %(running)s en cours", installed=r.get("installed", ""), running=r.get("running", ""))
    if code == "requested":
        return _("redémarrage demandé par %(packages)s", packages=r["packages"]) if r.get("packages") \
            else _("redémarrage demandé par une mise à jour")
    if code == "stale-core":
        return _("d'anciennes bibliothèques restent chargées par %(units)s", units=r.get("units", ""))
    return ""


def _error_text(e):
    """Erreur d'état (code renvoyé par l'agent) dans la langue de la personne ; le détail reste tel quel."""
    if isinstance(e, str):
        return e
    if e.get("code") == "loco-release":
        return _("Version publiée de loco introuvable : %(detail)s", detail=e.get("detail", ""))
    if e.get("code") == "system-packages":
        return _("Paquets du système : %(detail)s.", detail=e.get("detail", ""))
    return e.get("detail", "")
SWITCHES = ("HTTP_ENABLED", "WU_ENABLED", "RPM_ENABLED", "FLATPAK_ENABLED")


def _require_appliance():
    if not config.APPLIANCE:
        abort(404)


def _require_agent():
    if not config.SERVER_UPDATES:
        abort(404)


def _agent_restart():
    return "rc-service loco-agent restart" if config.APPLIANCE else "systemctl restart loco-agent"


def _submit(action, params=None):
    running = locoadmin.running_job()
    if running:
        flash(_('Opération en cours : %(get)s. Réessayez à la fin.', get=ACTION_LABELS.get(running['action'], running['action'])), "error")
        return False
    if not locoadmin.agent_running():
        flash(_("L'agent d'administration ne répond pas : sur le serveur, %(_agent_restart)s.", _agent_restart=_agent_restart()), "error")
        return False
    try:
        locoadmin.request(action, params, user=_username())
    except ValueError as e:
        flash(str(e)[:1].upper() + str(e)[1:] + ".", "error")
        return False
    return True


def _username():
    return g.user["username"] if g.get("user") else ""


def _network():
    """État du réseau, en lecture seule (modifié sur la console avec setup-loco)."""
    info = {"hostname": socket.gethostname(), "addresses": [], "gateway": "", "dns": [], "mode": ""}
    try:
        out = subprocess.run(["ip", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, timeout=5).stdout
        info["addresses"] = [f"{f[3]} ({f[1]})" for f in (line.split() for line in out.splitlines()) if len(f) > 3]
        out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
        info["gateway"] = out.split()[2] if out.startswith("default via") else ""
    except (OSError, subprocess.SubprocessError, IndexError):
        pass
    try:
        with open("/etc/resolv.conf") as f:
            info["dns"] = [line.split()[1] for line in f if line.startswith("nameserver") and len(line.split()) > 1]
    except OSError:
        pass
    try:
        with open("/etc/network/interfaces") as f:
            text = f.read()
        info["mode"] = "DHCP" if " dhcp" in text else ("adresse fixe" if " static" in text else "")
    except OSError:
        pass
    return info


def _kernel_short(release):
    """« 6.12.48+deb13-amd64 » -> « 6.12.48+deb13 » (variante d'architecture retirée, version complète en info-bulle)."""
    return re.sub(r"[-.](amd64|arm64|x86_64|aarch64|pve|lts|virt|generic)$", "", release or "")


def _packages(status):
    """Paquets en attente (états antérieurs : seulement des noms), filtrables par l'interface."""
    packages = status.get("packages")
    if not isinstance(packages, list):
        packages = [{"name": n, "current": "", "new": "", "origin": "", "security": False, "severity": "", "tags": []}
                    for n in status.get("system_updates") or []]
    return [p for p in packages if isinstance(p, dict) and p.get("name")]


INSTALL_STEPS = 10                                     # étapes « ==> » de linux/install.sh
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
FRACTION_RE = (re.compile(r"\((\d+)/(\d+)\)"),          # apk : « (12/40) Upgrading … »
               re.compile(r"\s(\d+)/(\d+)\s*$"))         # dnf : « Upgrading : paquet   12/40 »
APT_TOTAL_RE = re.compile(r"(\d+) upgraded, (\d+) newly installed")


# Dernière étape d'une mise à jour inscrite au journal par l'agent root (les mêmes textes que locoadmin.CHECK_STEP).
CHECK_STEP = ("Vérification de ce qui reste à mettre à jour…", "Checking what is left to update…",
              "Comprobando lo que queda por actualizar…")


def job_progress(job, log_text):
    """Avancement d'une opération, lu dans son journal : pourcentage (None : indéterminé), étape et durée.
    Mise à jour de loco : téléchargement, empreinte, puis les étapes de l'installeur ; mises à jour du système :
    paquet n sur N (apk, dnf, ou APT d'après son annonce « N upgraded »)."""
    state, action = job.get("state", ""), job.get("action", "")
    lines = [line for line in ANSI_RE.sub("", log_text or "").splitlines() if line.strip()]
    out = {"pct": None, "step": "", "state": state, "elapsed": None}
    try:
        started = datetime.datetime.strptime(job.get("started") or job.get("queued") or "", "%Y-%m-%d %H:%M:%S")
        out["elapsed"] = max(0, int((datetime.datetime.now() - started).total_seconds()))
    except ValueError:
        pass
    if state == "queued":
        out["step"] = _("En attente de l'agent…")
        return out
    if action == "update-loco":
        steps = [line.split("==>", 1)[1].strip() for line in lines if "==>" in line]
        if any(" est à jour" in line or "is up to date" in line or "está actualizado" in line for line in lines):
            out.update(pct=100, step=_("loco est déjà à jour"))
        elif steps:
            out.update(pct=round(min(97, 22 + 75 * len(steps) / INSTALL_STEPS)), step=steps[-1],
                       index=len(steps), total=max(INSTALL_STEPS, len(steps)))
        elif any(line.split(" ", 1)[-1].startswith("Installation de loco") for line in lines):
            out.update(pct=20, step=_("Installation de la nouvelle version"))
        elif any("SHA-256" in line for line in lines):
            out.update(pct=15, step=_("Empreinte de l'archive vérifiée"))
        elif any(w in line for line in lines for w in ("Téléchargement de", "Downloading", "Descargando")):
            out.update(pct=5, step=_("Téléchargement de la nouvelle version"))
        else:
            out.update(pct=2, step=_("Recherche de la nouvelle version"))
    elif action in ("update-system", "update-security"):
        done = total = 0
        for line in reversed(lines):
            match = next((m for m in (r.search(line) for r in FRACTION_RE) if m), None)
            if match and int(match.group(2)) > 0:
                done, total = int(match.group(1)), int(match.group(2))
                break
        if not total:                                    # APT : annonce du nombre de paquets, puis « Setting up »
            announce = next((APT_TOTAL_RE.search(line) for line in lines if APT_TOTAL_RE.search(line)), None)
            if announce:
                total = int(announce.group(1)) + int(announce.group(2))
                done = min(total, sum(1 for line in lines if "Setting up " in line))
        if total:
            out.update(pct=round(5 + 90 * done / total), step=_("Paquet %(n)s sur %(t)s", n=done, t=total))
        else:
            out["step"] = _("Préparation des paquets")
    if state == "running" and lines and any(m in lines[-1] for m in CHECK_STEP):
        # Installation finie : l'agent relit ce qui reste à mettre à jour avant d'annoncer la fin.
        out.update(pct=max(out["pct"] or 0, 97), step=_("Vérification de ce qui reste à mettre à jour"))
    if state == "success":
        out["pct"] = 100
    elif state == "failed":
        out["step"] = _("Échec : voir le journal")
    if not out["step"]:
        out["step"] = str(ACTION_LABELS.get(action, action))
    return out


_CHANGELOG = {}                 # chemin -> (date de modification, entrées) : un journal par langue
_VERSION_RE = re.compile(r"^##\s+(\S+)\s*(?:[—-]\s*(.+))?$")


_INLINE_RE = re.compile(r"(\*\*.+?\*\*|`[^`]+`)")


def _inline(text):
    """Découpe un texte Markdown en segments normaux, gras (**…**) et code (`…`), rendus échappés par le gabarit."""
    parts = []
    for seg in _INLINE_RE.split(text):
        if not seg:
            continue
        if len(seg) > 4 and seg.startswith("**") and seg.endswith("**"):
            parts.append({"text": seg[2:-2], "b": True})
        elif len(seg) > 2 and seg.startswith("`") and seg.endswith("`"):
            parts.append({"text": seg[1:-1], "b": False, "c": True})
        else:
            parts.append({"text": seg, "b": False})
    return parts


def _vkey(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def parse_changelog(text):
    """CHANGELOG.md -> entrées {version, date, notes} dans l'ordre du fichier (gras et sous-puces repérés)."""
    entries, cur = [], None
    for line in (text or "").splitlines():
        m = _VERSION_RE.match(line)
        if m:
            cur = {"version": m.group(1), "date": (m.group(2) or "").strip(), "notes": []}
            entries.append(cur)
        elif cur is not None:
            stripped = line.lstrip()
            if stripped.startswith("- "):
                cur["notes"].append({"sub": len(line) - len(stripped) >= 2, "parts": _inline(stripped[2:])})
            elif stripped and cur["notes"]:                     # suite d'une puce sur la ligne suivante
                cur["notes"][-1]["parts"].extend(_inline(" " + stripped))
    for e in entries:                       # résumé d'une ligne : la première phrase en gras, sinon le début du texte
        tops = [n for n in e["notes"] if not n["sub"]]
        first = tops[0]["parts"] if tops else []
        e["title"] = (next((p["text"] for p in first if p["b"]), "") or "".join(p["text"] for p in first)).strip()
        e["more"] = max(0, len(tops) - 1)
    return entries


def changelog_path(lang=None):
    """Journal livré dans la langue de la page : CHANGELOG.fr.md, CHANGELOG.es.md, sinon CHANGELOG.md (anglais)."""
    lang = lang or locale()
    if lang != "en":
        translated = config.CHANGELOG_PATH[:-len(".md")] + f".{lang}.md"
        if os.path.exists(translated):
            return translated
    return config.CHANGELOG_PATH


def changelog(limit=40):
    """Journal livré avec la version installée, dans la langue de la page, relu seulement si le fichier change."""
    path = changelog_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    cached = _CHANGELOG.get(path)
    if cached is None or cached[0] != mtime:
        try:
            with open(path, encoding="utf-8") as f:
                cached = _CHANGELOG[path] = (mtime, parse_changelog(f.read())[:limit])
        except OSError:
            return cached[1] if cached else []
    return cached[1]


def timeline(latest, installed):
    """Frise des versions : nouveautés de la version disponible (rapatriées à la vérification) puis journal livré.
    État de chaque entrée : « new » (entre l'installée et la disponible), « current » (installée) ou « old »."""
    top = _vkey(latest.get("version")) if latest else ()
    here, seen, out = _vkey(installed), set(), []
    # Nouveautés de la version disponible : dans la langue de la page si l'agent les a rapportées, sinon en anglais.
    news = (latest.get("changelogs") or {}).get(locale()) or latest.get("changelog") or ""
    for e in parse_changelog(news) + changelog():
        if e["version"] in seen:
            continue
        seen.add(e["version"])
        k = _vkey(e["version"])
        if k > here and not (top and k <= top):
            continue                                            # plus récente que tout ce qui est publié : ignorée
        out.append({**e, "state": "new" if k > here else "current" if k == here else "old"})
    out.sort(key=lambda e: _vkey(e["version"]), reverse=True)
    return out


@app.route("/system/updates")
@login_required
def appliance_updates():
    _require_agent()
    status = locoadmin.read_status()
    latest = status.get("latest") or {}
    jobs = locoadmin.jobs(limit=8)
    selected = request.args.get("operation", "")
    job = next((j for j in jobs if j["id"] == selected), None) or (jobs[0] if jobs else None)
    packages = _packages(status)
    security = [p for p in packages if p.get("security")]
    priority = (sorted(security, key=lambda p: SEVERITY_RANK.get((p.get("severity") or "").lower(), 9))
                if security else [p for p in packages if p.get("tags")])[:3]
    from .fleet import ago_text
    versions = timeline(latest, config.VERSION)
    news = [e for e in versions if e["state"] == "new"]
    published = (latest.get("published") or "").replace("T", " ")
    return render_template(
        "appliance_updates.html", status=status, latest=latest, jobs=jobs, job=job,
        signature=_signature(jobs, status),
        job_log=ANSI_RE.sub("", locoadmin.job_log(job["id"])) if job else "", labels=ACTION_LABELS, tag_labels=TAG_LABELS, job_detail=job_detail,
        update_available=bool(latest) and _vkey(latest["version"]) > _vkey(config.VERSION),
        running=locoadmin.running_job(), agent=locoadmin.agent_running(), agent_restart=_agent_restart(),
        progress=_running_progress(),
        os_label=status.get("os") or (f"Alpine Linux {_alpine_release()}" if config.APPLIANCE else _("Système")),
        reboot_texts=[_reboot_text(r) for r in status.get("reboot_reasons") or []],
        repo=status.get("repo") or locoadmin.DEFAULT_REPO, default_repo=locoadmin.DEFAULT_REPO,
        errors=[_error_text(e) for e in status.get("errors") or []],
        packages=packages, security=security, priority=priority,
        key_count=sum(1 for p in packages if p.get("tags")),
        security_supported=status.get("security_supported", False), kernel_short=_kernel_short,
        checked_ago=ago_text(status["checked"]) if status.get("checked") else "",
        published=published[:16] if re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", published) else "",
        news=news, current_entry=next((e for e in versions if e["state"] == "current"), None),
        older=[e for e in versions if e["state"] == "old"],
    )


def _running_progress():
    job = locoadmin.running_job()
    return {"job": job, **job_progress(job, locoadmin.job_log(job["id"]))} if job else None


@app.route("/system/updates/operation/<job_id>")
@login_required
def appliance_job(job_id):
    _require_agent()
    job = next((j for j in locoadmin.jobs(limit=40) if j["id"] == job_id), None)
    if not job:
        abort(404)
    log = locoadmin.job_log(job_id)
    return {"state": job.get("state", ""), "log": ANSI_RE.sub("", log), "progress": job_progress(job, log)}


def _signature(jobs, status):
    """Dernière opération (et son état) et dernière vérification : la page se recharge quand l'une ou l'autre change —
    une vérification qui se termine (automatique, ou après une mise à jour) montre aussitôt ce qui reste à installer."""
    return (f"{jobs[0]['id']}:{jobs[0]['state']}" if jobs else "") + "|" + str(status.get("checked") or "")


@app.route("/system/operations/state")
@login_required
def appliance_operations_state():
    _require_agent()
    return {"signature": _signature(locoadmin.jobs(limit=1), locoadmin.read_status())}


@app.route("/system/updates", methods=["POST"])
@login_required
def appliance_updates_post():
    _require_agent()
    action = request.form.get("action", "")
    if action not in ("check", "update-system", "update-security", "reboot", "update-loco", "set-repo"):
        abort(400)
    require("system.view" if action == "check" else "system.reboot" if action == "reboot" else "system.update")
    params = {"repo": request.form.get("repo", "").strip()} if action == "set-repo" else None
    if _submit(action, params):
        audit(f"systeme.{action}", ACTION_LABELS[action])
        flash((_('Redémarrage demandé.') if action == "reboot" else (_('Installation des correctifs de sécurité lancée.') if action == "update-security" else _('%(ACTION_LABELS)s lancée.', ACTION_LABELS=ACTION_LABELS[action]))), "ok")
    return back("appliance_updates")


NETWORK_KEYS = ("ALLOW", "ADMIN_ALLOW")       # « Qui peut joindre loco » : tous les réseaux, ou ceux choisis


@app.route("/system/configuration")
@login_required
def appliance_settings():
    _require_appliance()
    from .util import read_stats
    conf = locoadmin.read_conf()
    everywhere = {k: locoadmin.covers_all(conf.get(k, "")) for k in NETWORK_KEYS}
    return render_template("appliance_settings.html", conf=conf, settings=locoadmin.SETTINGS, switches=SWITCHES,
                           network=_network(), running=locoadmin.running_job(), agent=locoadmin.agent_running(),
                           client_ip=request.remote_addr or "", stats=read_stats(), everywhere=everywhere)


@app.route("/system/configuration", methods=["POST"])
@login_required
def appliance_settings_post():
    _require_appliance()
    changes = {}
    for key in locoadmin.SETTINGS:
        if key in SWITCHES:
            changes[key] = "1" if request.form.get(key) == "1" else "0"
        elif key in NETWORK_KEYS and request.form.get(key + "_MODE") == "any":
            changes[key] = "any"                    # « Tous les réseaux » : plus aucune restriction d'adresse
        elif key in request.form:
            changes[key] = request.form.get(key, "")
    try:
        clean = locoadmin.validate(changes)
    except ValueError as e:
        flash(str(e) + ".", "error")
        return back("appliance_settings")
    if not clean:
        flash(_('Aucun changement.'), "ok")
        return back("appliance_settings")
    # Ne pas se couper soi-même l'accès à l'interface.
    if "ADMIN_ALLOW" in clean and not _allowed(request.remote_addr, clean["ADMIN_ALLOW"]):
        flash(_("Les réseaux de l'interface doivent inclure votre adresse (%(remote_addr)s).", remote_addr=request.remote_addr), "error")
        return back("appliance_settings")
    if _submit("configure", clean):
        audit("systeme.configuration", ", ".join(f"{k}={v}" for k, v in clean.items()))
        flash(_("Réglages en cours d'application : les services redémarrent quelques secondes."), "ok")
        return back("appliance_updates")
    return back("appliance_settings")


def _allowed(ip, networks):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    addr = getattr(addr, "ipv4_mapped", None) or addr
    if addr.is_loopback:
        return True
    return any(addr in ipaddress.ip_network(n, strict=False) for n in networks.split())

