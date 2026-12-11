"""Parc de postes : inscription de l'agent, identité indépendante de l'IP, voyants, actions, catalogue winget."""

import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_portal as fixture
from loco import config, fleet, winget
from loco.db import transaction

ROOT = Path(__file__).resolve().parents[1]

WINDOWS = {"hostname": "pc-compta", "agent_version": config.VERSION, "addresses": ["192.168.43.50"],
           "os": {"family": "windows", "name": "Windows 11 Professionnel (10.0.26100)"}}
LINUX = {"hostname": "srv-web", "agent_version": config.VERSION, "addresses": ["192.168.43.60"],
         "os": {"family": "debian", "name": "Debian GNU/Linux 13 (trixie)"}}


class Agent:
    """Agent simulé : appels JSON de loco-client, depuis une adresse IP choisie."""

    def __init__(self, ident, ip, uid=None):
        self.c = fixture.loco.app.test_client()
        self.ident, self.ip = dict(ident), ip
        self.uid = uid or ("%032x" % abs(hash((ident["hostname"], ip))))[:32]
        self.token = None

    def post(self, path, data, token=None):
        headers = {"X-Forwarded-For": self.ip}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.c.post(path, json=data, headers=headers)

    def proof(self, key, uid=None):
        """Preuve calculée comme le fait l'agent : HMAC de l'empreinte de son jeton sur l'identifiant et la clé."""
        secret = (self.token or "").partition(".")[2]
        return hmac.new(hashlib.sha256(secret.encode()).hexdigest().encode(),
                        f"loco-enroll-v1\n{uid or self.uid}\n{key}".encode(), hashlib.sha256).hexdigest()

    def enroll(self, key=None, **extra):
        """Comme l'agent : une réinscription prouve qu'il détient le jeton du poste, et l'identité retenue par le serveur
        est gardée. extra : champs imposés (proof=… pour une preuve fabriquée)."""
        key = key or self.key()
        data = dict(self.ident, uid=self.uid, key=key)
        if (self.token or "").partition(".")[2]:
            data["proof"] = self.proof(key)
        data.update(extra)
        r = self.post("/agent/api/enroll", data)
        if r.status_code == 200:
            self.token = r.get_json()["token"]
            self.uid = r.get_json().get("uid", self.uid)
        return r

    def checkin(self, inventory=None):
        data = dict(self.ident)
        if inventory is not None:
            data["inventory"] = inventory
        return self.post("/agent/api/checkin", data, self.token)

    def result(self, cmd_id, state, output="", inventory=None):
        data = {"id": cmd_id, "state": state, "output": output, "exit_code": 0 if state == "success" else 1}
        if inventory is not None:
            data["inventory"] = inventory
        return self.post("/agent/api/result", data, self.token)

    @staticmethod
    def key():
        with fixture.loco.app.test_request_context():
            key = fleet.enroll_key()
        return key


def device(uid):
    with transaction() as conn:
        return conn.execute("SELECT * FROM devices WHERE uid=?", (uid,)).fetchone()


def status_of(uid):
    with fixture.loco.app.test_request_context():
        from loco.db import db
        return fleet.status(db().execute("SELECT * FROM devices WHERE uid=?", (uid,)).fetchone())


def fleet_status(dev):
    with fixture.loco.app.test_request_context("/", headers={"Accept-Language": "fr"}):
        return fleet.status(dev)


class FleetTest(unittest.TestCase):
    def setUp(self):
        with transaction() as conn:
            conn.execute("DELETE FROM devices")
            conn.execute("DELETE FROM win_apps")
            conn.execute("DELETE FROM settings WHERE key='fleet_red_threshold'")
        fixture.reset_failures()
        self.admin = fixture.Browser()
        self.admin.login("admin", fixture.ADMIN_PW)


class TestRepositoryWarning(FleetTest):
    """Un dépôt en panne parmi d'autres ne change pas le voyant ; aucun dépôt lisible, si."""

    def machine(self, **inventory):
        agent = Agent(LINUX, "192.168.43.95")
        agent.enroll()
        agent.checkin(dict({"updates": []}, **inventory))
        return device(agent.uid)

    def test_the_details_tab_shows_the_hardware_configuration(self):
        dev = self.machine(system={"cpu": "Test CPU", "cores": 4, "memory": 8589934592, "kernel": "6.1", "virtualization": "kvm"}, hardware={
            "vendor": "ACME", "model": "Box 3000", "serial": "SN123",
            "bios": {"vendor": "ACME", "version": "1.2", "date": "2026-01-01"},
            "board": {"vendor": "ACME", "name": "MB1"},
            "cpu": {"model": "Test CPU", "sockets": 1, "threads": 8},
            "memory_modules": [{"size": "8 GB", "type": "DDR4", "speed": "3200 MT/s", "vendor": "Kingston", "part": "KX1", "slot": "DIMM0"}],
            "disks": [{"name": "sda", "model": "SSD 500G", "size": 500107862016, "ssd": True}]})
        html = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        # Enrichit la section « Caractéristiques » existante (onglet Détails), pas d'onglet séparé.
        for text in ("Caractéristiques", "Box 3000", "SN123", "MB1", "1.2", "8 fils", "DIMM0", "DDR4", "SSD 500G"):
            self.assertIn(text, html, text)
        self.assertNotIn('data-tab="materiel"', html)

    def test_windows_machines_get_the_same_details(self):
        """L'agent Windows (2.191.0 et plus) remonte aussi caractéristiques et matériel ; cœurs physiques et processeurs
        logiques distingués, type de disque inconnu dit « — » et non « disque mécanique »."""
        agent = Agent(WINDOWS, "192.168.43.96")
        agent.enroll()
        agent.checkin({"updates": [], "apps": [], "system": {
            "kernel": "10.0.26300.9974", "arch": "x86_64", "cpu": "Intel(R) Core(TM) i7-14700KF", "cores": 28,
            "memory": 34104127488, "memory_available": 15529037824, "disk": 3992436166656, "disk_free": 1321805160448,
            "boot": 1795249586, "virtualization": "none"}, "hardware": {
            "vendor": "ASUS", "model": "", "serial": "", "bios": {"vendor": "American Megatrends Inc.", "version": "1836", "date": "04/16/2026"},
            "board": {"vendor": "ASUSTeK COMPUTER INC.", "name": "TUF GAMING B760M-PLUS D4"},
            "cpu": {"model": "Intel(R) Core(TM) i7-14700KF", "sockets": 1, "cores": 20, "threads": 28},
            "memory_modules": [{"size": "16 GB", "type": "DDR4", "speed": "2933 MT/s", "vendor": "Corsair", "part": "CMW32GX4M2E3200C16",
                                "slot": "Controller0-ChannelA-DIMM0"}],
            "disks": [{"name": "PhysicalDrive0", "model": "NVMe Samsung SSD 990 PRO 4TB", "size": 4000787030016, "ssd": True},
                      {"name": "PhysicalDrive1", "model": "QEMU HARDDISK", "size": 161061273600, "ssd": None}],
            "gpus": [{"name": "NVIDIA GeForce RTX 4080", "vram": 17171480576, "driver": "32.0.16.2124"}]}})
        dev = device(agent.uid)
        html = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        for text in ("Caractéristiques", "TUF GAMING B760M-PLUS D4", "American Megatrends Inc. 1836", "— 20 cœurs", "28 fils",
                     "CMW32GX4M2E3200C16", "NVMe Samsung SSD 990 PRO 4TB", "Version de Windows", "10.0.26300.9974", "Disque système",
                     "Carte graphique", "NVIDIA GeForce RTX 4080", "pilote 621.24"):            # numérotation NVIDIA
            self.assertIn(text, html, text)
        self.assertNotIn("Noyau", html)
        disks = html[html.index("PhysicalDrive0"):html.index("PhysicalDrive1") + 400]
        self.assertIn('data-label="Type">SSD</td>', disks)
        self.assertIn('data-label="Type">—</td>', disks)                      # type inconnu : ni SSD ni « mécanique »
        self.assertNotIn("disque mécanique", disks)

    def test_one_repository_down_keeps_the_light_and_is_shown_on_the_card(self):
        dev = self.machine(warning="Dépôt injoignable, ses mises à jour ne sont pas comptées : http://ppa.example.org noble")
        color, reason = fleet_status(dev)
        self.assertEqual(color, "green")
        self.assertIn("Dépôt injoignable", reason)
        page = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        self.assertIn('<p class="note warn">Dépôt injoignable', page)

    def test_no_repository_readable_makes_the_state_unknown_with_its_cause(self):
        dev = self.machine(error="apt-get update : Aucun dépôt joignable : Could not connect to 192.168.42.226:3142")
        color, reason = fleet_status(dev)
        self.assertEqual(color, "grey")
        self.assertIn("192.168.42.226:3142", reason)
        page = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        self.assertIn('<p class="note err">apt-get update : Aucun dépôt joignable', page)

    def test_warning_is_cleared_by_the_next_inventory(self):
        agent = Agent(LINUX, "192.168.43.96")
        agent.enroll()
        agent.checkin({"updates": [], "warning": "Dépôt injoignable"})
        agent.checkin({"updates": []})
        self.assertEqual(fleet_status(device(agent.uid))[1], "à jour")

    def test_old_agents_without_the_field_are_unchanged(self):
        self.assertEqual(fleet_status(self.machine())[0], "green")


class TestEnrollment(FleetTest):
    def test_wrong_key_is_refused(self):
        a = Agent(WINDOWS, "192.168.43.50")
        self.assertEqual(a.enroll(key="mauvaise-cle").status_code, 403)
        self.assertIsNone(device(a.uid))

    def test_device_keeps_its_identity_when_its_address_changes(self):
        a = Agent(WINDOWS, "192.168.43.50")
        self.assertEqual(a.enroll().status_code, 200)
        self.assertEqual(device(a.uid)["ip"], "192.168.43.50")
        a.ip = "10.20.0.7"                      # nouveau bail DHCP, autre réseau
        r = a.checkin()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["interval"], fleet.CHECKIN)
        self.assertEqual(device(a.uid)["ip"], "10.20.0.7")
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 1)

    def test_tokens_are_checked_and_stored_hashed(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        self.assertNotIn(a.token.split(".", 1)[1], device(a.uid)["token_hash"])
        good = a.token
        a.token = good[:-2] + "xx"
        self.assertEqual(a.checkin().status_code, 401)
        a.token = "0" * 32 + "." + good.split(".", 1)[1]
        self.assertEqual(a.checkin().status_code, 401)
        a.token = None
        self.assertEqual(a.checkin().status_code, 401)

    def test_reinstalling_the_agent_keeps_the_device_and_rotates_the_token(self):
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        old = a.token
        a.enroll()
        self.assertNotEqual(old, a.token)
        b = Agent(WINDOWS, "192.168.43.50", uid=a.uid)
        b.token = old
        self.assertEqual(b.checkin().status_code, 401)
        self.assertEqual(a.checkin().status_code, 200)

    def test_the_enrollment_key_alone_never_takes_over_a_device(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        original = device(a.uid)
        intruder = Agent(dict(LINUX, hostname="intrus"), "10.9.9.9", uid=a.uid)     # même identifiant, clé valide, pas le jeton
        r = intruder.enroll()
        self.assertEqual(r.status_code, 200)
        fresh = r.get_json()["uid"]
        self.assertNotEqual(fresh, a.uid)                                           # identité neuve, pas celle du poste
        self.assertRegex(fresh, r"^[0-9a-f]{32}$")
        self.assertTrue(intruder.token.startswith(fresh + "."))
        self.assertEqual(a.checkin().status_code, 200)                              # le poste garde son jeton…
        kept = device(a.uid)
        self.assertEqual((kept["id"], kept["hostname"], kept["ip"], kept["token_hash"]),
                         (original["id"], "srv-web", "192.168.43.60", original["token_hash"]))      # … et sa fiche
        self.assertEqual(intruder.checkin().status_code, 200)
        self.assertEqual((device(fresh)["hostname"], device(fresh)["ip"]), ("intrus", "10.9.9.9"))
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 2)
            detail = conn.execute("SELECT detail FROM audit WHERE action='parc.inscription' ORDER BY id DESC").fetchone()[0]
        self.assertIn("identifiant de srv-web présenté sans son jeton", detail)

    def test_only_the_token_of_the_device_proves_it_is_the_device(self):
        a, b = Agent(LINUX, "192.168.43.60"), Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        b.enroll()
        key = Agent.key()
        b_as_a = Agent(WINDOWS, "192.168.43.50", uid=a.uid)
        b_as_a.token = b.token                                                      # un autre poste, avec son propre jeton
        for forged in ("", "0" * 64, 1234, None, ["x"], b_as_a.proof(key), a.proof("une-autre-cle"),
                       a.proof(key, uid=b.uid), a.token.partition(".")[2], a.proof(key).upper() + " "):
            intruder = Agent(dict(LINUX, hostname="intrus"), "10.9.9.9", uid=a.uid)
            r = intruder.enroll(proof=forged)
            self.assertEqual(r.status_code, 200, forged)
            self.assertNotEqual(r.get_json()["uid"], a.uid, forged)
        self.assertEqual(a.checkin().status_code, 200)
        self.assertEqual(b.checkin().status_code, 200)

    def test_a_proof_is_worth_nothing_once_it_has_been_used(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        seen = a.proof(Agent.key())                                                 # preuve vue passer (journal, écoute…)
        self.assertEqual(a.enroll().status_code, 200)                               # la réinscription qu'elle a servie
        dev = device(a.uid)
        replay = Agent(dict(LINUX, hostname="intrus"), "10.9.9.9", uid=a.uid)
        r = replay.enroll(proof=seen)
        self.assertNotEqual(r.get_json()["uid"], a.uid)                             # le jeton a changé : preuve périmée
        self.assertEqual((device(a.uid)["id"], device(a.uid)["token_hash"]), (dev["id"], dev["token_hash"]))
        self.assertEqual(a.checkin().status_code, 200)

    def test_a_removed_device_never_gets_its_record_back(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        old, removed = a.token, device(a.uid)
        with transaction() as conn:
            group = conn.execute("INSERT INTO device_groups (name, updated_at) VALUES ('Atelier', '')").lastrowid
            conn.execute("INSERT INTO device_group_members VALUES (?,?)", (group, removed["id"]))
            conn.execute("UPDATE devices SET state='removed', token_hash='' WHERE id=?", (removed["id"],))   # agent retiré
        self.addCleanup(lambda: self.forget_group(group))
        back = Agent(LINUX, "192.168.43.60", uid=removed["uid"])
        back.token = old                                                            # disque restauré : ancien jeton
        r = back.enroll()
        self.assertEqual(r.status_code, 200)
        self.assertNotEqual(back.uid, removed["uid"])
        self.assertEqual(device(removed["uid"])["state"], "removed")                # l'ancienne fiche reste retirée
        with transaction() as conn:
            members = [r[0] for r in conn.execute("SELECT device_id FROM device_group_members WHERE group_id=?", (group,))]
        self.assertEqual(members, [removed["id"]])                                  # ses groupes ne sont pas hérités

    @staticmethod
    def forget_group(group):
        with transaction() as conn:
            conn.execute("DELETE FROM device_groups WHERE id=?", (group,))
            conn.execute("DELETE FROM device_group_members WHERE group_id=?", (group,))

    def test_the_agent_itself_cancels_its_pending_removal_by_reenrolling(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        dev = device(a.uid)
        self.admin.post(f"/fleet/{dev['id']}/action", {"action": "uninstall"}, page=f"/fleet/{dev['id']}")
        self.assertEqual(device(a.uid)["state"], "removing")
        self.assertEqual(a.enroll().status_code, 200)                               # réinstallé : il présente son jeton
        self.assertEqual((device(a.uid)["id"], device(a.uid)["state"]), (dev["id"], "active"))
        self.assertEqual(a.checkin().get_json()["commands"], [])                    # le retrait est annulé

    def test_rotating_the_key_keeps_enrolled_devices(self):
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        old_key = Agent.key()
        self.admin.post("/fleet/key", page="/fleet")
        self.assertNotEqual(Agent.key(), old_key)
        self.assertEqual(a.checkin().status_code, 200)
        self.assertEqual(Agent(LINUX, "192.168.43.61").enroll(key=old_key).status_code, 403)


class TestStatus(FleetTest):
    def test_presence_uses_recent_contacts_independently_of_inventory(self):
        now = datetime.datetime.now()
        for age, online in ((0, True), (120, True), (360, True), (361, False), (86400, False), (-86400, False)):
            with self.subTest(age=age), mock.patch.object(fleet, "_ago", return_value=datetime.timedelta(seconds=age)):
                # Un agent qui attend son premier inventaire ou dont le retrait est demandé peut être en ligne.
                for state in ("active", "removing"):
                    self.assertEqual(fleet.presence({"state": state, "last_seen": str(now)})["online"], online)
        for missing in ("", "invalide"):
            self.assertFalse(fleet.presence({"state": "active", "last_seen": missing})["online"])

    def test_fleet_separates_presence_from_update_volume_and_refreshes_when_offline(self):
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        a.checkin({"updates": [{"name": f"KB{i}"} for i in range(10)]})
        path = f"/fleet/{device(a.uid)['id']}"
        headers = {"X-Requested-With": "fetch"}
        with mock.patch.object(fleet, "_ago", return_value=datetime.timedelta(seconds=120)):
            page = self.admin.c.get("/fleet").get_data(as_text=True)
            cells = [c for c in re.findall(r'<td(?:\s[^>]*)?>(.*?)</td>', page, re.S) if 'data-select' not in c]
            self.assertIn('aria-label="En ligne"', cells[0])
            self.assertIn('class="st ok device-availability"', cells[0])
            self.assertIn('class="st err"', cells[2])
            self.assertIn('aria-label="Mises à jour : à traiter"', cells[2])
            detail = self.admin.c.get(path).get_data(as_text=True)
            self.assertIn('device-availability"', detail)
            self.assertIn('>En ligne</span>', detail)
            self.assertIn('class="device-update-state"', detail)
            self.assertIn('>À traiter</span>', detail)
            signatures = [self.admin.c.get(p, headers=headers).json["signature"] for p in ("/fleet", path)]
        # Sans nouvel événement ni nouvel inventaire, le franchissement du délai doit rafraîchir les deux pages.
        with mock.patch.object(fleet, "_ago", return_value=datetime.timedelta(seconds=361)):
            page = self.admin.c.get("/fleet").get_data(as_text=True)
            cells = [c for c in re.findall(r'<td(?:\s[^>]*)?>(.*?)</td>', page, re.S) if 'data-select' not in c]
            self.assertIn('aria-label="Hors ligne"', cells[0])
            self.assertIn('class="st err device-availability"', cells[0])
            self.assertIn('aria-label="Mises à jour : à traiter"', cells[2])
            for p, previous in zip(("/fleet", path), signatures):
                self.assertNotEqual(self.admin.c.get(p, headers=headers).json["signature"], previous)
        a.checkin({"updates": []})
        with mock.patch.object(fleet, "_ago", return_value=datetime.timedelta(seconds=361)):
            cells = [c for c in re.findall(r'<td(?:\s[^>]*)?>(.*?)</td>', self.admin.c.get("/fleet").get_data(as_text=True), re.S) if 'data-select' not in c]
            self.assertIn('aria-label="Hors ligne"', cells[0])
            self.assertIn('aria-label="Mises à jour : à jour"', cells[2])
            self.assertIn('class="st ok"', cells[2])

    def test_indicator_matches_the_fleet_and_marks_unknown_inventory(self):
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        for inv, color in (({"updates": []}, "green"),
                           ({"updates": [{"name": "Correctif", "security": True}]}, "orange"),
                           ({"updates": [{"name": f"KB{i}"} for i in range(10)]}, "red"),
                           ({"updates": [], "error": "Windows Update indisponible"}, "grey")):
            r = a.checkin(inv).get_json()
            self.assertEqual(r["indicator"]["color"], color)
            self.assertEqual((r["indicator"]["color"], r["indicator"]["reason"]), status_of(a.uid))
        self.assertIn("inventaire incomplet", r["indicator"]["reason"])

    def test_lights_follow_updates_security_failures_and_contact(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        self.assertEqual(status_of(a.uid)[0], "grey")                   # premier inventaire attendu
        a.checkin({"updates": [], "reboot_required": False})
        self.assertEqual(status_of(a.uid), ("green", "à jour"))
        a.checkin({"updates": [{"name": "curl", "version": "8.14", "security": False}]})
        self.assertEqual(status_of(a.uid)[0], "orange")
        a.checkin({"updates": [{"name": "openssl", "version": "3.5", "security": True}]})
        color, reason = status_of(a.uid)
        self.assertEqual(color, "orange")
        self.assertIn("sécurité", reason)
        a.checkin({"updates": [], "reboot_required": True})
        self.assertEqual(status_of(a.uid), ("green", "redémarrage nécessaire"))
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen='2020-01-01 00:00:00' WHERE uid=?", (a.uid,))
        self.assertEqual(status_of(a.uid)[0], "grey")
        metrics = self.admin.c.get("/metrics").get_data(as_text=True)
        self.assertIn('loco_devices{status="grey"} 1', metrics)
        self.assertIn('loco_devices{status="green"} 0', metrics)

    def test_outdated_catalog_software_turns_windows_devices_orange(self):
        with transaction() as conn:
            conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect) "
                         "VALUES ('7-zip', '7-Zip', '26.04', 'msi', '/qn', '7z.msi', ?, 'ready', '')", ("a" * 64,))
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        a.checkin({"updates": [], "apps": [{"name": "7-Zip 24.09 (x64 edition)", "version": "24.09.00.0"}]})
        color, reason = status_of(a.uid)
        self.assertEqual((color, reason), ("orange", "1 logiciel à mettre à jour"))
        a.checkin({"updates": [], "apps": [{"name": "7-Zip 26.04 (x64 edition)", "version": "26.04.00.0"}]})
        self.assertEqual(status_of(a.uid)[0], "green")
        # La sécurité, les logiciels et le redémarrage restent détaillés ; seul le volume décide de la couleur.
        a.checkin({"updates": [{"name": "KB1", "security": True}, {"name": "KB2", "security": False}],
                   "apps": [{"name": "7-Zip 24.09 (x64 edition)", "version": "24.09.00.0"}], "reboot_required": True})
        self.assertEqual(status_of(a.uid), ("orange", "1 mise à jour de sécurité en attente, 1 autre mise à jour "
                                                   "du système, 1 logiciel à mettre à jour, redémarrage nécessaire"))

    def test_volume_boundaries_and_configurable_red_threshold(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        for count, color in ((0, "green"), (1, "orange"), (9, "orange"), (10, "red"), (11, "red")):
            answer = a.checkin({"updates": [{"name": f"pkg{i}"} for i in range(count)]}).get_json()
            self.assertEqual(answer["indicator"]["color"], color, count)
        self.admin.post("/fleet/threshold", {"threshold": "5"}, page="/fleet")
        for count, color in ((4, "orange"), (5, "red")):
            a.checkin({"updates": [{"name": f"pkg{i}"} for i in range(count)]})
            self.assertEqual(status_of(a.uid)[0], color)
        self.admin.post("/fleet/threshold", {"threshold": "0"}, page="/fleet")
        with fixture.loco.app.test_request_context():
            self.assertEqual(fleet.red_threshold(), 5)
        self.assertIn("5 mises à jour ou plus", self.admin.c.get("/fleet").get_data(as_text=True))

    def test_software_and_system_updates_are_added_together(self):
        with transaction() as conn:
            conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect) "
                         "VALUES ('7-zip', '7-Zip', '26.04', 'msi', '/qn', '7z.msi', ?, 'ready', '')", ("a" * 64,))
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        for system, color in ((8, "orange"), (9, "red")):
            a.checkin({"updates": [{"name": f"KB{i}", "security": True} for i in range(system)],
                       "apps": [{"name": "7-Zip 24.09 (x64 edition)", "version": "24.09.00.0"}]})
            self.assertEqual(status_of(a.uid)[0], color)

    def test_version_comparison_and_name_matching(self):
        self.assertLess(fleet.version_key("24.09"), fleet.version_key("24.10"))
        self.assertEqual(fleet.version_key("1.2"), fleet.version_key("1.2.0.0"))
        self.assertTrue(fleet.matches("7-Zip", "7-Zip 26.04 (x64 edition)"))
        self.assertTrue(fleet.matches("Notepad++", "Notepad++ (64-bit x64)"))
        self.assertTrue(fleet.matches("Mozilla Firefox", "Mozilla Firefox (x64 fr)"))
        self.assertTrue(fleet.matches("Git", "Git"))
        self.assertFalse(fleet.matches("Git", "Git Extensions"))
        self.assertFalse(fleet.matches("VLC", "VLC media player"))
        self.assertTrue(fleet.matches("VLC*", "VLC media player"))


class TestActions(FleetTest):
    def test_list_offers_restart_where_update_is_and_both_can_live_together(self):
        both, restart_only = Agent(LINUX, "192.168.43.61"), Agent(WINDOWS, "192.168.43.62")
        for agent in (both, restart_only):
            agent.enroll()
        both.checkin({"updates": [{"name": "curl", "version": "8.14", "security": False}], "reboot_required": True})
        restart_only.checkin({"updates": [], "apps": [], "reboot_required": True})

        def actions(page, dev_id):
            row = page[page.index(f'/fleet/{dev_id}/action"'):]
            return re.findall(r'name="action" value="(\w+)"', row[:row.index("</td>")])
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertEqual(actions(page, device(both.uid)["id"]), ["update", "reboot"])
        self.assertEqual(actions(page, device(restart_only.uid)["id"]), ["reboot"])
        self.assertIn("Le poste redémarre tout de suite, dès qu'il reçoit l'ordre", page)   # confirmation

    def test_an_update_waiting_for_the_restart_asks_for_a_restart_not_an_update(self):
        """Retour de l'utilisateur : une mise à jour Windows installée qui n'attend que le redémarrage faisait encore
        proposer « Mettre à jour » (et la réinstallait). Elle ne compte plus : seul le redémarrage est proposé."""
        a = Agent(WINDOWS, "192.168.43.65")
        a.enroll()
        installed = {"name": "2026-12 Correctif de sécurité (KB5143579)", "version": "KB5143579", "security": True,
                     "id": "0d7f9b2c-1111-4c3e-9a55-2f6b3a1d8e01", "pending_reboot": True}
        a.checkin({"updates": [installed], "apps": [], "reboot_required": True})
        dev = device(a.uid)
        self.assertEqual((dev["updates"], dev["security_updates"], dev["reboot_required"]), (0, 0, 1))
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        row = page[page.index(f'/fleet/{dev["id"]}/action"'):]
        self.assertEqual(re.findall(r'name="action" value="(\w+)"', row[:row.index("</td>")]), ["reboot"])
        sheet = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        self.assertIn("installée, attend le redémarrage", sheet)
        self.assertNotIn('value="0d7f9b2c-1111-4c3e-9a55-2f6b3a1d8e01"', sheet)       # rien à cocher pour l'installer
        with self.assertRaises(ValueError):
            with fleet.app.test_request_context("/"):
                fleet.select_updates(device(a.uid), ["KB5143579"])
        other = dict(installed, name="Outil de suppression de logiciels malveillants", version="KB890830",
                     id="0d7f9b2c-2222-4c3e-9a55-2f6b3a1d8e02", security=False, pending_reboot=False)
        a.checkin({"updates": [installed, other], "apps": [], "reboot_required": True})
        self.assertEqual(device(a.uid)["updates"], 1)                                  # la vraie reste à installer

    def test_restart_from_the_list_stays_on_the_list_and_shows_in_progress(self):
        a = Agent(LINUX, "192.168.43.63")
        a.enroll()
        a.checkin({"updates": [], "reboot_required": True})
        dev_id = device(a.uid)["id"]
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertIn("redémarrage nécessaire", page)
        self.assertNotIn("redémarrage en cours", page)
        # Le bouton Redémarrer renvoie sur la liste (pas la fiche) : redirection vers /fleet.
        r = self.admin.c.post(f"/fleet/{dev_id}/action", data={"csrf": self.admin.token("/fleet"), "action": "reboot",
                              "return": "/fleet?group=x"}, headers={"X-Requested-With": "fetch"})
        self.assertEqual(r.get_json()["redirect"], "/fleet?group=x")
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertIn("redémarrage en cours", page)                  # la pastille passe « en cours »
        self.assertNotIn('name="action" value="reboot"', page)       # plus de bouton pendant la demande
        # Une cible hors chemin local est ignorée (retour à la racine, jamais vers un autre site).
        a2 = Agent(LINUX, "192.168.43.64"); a2.enroll(); a2.checkin({"updates": [], "reboot_required": True})
        r = self.admin.c.post(f"/fleet/{device(a2.uid)['id']}/action",
                              data={"csrf": self.admin.token("/fleet"), "action": "reboot", "return": "https://evil.example/"},
                              headers={"X-Requested-With": "fetch"})
        self.assertEqual(r.get_json()["redirect"], "/")

    def test_an_offline_device_is_not_asked_to_restart(self):
        """Hors ligne (éteint, le plus souvent), le poste redémarre en se rallumant : ni « redémarrage nécessaire », ni
        bouton Redémarrer, ni compte ; à son retour, son agent dit de nouveau ce qu'il en est."""
        off, on = Agent(LINUX, "192.168.43.65"), Agent(dict(LINUX, hostname="srv-en-ligne"), "192.168.43.66")
        for a in (off, on):
            a.enroll()
            a.checkin({"updates": [], "reboot_required": True})
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=datetime('now', 'localtime', '-22 hours') WHERE uid=?", (off.uid,))
        off_id, on_id = device(off.uid)["id"], device(on.uid)["id"]
        self.assertEqual(status_of(off.uid)[1], "à jour")
        self.assertIn("redémarrage nécessaire", status_of(on.uid)[1])

        def row(page, dev_id):
            start = page.index(f'href="/fleet/{dev_id}"')
            return page[start:page.index("</tr>", start)]
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertNotIn("redémarrage nécessaire", row(page, off_id))
        self.assertNotIn('value="reboot"', row(page, off_id))
        self.assertIn("redémarrage nécessaire", row(page, on_id))
        listed = self.admin.c.get("/fleet?voir=redemarrage").get_data(as_text=True)
        self.assertIn(f'href="/fleet/{on_id}"', listed)
        self.assertNotIn(f'href="/fleet/{off_id}"', listed)
        self.assertIn("Redémarrage nécessaire : <b>1</b>", self.admin.c.get("/").get_data(as_text=True))
        sheet = self.admin.c.get(f"/fleet/{off_id}").get_data(as_text=True)
        self.assertIn("au rallumage", sheet)
        self.assertIn("le poste est hors ligne", sheet)
        self.assertNotIn("Redémarrage nécessaire.", sheet)
        off.checkin({"updates": [], "reboot_required": True})             # de retour sans avoir redémarré : il le redit
        self.assertIn("redémarrage nécessaire", status_of(off.uid)[1])

    def test_update_activity_tells_what_each_line_really_waits_for(self):
        now = fleet._now()
        online, offline = Agent(LINUX, "192.168.44.12"), Agent(WINDOWS, "192.168.44.13")
        for agent in (online, offline):
            agent.enroll()
            agent.checkin({"updates": []})
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen='2026-01-05 08:00:00' WHERE uid=?", (offline.uid,))
            ids = [conn.execute("INSERT INTO device_commands (device_id,action,params,state,created_at,created_by) VALUES (?,?,?,?,?,?)",
                                (device(a.uid)["id"], "update", "{}", "queued", now, "admin")).lastrowid for a in (online, offline)]
        page = self.admin.c.get("/fleet/updates").get_data(as_text=True)
        self.assertIn("Au prochain contact", page)                     # le poste répond
        self.assertIn("Poste hors ligne", page)                        # le poste éteint n'attend pas « moins de 2 min »
        self.assertIn("partira à son retour", page)
        self.assertLess(page.index("Au prochain contact"), page.index("Poste hors ligne"))
        self.assertIn('class="tab-badge">1<', page)                    # la pastille ne compte que ce qui bouge
        # Annuler depuis le déroulé y reste, et retire la ligne.
        r = self.admin.post(f"/fleet/{device(offline.uid)['id']}/cancel/{ids[1]}",
                            {"return": "/fleet/updates"}, page="/fleet/updates")
        self.assertTrue(r.location.endswith("/fleet/updates"), r.location)
        self.assertNotIn("Poste hors ligne", self.admin.c.get("/fleet/updates").get_data(as_text=True))

    def test_update_activity_shows_failures_first_with_their_reason(self):
        now = fleet._now()
        a = Agent(LINUX, "192.168.44.14")
        a.enroll()
        a.checkin({"updates": []})
        dev = device(a.uid)["id"]
        rows = [("success", json.dumps({"step": "updates", "items": [{"name": "vim", "state": "ok"}], "counts": {"ok": 1, "total": 1}}),
                 "Processing triggers for man-db (2.13.1-1) ..."),
                ("failed", json.dumps({"step": "updates", "items": [{"name": "curl", "state": "failed"}], "counts": {"failed": 1, "total": 1}}),
                 "dpkg: error processing package curl"),
                ("failed", "", "Reading package lists...\nE: Unable to locate package x\nFin du journal")]
        with transaction() as conn:
            for state, progress, output in rows:
                conn.execute("INSERT INTO device_commands (device_id,action,params,state,created_at,finished_at,output,progress) "
                             "VALUES (?,?,?,?,?,?,?,?)", (dev, "update", "{}", state, now, now, output, progress))
        page = self.admin.c.get("/fleet/updates").get_data(as_text=True)
        self.assertIn(">Échec<", page)
        self.assertIn("1 paquet installé", page)
        self.assertIn("E: Unable to locate package x", page)                # la ligne d'erreur, pas la dernière du journal
        self.assertNotIn("Processing triggers", page)                       # ni un bout de journal sans rapport
        self.assertLess(page.index(">Échec<"), page.index(">Réussie<"))     # les échecs d'abord

    def test_package_list_is_ready_before_the_first_package(self):
        # Page ouverte avant le premier paquet : le bloc existe (masqué) pour que le direct puisse le remplir.
        a = Agent(LINUX, "192.168.44.15")
        a.enroll()
        a.checkin({"updates": []})
        dev = device(a.uid)["id"]
        with transaction() as conn:
            cmd = conn.execute("INSERT INTO device_commands (device_id,action,params,state,created_at,sent_at) VALUES (?,?,?,?,?,?)",
                               (dev, "update", "{}", "running", fleet._now(), fleet._now())).lastrowid
        for path in ("/fleet/updates", f"/fleet/{dev}"):
            self.assertRegex(self.admin.c.get(path).get_data(as_text=True), rf'<details class="pkg-progress" data-pkg="{cmd}"[^>]* hidden>')

    def test_global_update_activity_page_lists_running_pending_recent(self):
        import datetime
        a = Agent(LINUX, "192.168.44.10"); a.enroll(); a.checkin({"updates": [{"name": "openssl", "version": "3.5"}]})
        b = Agent(LINUX, "192.168.44.11"); b.enroll(); b.checkin({"updates": [{"name": "curl", "version": "8"}]})
        da, db_id = device(a.uid)["id"], device(b.uid)["id"]
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with transaction() as conn:
            conn.execute("INSERT INTO device_commands (device_id,action,params,state,created_at,progress) VALUES (?,?,?,?,?,?)",
                         (da, "update", "{}", "running", now,
                          json.dumps({"step": "updates", "phase": "install", "app": "openssl", "percent": 42})))
            conn.execute("INSERT INTO device_commands (device_id,action,params,state,created_at) VALUES (?,?,?,?,?)",
                         (db_id, "update", "{}", "queued", now))
            conn.execute("INSERT INTO device_commands (device_id,action,params,state,created_at,finished_at,output) "
                         "VALUES (?,?,?,?,?,?,?)", (db_id, "update", "{}", "success", now, now, "OK : 3 paquets"))
        page = self.admin.c.get("/fleet/updates").get_data(as_text=True)
        self.assertIn("En cours", page)
        self.assertIn("En attente", page)
        self.assertIn("Terminées", page)
        self.assertIn('width="42"', page)              # barre d'avancement du poste en cours
        # Flux en direct : barres sans recharger, rechargement quand la signature change.
        live = self.admin.c.get("/fleet/updates", headers={"X-Requested-With": "fetch"}).get_json()
        self.assertEqual(len(live["running"]), 1)
        self.assertEqual(live["running"][0]["percent"], 42)
        self.assertTrue(live["signature"])

    def add_app(self):
        with transaction() as conn:
            conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect) "
                         "VALUES ('notepad', 'Notepad++', '8.9.8', 'exe', '/S', 'npp setup.exe', ?, 'ready', '')",
                         ("b" * 64,))

    def queue(self, uid, action, **form):
        dev = device(uid)
        return self.admin.post(f"/fleet/{dev['id']}/action", dict(form, action=action), page=f"/fleet/{dev['id']}")

    def test_command_reports_keep_a_busy_device_online(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        a.checkin({"updates": []})
        self.queue(a.uid, "scan")
        command = a.checkin().json["commands"][0]
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen='2020-01-01 00:00:00' WHERE uid=?", (a.uid,))
        self.assertEqual(a.result(command["id"], "running").status_code, 200)
        self.assertTrue(fleet.presence(device(a.uid))["online"])

    def test_update_reaches_the_device_with_catalog_files_and_reports_back(self):
        self.add_app()
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        a.checkin({"updates": [{"name": "KB5070000", "security": True}],
                   "apps": [{"name": "Notepad++ (64-bit x64)", "version": "8.6"}]})
        self.queue(a.uid, "update", reboot="1")
        self.queue(a.uid, "update", reboot="1")             # pas de doublon
        cmds = a.checkin().get_json()["commands"]
        self.assertEqual(len(cmds), 1)
        cmd = cmds[0]
        self.assertEqual((cmd["action"], cmd["reboot"]), ("update", True))
        self.assertEqual(cmd["apps"][0]["url"], "/win/files/notepad/npp%20setup.exe")
        self.assertEqual(cmd["apps"][0]["sha256"], "b" * 64)
        self.assertEqual(a.checkin().get_json()["commands"], [])            # transmise une seule fois
        a.result(cmd["id"], "running")
        a.result(cmd["id"], "success", "OK : Notepad++ 8.9.8",
                 {"updates": [], "apps": [{"name": "Notepad++ (64-bit x64)", "version": "8.9.8"}]})
        self.assertEqual(status_of(a.uid)[0], "green")
        page = self.admin.c.get(f"/fleet/{device(a.uid)['id']}").get_data(as_text=True)
        self.assertIn("OK : Notepad++ 8.9.8", page)

    def test_update_all_only_targets_devices_with_pending_updates(self):
        late = Agent(LINUX, "192.168.43.60")
        late.enroll()
        late.checkin({"updates": [{"name": "curl", "version": "8.14"}]})
        fine = Agent(WINDOWS, "192.168.43.50")
        fine.enroll()
        fine.checkin({"updates": [], "apps": []})
        self.admin.post("/fleet/update-all", {}, page="/fleet")
        self.assertEqual([c["action"] for c in late.checkin().get_json()["commands"]], ["update"])
        self.assertEqual(fine.checkin().get_json()["commands"], [])

    def test_update_all_dialog_holds_the_restart_option(self):
        late = Agent(dict(LINUX, hostname="maj-dialogue"), "192.168.43.61")
        late.enroll()
        late.checkin({"updates": [{"name": "curl", "version": "8.14"}]})
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        start = page.index('<div class="actions" data-refresh="actions">')
        head = page[start:page.index("</div>", start)]
        self.assertIn('data-open="#update-all"', head)                          # en-tête : un seul bouton
        self.assertNotIn('name="reboot"', head)                                  # plus de case flottante
        dialog = page[page.index('<dialog id="update-all"'):]
        self.assertIn('name="reboot" value="1" role="switch"', dialog)          # l'option est dans la fenêtre
        self.admin.post("/fleet/update-all", {"reboot": "1"}, page="/fleet")
        cmd = late.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["action"], cmd.get("reboot")), ("update", True))

    def test_install_app_requires_a_ready_catalog_entry(self):
        self.add_app()
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        self.assertEqual(self.queue(a.uid, "install-app", slug="absent").status_code, 400)
        self.queue(a.uid, "install-app", slug="notepad")
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["action"], cmd["apps"][0]["slug"]), ("install-app", "notepad"))
        linux = Agent(LINUX, "192.168.43.60")
        linux.enroll()
        self.assertEqual(self.queue(linux.uid, "install-app", slug="notepad").status_code, 400)

    def test_remove_package_targets_the_right_manager_and_refuses_bad_input(self):
        linux = Agent(LINUX, "192.168.43.70"); linux.enroll()
        win = Agent(WINDOWS, "192.168.43.71"); win.enroll()
        # Linux : paquet système (apt/dnf, kind=pkg) puis application Flatpak (kind=flatpak).
        self.queue(linux.uid, "remove-package", package="firefox-esr", kind="pkg")
        cmd = linux.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["action"], cmd["packages"], cmd["kind"]), ("remove-package", ["firefox-esr"], "pkg"))
        self.queue(linux.uid, "remove-package", package="org.videolan.VLC", kind="flatpak")
        cmd = linux.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["packages"], cmd["kind"]), (["org.videolan.VLC"], "flatpak"))
        # Windows : logiciel winget (identifiant).
        self.queue(win.uid, "remove-package", package="Mozilla.Firefox", kind="winget")
        cmd = win.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["action"], cmd["packages"], cmd["kind"]), ("remove-package", ["Mozilla.Firefox"], "winget"))
        # Refusés (400) : nom dangereux (injection d'arguments) et mauvais couple gestionnaire/OS.
        for bad in ("-rf", "x; reboot", "a b", "", "x" * 301):
            self.assertEqual(self.queue(linux.uid, "remove-package", package=bad, kind="pkg").status_code, 400, bad)
        self.assertEqual(self.queue(linux.uid, "remove-package", package="Mozilla.Firefox", kind="winget").status_code, 400)   # winget sur Linux
        self.assertEqual(self.queue(win.uid, "remove-package", package="firefox-esr", kind="pkg").status_code, 400)            # pkg sur Windows

    def test_uninstall_detaches_the_device_only_when_pushed(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        a.ip = "192.168.43.99"
        self.assertEqual(a.checkin().status_code, 200)       # changer d'adresse ne détache pas
        self.queue(a.uid, "uninstall")
        self.assertEqual(device(a.uid)["state"], "removing")
        self.assertEqual(self.queue(a.uid, "update").status_code, 400)
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual(cmd["action"], "uninstall")
        a.result(cmd["id"], "success", "Agent retiré du poste.")
        self.assertEqual(device(a.uid)["state"], "removed")
        self.assertEqual(a.checkin().status_code, 401)
        self.assertNotIn("srv-web", self.admin.c.get("/fleet").get_data(as_text=True))

    def test_viewers_see_the_fleet_but_cannot_act(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        with transaction() as conn:
            from loco import auth
            if not conn.execute("SELECT 1 FROM users WHERE username='lecteur-parc'").fetchone():
                auth.create_user(conn, "lecteur-parc", "Lecteur-Parc-2026", "viewer", must_change=False)
        viewer = fixture.Browser()
        viewer.login("lecteur-parc", "Lecteur-Parc-2026")
        page = viewer.c.get("/fleet").get_data(as_text=True)
        self.assertIn("srv-web", page)
        self.assertNotIn("key=", page)                       # pas de clé d'inscription en lecture seule
        dev = device(a.uid)
        r = viewer.post(f"/fleet/{dev['id']}/action", {"action": "reboot"}, page="/fleet")
        self.assertEqual(r.status_code, 403)


class TestInstallers(FleetTest):
    def test_linux_installer_needs_the_key_and_embeds_agent_and_authority(self):
        self.assertEqual(self.admin.c.get("/agent/linux.sh?key=faux").status_code, 403)
        key = Agent.key()
        sh = self.admin.c.get(f"/agent/linux.sh?key={key}").get_data(as_text=True)
        self.assertIn(f"LOCO_ENROLL_KEY='{key}' ", sh)
        self.assertNotIn("--key '", sh)                          # jamais en argument : visible dans la liste des processus
        agent = re.search(r"<<'LOCO_CLIENT_EOF'\n(.*)\nLOCO_CLIENT_EOF", sh, re.S).group(1)
        compile(agent, "loco-client.py", "exec")
        self.assertIn(f'VERSION = "{config.VERSION}"', agent)
        self.assertEqual(self.admin.c.get("/agent/files/loco-client.py").status_code, 200)
        self.assertEqual(self.admin.c.get("/agent/files/../loco/config.py").status_code, 404)

    def test_windows_installer_checks_the_msi_and_pins_the_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            msi = os.path.join(tmp, "loco-client.msi")
            with open(msi, "wb") as f:
                f.write(b"MSI de test")
            sha = hashlib.sha256(b"MSI de test").hexdigest()
            with mock.patch.object(fleet, "agent_msi", return_value=(msi, sha)), \
                    mock.patch.object(fleet, "_ca_pem", return_value=CA_PEM):
                self.assertEqual(self.admin.c.get("/agent/windows.ps1?key=faux").status_code, 403)
                ps1 = self.admin.c.get(f"/agent/windows.ps1?key={Agent.key()}").get_data(as_text=True)
                self.assertIn("\r\n", ps1)
                self.assertTrue(ps1.isascii())
                self.assertIn(sha, ps1)
                self.assertIn(f'CA_SHA256="{CA_SHA256}"', ps1)
                self.assertIn("/agent/files/loco-client.msi", ps1)
                r = self.admin.c.get("/agent/files/loco-client.msi")
                self.assertEqual(r.get_data(), b"MSI de test")
                r.close()
                # L'agent installé reçoit l'empreinte du MSI de cette version pour se mettre à jour.
                a = Agent(WINDOWS, "192.168.43.50")
                a.enroll()
                self.assertEqual(a.checkin().get_json()["agent_msi"], {"version": config.VERSION, "sha256": sha})
        with mock.patch.object(fleet, "agent_msi", return_value=(None, "pas d'accès à GitHub")):
            ps1 = self.admin.c.get(f"/agent/windows.ps1?key={Agent.key()}").get_data(as_text=True)
            self.assertIn("pas d''accès à GitHub", ps1)
            # Lien direct du MSI : indisponibilité expliquée (503 + raison), pas un 404 muet.
            r = self.admin.c.get("/agent/files/loco-client.msi")
            self.assertEqual(r.status_code, 503)
            self.assertIn("pas d'accès à GitHub", r.get_data(as_text=True))
            self.assertEqual(r.headers["Retry-After"], "30")

    def test_windows_command_recognises_the_served_certificate_without_importing_it(self):
        """Poste neuf : Windows ne reconnaît pas encore le certificat de loco. La commande de la page Enrôlement le
        reconnaît par son empreinte (contrôle compilé, un bloc de script ne pouvant pas tourner sur le fil de TLS)."""
        tls = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tls, True)
        with open(os.path.join(tls, "server.crt"), "w") as f:
            f.write(CA_PEM)
        served = CA_SHA256.upper()                                                # certificat servi (ici, celui de l'autorité de test)
        with mock.patch.object(config, "TLS_DIR", tls), mock.patch.object(fleet, "_ca_pem", return_value=CA_PEM):
            page = self.admin.c.get("/enrollment").get_data(as_text=True)
            command = re.search(r'data-agent="([^"]+)"', page).group(1)
        import html
        command = html.unescape(command)
        self.assertTrue(command.startswith("Add-Type 'using System.Net;"), command[:60])
        self.assertIn(f"[LocoPin]::On(@('{served}'));irm 'https://", command)
        self.assertIn("e==SslPolicyErrors.None||", command)                    # un certificat déjà reconnu passe comme avant
        self.assertNotIn("ServerCertificateValidationCallback={", command)     # pas de bloc de script PowerShell
        self.assertTrue(command.endswith("| iex"))
        self.assertIn("inutile d'importer son autorité avant", page)
        with mock.patch.object(config, "TLS_DIR", os.path.join(tls, "absent")), mock.patch.object(fleet, "_ca_pem", return_value=""):
            self.assertEqual(fleet.windows_command("https://loco:8443", "k"), "irm 'https://loco:8443/agent/windows.ps1?key=k' | iex")
        self.assertEqual(fleet.windows_command("http://loco:8088", "k"), "irm 'http://loco:8088/agent/windows.ps1?key=k' | iex")
        with tempfile.TemporaryDirectory() as tmp:
            msi = os.path.join(tmp, "loco-client.msi")
            with open(msi, "wb") as f:
                f.write(b"MSI")
            with mock.patch.object(fleet, "agent_msi", return_value=(msi, hashlib.sha256(b"MSI").hexdigest())):
                ps1 = self.admin.c.get(f"/agent/windows.ps1?key={Agent.key()}").get_data(as_text=True)
        self.assertLess(ps1.index("-OutFile $msi"), ps1.index("ServerCertificateValidationCallback = $null"))   # vérification rendue à Windows

    def test_update_offer_announces_the_fingerprint_of_the_msi_actually_served(self):
        """Régression 2.39 → 2.71 : le contact annonçait l'empreinte du MSI brut, alors que le téléchargement sert le
        MSI aux emplacements d'inscription vidés ; les agents Windows refusaient donc toute mise à jour."""
        raw = b"MSI" + b"".join(placeholder for placeholder, _ in fleet._MSI_FIELDS) + b"fin"
        with tempfile.TemporaryDirectory() as tmp:
            msi = os.path.join(tmp, "loco-client.msi")
            with open(msi, "wb") as f:
                f.write(raw)
            fleet._CANON.clear()
            self.addCleanup(fleet._CANON.clear)
            with mock.patch.object(fleet, "agent_msi", return_value=(msi, hashlib.sha256(raw).hexdigest())):
                a = Agent(dict(WINDOWS, hostname="pc-maj", agent_version="2.38.0"), "192.168.43.55")
                a.enroll()
                offer = a.checkin().get_json()["agent_msi"]
                r = self.admin.c.get("/agent/files/loco-client.msi")
                served = r.get_data()
                r.close()
        self.assertNotEqual(served, raw)                                          # emplacements vidés au service
        self.assertEqual(offer["sha256"], hashlib.sha256(served).hexdigest())   # l'agent vérifie ce qu'il reçoit

    def test_enrollment_page_offers_the_msi_with_its_install_command(self):
        sha = "e" * 64
        with mock.patch.object(fleet, "agent_msi", return_value=("/nulle/part.msi", sha)), \
                mock.patch.object(fleet, "_ca_pem", return_value=CA_PEM):
            page = self.admin.c.get("/enrollment").get_data(as_text=True)
        self.assertIn("Télécharger le MSI", page)
        self.assertIn('href="/agent/windows/enroll.msi" download', page)             # MSI prêt : double-clic = inscription
        self.assertIn("https://repo.test:8443/agent/files/loco-client.msi", page)   # MSI générique depuis le poste, en HTTPS
        self.assertIn("http://repo.test:8088/agent/files/loco-client.msi", page)    # ou en HTTP
        command = (f'msiexec /i &#34;%USERPROFILE%\\Downloads\\loco-client.msi&#34; SERVER=https://repo.test:8443 '
                   f'KEY={Agent.key()} CA_SHA256={CA_SHA256} /qb')
        self.assertIn(command, page)

    def test_enroll_msi_bakes_server_and_key_while_generic_msi_is_blank(self):
        placeholders = (b"@LOCO_PROVISION_SERVER@" + b"." * 137, b"@LOCO_PROVISION_KEY@" + b"." * 76,
                        b"@LOCO_PROVISION_CA@" + b"." * 109)
        blob = b"MSI\x00" + placeholders[0] + b"\x01" + placeholders[1] + b"\x02" + placeholders[2] + b"end"
        with tempfile.TemporaryDirectory() as tmp:
            msi = os.path.join(tmp, "loco-client.msi")
            with open(msi, "wb") as f:
                f.write(blob)
            with mock.patch.object(fleet, "agent_msi", return_value=(msi, "sha")), \
                    mock.patch.object(fleet, "_ca_pem", return_value=CA_PEM):
                fleet._CANON.clear()
                generic = self.admin.c.get("/agent/files/loco-client.msi").get_data()
                enroll = self.admin.c.get("/agent/windows/enroll.msi").get_data()
        self.assertEqual(len(generic), len(blob))            # tampon à longueur constante : MSI toujours valide
        self.assertEqual(len(enroll), len(blob))
        self.assertNotIn(b"@LOCO_PROVISION", generic)
        self.assertNotIn(b"@LOCO_PROVISION", enroll)
        self.assertNotIn(Agent.key().encode(), generic)      # générique (ps1/GPO) : aucune inscription gravée
        self.assertIn(b"https://repo.test:8443", enroll)     # prêt à l'emploi : adresse gravée
        self.assertIn(Agent.key().encode(), enroll)          # et la clé d'inscription

    def test_msi_is_fetched_from_the_release_and_checked(self):
        data = b"MSI publie"
        name = f"loco-client-{config.VERSION}.msi"
        with tempfile.TemporaryDirectory() as tmp:
            cache = os.path.join(tmp, "agents", name)
            def release(url, limit):
                if url.endswith("SHA256SUMS"):
                    return f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode()
                return served[0]
            with mock.patch.object(fleet, "AGENT_DIR", tmp), mock.patch.object(fleet, "_msi_cache", return_value=cache), \
                    mock.patch.object(fleet, "_get_url", side_effect=release):
                served = [b"MSI altere"]
                self.assertEqual(fleet.agent_msi(fetch=True), (None, "empreinte SHA-256 du MSI incorrecte"))
                self.assertFalse(os.path.exists(cache))
                served = [data]
                self.assertEqual(fleet.agent_msi(fetch=True), (cache, hashlib.sha256(data).hexdigest()))
                with open(cache, "rb") as f:
                    self.assertEqual(f.read(), data)
                self.assertEqual(os.listdir(os.path.dirname(cache)), [name])     # aucun fichier temporaire restant

    def test_outdated_windows_agents_make_the_server_fetch_its_msi(self):
        """Après la mise à jour du serveur, le MSI de sa version est récupéré pour les agents Windows en retard."""
        old = dict(WINDOWS, agent_version="2.9.0")
        a = Agent(old, "192.168.43.50")
        a.enroll()
        fleet._PREFETCH["last"] = 0.0
        with mock.patch.object(fleet, "agent_msi", return_value=(None, "absent")), \
                mock.patch.object(fleet.threading, "Thread") as thread:
            self.assertNotIn("agent_msi", a.checkin().get_json())
            a.checkin()                                                     # moins de dix minutes : pas de relance
            thread.assert_called_once()
            self.assertEqual(thread.call_args.kwargs["kwargs"], {"fetch": True})
            fleet._PREFETCH["last"] = 0.0
            current = Agent(WINDOWS, "192.168.43.51")                       # agent à jour : rien à récupérer
            current.enroll()
            current.checkin()
            thread.assert_called_once()


# Autorité de test (certificat auto-signé quelconque) et son empreinte SHA-256 (DER).
CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBejCCASCgAwIBAgIUDEWTWZCXVQfYC6gXQbFNA40OJSkwCgYIKoZIzj0EAwIw
EjEQMA4GA1UEAwwHbG9jby1jYTAeFw0yNjEwMTYwMDAwMDBaFw0zNjEwMTMwMDAw
MDBaMBIxEDAOBgNVBAMMB2xvY28tY2EwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNC
AAQpUqNvLkC9vR3vMV1nH3eK/Kq1Fwq4hb1dS9SbLqRn2v2tE6l3ZpE4VQbCm1Eo
d4tRQYhB0e3m1v0x2s2Xo7mDo1MwUTAdBgNVHQ4EFgQU2t3jCw4i4sUhw9WvYb8z
-----END CERTIFICATE-----"""
CA_SHA256 = hashlib.sha256(base64.b64decode("".join(CA_PEM.splitlines()[1:-1]))).hexdigest()


MANIFEST = """PackageIdentifier: Example.Tool
PackageVersion: 2.5.0
PackageName: Example Tool (fr)
Publisher: "Example \\xA9 Corp"
ShortDescription: Un outil
  sur deux lignes
Tags:
- outil
- exemple
Installers:
- Architecture: x86
  InstallerType: nullsoft
  InstallerUrl: https://example.com/tool-x86.exe
  InstallerSha256: 1111111111111111111111111111111111111111111111111111111111111111
- Architecture: x64
  InstallerType: inno
  Scope: machine
  InstallerUrl: https://example.com/tool%20setup-x64.exe
  InstallerSha256: 2222222222222222222222222222222222222222222222222222222222222222
  InstallerSwitches:
    Custom: /MERGETASKS=!desktopicon
- Architecture: arm64
  InstallerType: wix
  InstallerUrl: https://example.com/tool-arm64.msi
  InstallerSha256: 3333333333333333333333333333333333333333333333333333333333333333
ManifestType: merged
"""


class TestWinget(FleetTest):
    def test_verified_logos_are_cached_and_corrupt_images_are_rejected(self):
        image = b"\x89PNG\r\n\x1a\n" + b"test image"
        sha = hashlib.sha256(image).hexdigest()
        doc = {"Icons": [{"IconFileType": "png", "IconSha256": sha,
                          "IconUrl": f"https://cdn.winget.microsoft.com/icons/{sha}.png"}]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(winget, "INDEX_DIR", tmp), \
                mock.patch.object(winget, "manifest", return_value=doc) as manifest, \
                mock.patch.object(winget, "_fetch", return_value=image) as fetch:
            r = self.admin.c.get("/windows-apps/icons/Example.Tool")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.mimetype, "image/png")
            self.assertEqual(r.get_data(), image)
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            r.close()
            r = self.admin.c.get("/windows-apps/icons/Example.Tool")
            self.assertEqual(r.get_data(), image)
            r.close()
            self.assertEqual((manifest.call_count, fetch.call_count), (1, 1))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(winget, "INDEX_DIR", tmp), \
                mock.patch.object(winget, "manifest", return_value=doc), \
                mock.patch.object(winget, "_fetch", return_value=b"<html>not an icon</html>"):
            self.assertEqual(self.admin.c.get("/windows-apps/icons/Example.Tool").status_code, 204)

    def test_missing_logo_is_cached_and_a_letter_is_kept_in_the_page(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(winget, "INDEX_DIR", tmp), \
                mock.patch.object(winget, "manifest", return_value={}) as manifest:
            for _ in range(2):
                self.assertEqual(self.admin.c.get("/windows-apps/icons/Example.Tool").status_code, 204)
            self.assertEqual(manifest.call_count, 1)
        with mock.patch.object(winget, "browse", return_value=([{"id": "Example.Tool", "name": "Example", "version": "1"}], 1, 1, 1)):
            page = self.admin.c.get("/windows-apps/store").get_data(as_text=True)
        self.assertIn('class="app-logo-initial">E</span>', page)
        self.assertIn('/windows-apps/icons/Example.Tool', page)

    def test_manifest_subset_is_parsed(self):
        doc = winget.parse_yaml(MANIFEST)
        self.assertEqual(doc["Publisher"], "Example © Corp")
        self.assertEqual(doc["ShortDescription"], "Un outil sur deux lignes")
        self.assertEqual(doc["Tags"], ["outil", "exemple"])
        self.assertEqual(doc["Installers"][1]["InstallerSwitches"], {"Custom": "/MERGETASKS=!desktopicon"})

    def test_installer_choice_prefers_x64_machine_and_silent_options(self):
        inst = winget.choose_installer(winget.parse_yaml(MANIFEST))
        self.assertEqual(inst["url"], "https://example.com/tool%20setup-x64.exe")
        self.assertEqual(inst["kind"], "exe")
        self.assertEqual(inst["args"], "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /ALLUSERS /MERGETASKS=!desktopicon")
        no_silent = MANIFEST.replace("InstallerType: inno", "InstallerType: exe").replace("InstallerType: nullsoft", "InstallerType: zip")
        with self.assertRaises(ValueError):
            winget.choose_installer(winget.parse_yaml(no_silent))

    def test_import_creates_a_detectable_entry_and_checks_the_installer_hash(self):
        with mock.patch.object(winget, "manifest", return_value=winget.parse_yaml(MANIFEST)), \
                mock.patch("loco.winapps.start_fetch") as fetch:
            r = self.admin.post("/windows-apps/winget/add", {"id": "Example.Tool"}, page="/windows-apps")
        self.assertEqual(r.status_code, 302)
        with transaction() as conn:
            row = conn.execute("SELECT * FROM win_apps WHERE winget_id='Example.Tool'").fetchone()
        self.assertEqual((row["name"], row["version"], row["detect"], row["kind"]),
                         ("Example Tool (fr)", "2.5.0", "Example Tool", "exe"))
        kwargs = fetch.call_args.kwargs
        self.assertEqual(kwargs["expected_sha256"], "2" * 64)
        self.assertEqual(kwargs["filename"], "tool_setup-x64.exe")

    def test_reimport_does_not_duplicate_or_download_again(self):
        with mock.patch.object(winget, "manifest", return_value=winget.parse_yaml(MANIFEST)), \
                mock.patch("loco.winapps.start_fetch") as fetch:
            for _ in range(2):
                self.admin.post("/windows-apps/winget/add", {"id": "Example.Tool"}, page="/windows-apps")
            self.assertEqual(fetch.call_count, 1)
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM win_apps WHERE winget_id='Example.Tool'").fetchone()[0], 1)


class TestSoftwareStore(FleetTest):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = os.path.join(tmp.name, "index.db")
        with sqlite3.connect(self.index) as conn:
            conn.executescript("CREATE TABLE ids (id TEXT); CREATE TABLE names (name TEXT); "
                               "CREATE TABLE versions (version TEXT); CREATE TABLE monikers (moniker TEXT); "
                               "CREATE TABLE manifest (id INTEGER, name INTEGER, version INTEGER, moniker INTEGER, "
                               "pathpart INTEGER, hash BLOB);")
            for i, package in enumerate(["7zip.7zip", "Example.Tool"] + [f"Vendor.App{n:02}" for n in range(25)], 1):
                conn.execute("INSERT INTO ids VALUES (?)", (package,))
                for version in ("2.9", "2.10"):
                    n = conn.execute("INSERT INTO names VALUES (?)", (package + " " + version,)).lastrowid
                    v = conn.execute("INSERT INTO versions VALUES (?)", (version,)).lastrowid
                    m = conn.execute("INSERT INTO monikers VALUES (?)", (package,)).lastrowid
                    conn.execute("INSERT INTO manifest VALUES (?,?,?,?,0,NULL)", (i, n, v, m))
        patch = mock.patch.object(winget, "refresh_index", return_value=self.index)
        patch.start()
        self.addCleanup(patch.stop)

    def test_browsing_pages_by_application_and_chooses_the_latest_version(self):
        results, total, page, pages = winget.browse(size=24)
        self.assertEqual((len(results), total, page, pages), (24, 27, 1, 2))
        self.assertTrue(all(r["version"] == "2.10" for r in results))
        second, total, page, pages = winget.browse(page=999)
        self.assertEqual((len(second), page, pages), (3, 2, 2))
        self.assertFalse({r["id"] for r in results} & {r["id"] for r in second})
        self.assertEqual(winget.browse(category="outils")[1], 1)
        self.assertEqual(winget.browse(query="%_")[1], 0)

    def test_store_and_details_use_real_index_data_and_require_an_admin(self):
        page = self.admin.c.get("/windows-apps/store?q=Example").get_data(as_text=True)
        self.assertIn("Example.Tool", page)
        self.assertIn("2.10", page)
        with mock.patch.object(winget, "manifest", return_value=winget.parse_yaml(MANIFEST)):
            page = self.admin.c.get("/windows-apps/store/Example.Tool").get_data(as_text=True)
        self.assertIn("Un outil sur deux lignes", page)
        self.assertIn("Ajouter à loco", page)
        with transaction() as conn:
            from loco import auth
            if not conn.execute("SELECT 1 FROM users WHERE username='lecteur-store'").fetchone():
                auth.create_user(conn, "lecteur-store", "Lecteur-Store-2026", "viewer", must_change=False)
        viewer = fixture.Browser()
        viewer.login("lecteur-store", "Lecteur-Store-2026")
        self.assertEqual(viewer.c.get("/windows-apps/store").status_code, 403)
        self.assertEqual(viewer.c.get("/windows-apps/store/Example.Tool").status_code, 403)

    def test_store_list_adds_in_place_and_flags_known_or_outdated_software(self):
        with transaction() as conn:
            conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect, winget_id) "
                         "VALUES ('outil', 'Example Tool', '2.0.0', 'exe', '/S', 'tool.exe', ?, 'ready', '', 'Example.Tool')",
                         ("d" * 64,))
        page = self.admin.c.get("/windows-apps/store?q=Vendor.App0").get_data(as_text=True)
        self.assertIn('name="retour" value="store"', page)
        self.assertIn('<input type="hidden" name="q" value="Vendor.App0">', page)
        page = self.admin.c.get("/windows-apps/store?q=Example").get_data(as_text=True)
        self.assertIn("dans loco", page)
        self.assertNotIn('value="Example.Tool"', page)                      # déjà présent : pas de bouton Ajouter
        with transaction() as conn:
            known = conn.execute("SELECT * FROM win_apps WHERE slug='outil'").fetchone()
        with mock.patch.object(winget, "import_package", return_value=known):
            r = self.admin.post("/windows-apps/winget/add", {"id": "Example.Tool", "retour": "store", "q": "Example"},
                                page="/windows-apps/store")
            self.assertTrue(r.headers["Location"].endswith("/windows-apps/store?q=Example"))
            r = self.admin.post("/windows-apps/winget/add", {"id": "Example.Tool"}, page="/windows-apps/store")
            self.assertTrue(r.headers["Location"].endswith("/windows-apps/software/outil"))
        with mock.patch.object(winget, "manifest", return_value=winget.parse_yaml(MANIFEST)):
            page = self.admin.c.get("/windows-apps/store/Example.Tool").get_data(as_text=True)
        self.assertIn("Le catalogue local a la version 2.0.0 ; le centre de logiciels propose 2.5.0", page)
        self.assertIn("Voir dans le catalogue local", page)
        self.assertNotIn("Ajouter à loco</button>", page)

    def test_offline_store_can_read_the_last_valid_index(self):
        with mock.patch.object(winget, "INDEX", self.index), \
                mock.patch.object(winget, "refresh_index", side_effect=OSError("hors ligne")):
            self.assertEqual(winget.browse(query="Example")[1], 1)


class TestLinuxInventory(FleetTest):
    """Postes Linux : paquets, applications Flatpak et caractéristiques, stockés à part et affichés sur la fiche."""

    FULL = {
        "updates": [{"name": "curl", "version": "8.14.1", "security": True}],
        "flatpak": 0,
        "packages": [
            {"name": "bash", "version": "5.2-2", "arch": "amd64", "manual": True, "size": 1843200},
            {"name": "curl", "version": "8.13", "arch": "amd64", "manual": True, "size": 500000},
            {"name": "libc6", "version": "2.37-1", "arch": "amd64", "manual": False, "size": 12288000},
        ],
        "flatpaks": [{"id": "org.mozilla.firefox", "name": "Firefox", "version": "123.0",
                      "branch": "stable", "origin": "flathub"}],
        "system": {"kernel": "6.1.0-18-amd64", "arch": "x86_64", "cpu": "Intel Xeon", "cores": 4,
                   "memory": 8 * 1024 ** 3, "memory_available": 4 * 1024 ** 3, "disk": 50 * 1024 ** 3,
                   "disk_free": 30 * 1024 ** 3, "boot": 1700000000, "virtualization": "kvm"},
    }

    def soft(self, uid):
        with transaction() as conn:
            row = conn.execute("SELECT data FROM device_software WHERE device_id=(SELECT id FROM devices WHERE uid=?)",
                               (uid,)).fetchone()
        return json.loads(row["data"]) if row else None

    def test_packages_are_stored_apart_and_shown_on_the_device_page(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        a.checkin(self.FULL)
        data = self.soft(a.uid)
        self.assertEqual(len(data["packages"]), 3)
        self.assertEqual(data["system"]["virtualization"], "kvm")
        self.assertNotIn("packages", json.loads(device(a.uid)["inventory"]))     # inventaire du parc : sans les paquets
        page = self.admin.c.get(f"/fleet/{device(a.uid)['id']}").get_data(as_text=True)
        self.assertIn("Chargement des paquets…", page)                             # liste envoyée à l'ouverture de l'onglet
        page = self.admin.c.get(f"/fleet/{device(a.uid)['id']}", headers={"X-Loco-Zones": "lazy-paquets"}).get_data(as_text=True)
        self.assertIn('data-tab="paquets"', page)
        self.assertIn('data-tab="flatpak"', page)
        self.assertIn("libc6", page)
        self.assertIn("Firefox", page)
        self.assertIn("Intel Xeon", page)
        self.assertIn("dépendance", page)                                        # libc6 : pas installé volontairement
        self.assertIn("→ 8.14.1", page)                                          # curl : version candidate en vis-à-vis
        self.assertIn('data-update="1"', page)

    def test_windows_devices_have_no_package_tab(self):
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        a.checkin({"updates": [], "apps": [{"name": "7-Zip", "version": "24.09"}]})
        self.assertIsNone(self.soft(a.uid))
        page = self.admin.c.get(f"/fleet/{device(a.uid)['id']}").get_data(as_text=True)
        self.assertNotIn('data-tab="paquets"', page)

    def test_windows_driver_updates_are_kept_and_tagged(self):
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        a.checkin({"updates": [
            {"name": "2024-05 Cumulative Update", "version": "KB5037771", "security": True},
            {"name": "NVIDIA Corporation - Display - 31.0.15.5222", "version": "", "driver": True},
        ]})
        inv = json.loads(device(a.uid)["inventory"])
        driver = next(u for u in inv["updates"] if "NVIDIA" in u["name"])
        self.assertTrue(driver["driver"])
        self.assertFalse(driver["security"])
        page = self.admin.c.get(f"/fleet/{device(a.uid)['id']}").get_data(as_text=True)
        self.assertIn("NVIDIA Corporation", page)
        self.assertIn(">pilote</span>", page)

    def test_oversized_inventory_is_capped(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        a.checkin({"updates": [],
                   "packages": [{"name": f"p{i}", "version": "1", "arch": "amd64", "manual": False, "size": 10}
                                for i in range(10050)],
                   "flatpaks": [{"id": f"org.x.A{i}", "name": "A", "version": "1"} for i in range(600)]})
        data = self.soft(a.uid)
        self.assertEqual(len(data["packages"]), 10000)
        self.assertEqual(len(data["flatpaks"]), 500)

    def test_a_later_scan_replaces_the_previous_inventory(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        a.checkin(self.FULL)
        a.checkin({"updates": [],
                   "packages": [{"name": "bash", "version": "5.2-3", "arch": "amd64", "manual": True, "size": 10}],
                   "system": {"kernel": "6.2"}})
        data = self.soft(a.uid)
        self.assertEqual(len(data["packages"]), 1)                               # remplacement, pas d'accumulation
        self.assertEqual(data["system"]["kernel"], "6.2")


class TestTrustBundle(FleetTest):
    """Faisceau d'autorités livré au check-in, seulement à l'agent qui ne l'a pas encore ; empreinte gardée par poste."""

    def setUp(self):
        super().setUp()
        os.makedirs(config.TLS_DIR, exist_ok=True)
        self.path = os.path.join(config.TLS_DIR, "trust.pem")
        with open(self.path, "w") as f:
            f.write("-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n")
        self.addCleanup(os.unlink, self.path)

    def test_bundle_is_sent_until_the_agent_reports_it(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        with open(self.path) as f:
            bundle = f.read()
        sha = hashlib.sha256(bundle.encode()).hexdigest()
        first = a.checkin().get_json()["trust"]
        self.assertEqual((first["sha256"], first["pem"]), (sha, bundle))
        later = a.post("/agent/api/checkin", dict(a.ident, trust=sha), a.token).get_json()["trust"]
        self.assertEqual(later, {"sha256": sha})                                  # déjà reçu : pas de nouvel envoi
        self.assertEqual(device(a.uid)["trust_sha256"], sha)


class TestSearchForUpdates(FleetTest):
    """L'agent cherche seul les mises à jour toutes les SCAN_HOURS heures et après chaque action ; le bouton
    « Rechercher les mises à jour » reste là, au cas où, sur la fiche comme pour les postes cochés de Mon parc."""

    def scans(self, dev_id):
        with transaction() as conn:
            return [r[0] for r in conn.execute("SELECT state FROM device_commands WHERE device_id=? AND action='scan'", (dev_id,))]

    def test_the_device_page_offers_it_and_says_when_it_is_under_way(self):
        agent = Agent(LINUX, "192.168.43.60"); agent.enroll(); agent.checkin()
        dev_id = device(agent.uid)["id"]
        page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertIn("Rechercher les mises à jour", page)
        self.assertIn('name="action" value="scan"', page)
        self.admin.post(f"/fleet/{dev_id}/action", {"action": "scan"}, page=f"/fleet/{dev_id}")
        self.assertEqual(self.scans(dev_id), ["queued"])
        page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertIn("Recherche en cours", page)
        self.assertNotIn('name="action" value="scan"', page)                 # pas deux fois

    def test_checked_devices_search_at_once_and_android_is_left_alone(self):
        linux = Agent(LINUX, "192.168.43.60"); linux.enroll(); linux.checkin()
        windows = Agent(WINDOWS, "192.168.43.50"); windows.enroll(); windows.checkin()
        ids = [device(a.uid)["id"] for a in (linux, windows)]
        with transaction() as conn:
            conn.execute("UPDATE devices SET os_family='android' WHERE id=?", (ids[1],))
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertIn('data-action="/fleet/scan-selected"', page)
        r = self.admin.post("/fleet/scan-selected", {"ids": [str(i) for i in ids]}, page="/fleet")
        self.assertEqual(r.get_json()["count"], 1)
        self.assertEqual((self.scans(ids[0]), self.scans(ids[1])), (["queued"], []))
        self.assertEqual(self.admin.post("/fleet/scan-selected", {"ids": [str(ids[0])]}, page="/fleet").get_json()["count"], 0)   # déjà demandée


class TestWuProxy(FleetTest):
    def setUp(self):
        super().setUp()
        from loco import features
        with transaction() as conn:                 # un test qui coupe la fonctionnalité ne déteint pas sur les suivants
            conn.execute("DELETE FROM settings WHERE key=?", (features.SETTING,))
        patcher = mock.patch.object(config, "WU_PROXY", True)               # serveur Linux avec Squid installé
        patcher.start()
        self.addCleanup(patcher.stop)
        self.win = Agent(WINDOWS, "192.168.43.50"); self.win.enroll()
        self.lin = Agent(LINUX, "192.168.43.60"); self.lin.enroll()

    def test_proxy_directive_on_by_default_off_when_feature_disabled(self):
        # Par défaut la fonctionnalité « Proxy Windows Update » est active → directive poussée aux postes Windows.
        directive = self.win.checkin().get_json()["wu_proxy"]
        self.assertEqual(directive["port"], int(config.WU_PROXY_PORT))
        self.assertTrue(directive["host"])
        self.assertIn("<local>", directive["bypass"])
        self.assertEqual(directive["mode"], "all")                             # l'agent en tire ses messages
        self.assertNotIn("wu_proxy", self.lin.checkin().get_json())            # Linux : pas de WinHTTP
        # Fonctionnalité coupée par le compte admin → directive fausse (l'agent retire le proxy).
        from loco import features
        with transaction() as conn:
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (features.SETTING, json.dumps(["wu_proxy"])))
        self.assertEqual(self.win.checkin().get_json()["wu_proxy"], False)

    def test_debian_devices_are_offered_the_https_repository_relay_only_when_the_proxy_relays_everything(self):
        """Dépôts HTTPS injoignables en direct (Zorin OS d'un réseau filtré) : le proxy de loco les relaie, comme
        squid-deb-proxy, mais seulement quand il relaie tout — en mode « Windows Update seulement », il les refuserait."""
        relay = self.lin.checkin().get_json()["apt_https_relay"]
        self.assertEqual(relay, {"host": config.HOST, "port": int(config.WU_PROXY_PORT)})
        self.assertNotIn("apt_https_relay", self.win.checkin().get_json())
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('wu_proxy_mode', 'wu')")
        self.addCleanup(self.forget_proxy_mode)
        self.assertIsNone(self.lin.checkin().get_json()["apt_https_relay"])     # l'agent retire le relais du poste
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='wu_proxy_mode'")
        with mock.patch.object(config, "WU_PROXY", False):
            self.assertIsNone(self.lin.checkin().get_json()["apt_https_relay"])

    @staticmethod
    def forget_proxy_mode():
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='wu_proxy_mode'")

    def test_no_proxy_is_pushed_when_squid_is_not_installed(self):
        # Installation --no-wu ou serveur loco sous Windows : jamais de proxy inexistant envoyé aux postes.
        with mock.patch.object(config, "WU_PROXY", False):
            self.assertEqual(self.win.checkin().get_json()["wu_proxy"], False)
            wu = self.admin.c.get("/windows-update").get_data(as_text=True)
            self.assertIn("Non disponible sur ce serveur", wu)
            self.assertNotIn("netsh winhttp set proxy", wu)
            self.assertNotIn("netsh winhttp set proxy", self.admin.c.get("/enrollment").get_data(as_text=True))

    def test_the_directive_points_windows_11_to_a_pac_served_over_http(self):
        """Windows 11 (moteur de Windows Update 1511) cherche ses services (SLS) par le proxy automatique et ignore le
        proxy WinHTTP : l'agent pose un PAC, téléchargé en HTTP (WinHTTP ne prend un PAC HTTPS que si le certificat
        est reconnu). Sans accès HTTP des postes, pas de PAC annoncé (l'agent le dit dans son rapport)."""
        with mock.patch.object(config, "HTTP_URL", "http://repo.test:8088"):
            self.assertEqual(self.win.checkin().get_json()["wu_proxy"]["pac"], "http://repo.test:8088/agent/wu.pac")
        with mock.patch.object(config, "HTTP_URL", ""):
            self.assertNotIn("pac", self.win.checkin().get_json()["wu_proxy"])

    def test_the_pac_sends_only_windows_update_to_loco_with_a_direct_fallback(self):
        """Ce PAC vaut pour tous les comptes du poste (réglage de la machine) : seul Windows Update passe par loco, avec
        repli direct si le proxy ne répond pas ; la navigation reste en direct. Public : Windows le lit sans session."""
        anonymous = fixture.loco.app.test_client()
        response = anonymous.get("/agent/wu.pac")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/x-ns-proxy-autoconfig")
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        pac = response.get_data(as_text=True)
        self.assertIn(f'return "PROXY {config.HOST}:{int(config.WU_PROXY_PORT)}; DIRECT";', pac)
        self.assertTrue(pac.rstrip().endswith('return "DIRECT";\n}'))
        domains = json.loads(re.search(r"var wu = (\[.*\]);", pac).group(1))
        self.assertIn("update.microsoft.com", domains)              # tas02.sls.update.microsoft.com, fe2cr…
        self.assertIn("windowsupdate.com", domains)
        self.assertIn('dnsDomainIs(host, "." + wu[i])', pac)          # sous-domaines seulement, pas « evilupdate… »
        # Proxy coupé (mode « Aucun proxy ») : un PAC encore en place sur un poste renvoie tout en direct.
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('wu_proxy_mode', 'off')")
        self.addCleanup(self.forget_proxy_mode)
        pac = anonymous.get("/agent/wu.pac").get_data(as_text=True)
        self.assertNotIn("PROXY", pac)
        self.assertIn('return "DIRECT";', pac)

    def test_the_pac_is_served_on_the_http_port(self):
        conf = (ROOT / "conf" / "nginx-portal-http.conf").read_text()
        self.assertIn(r"agent/(linux\.sh|windows\.ps1|wu\.pac|", conf)

    def test_squid_never_relays_to_the_server_itself(self):
        conf = (ROOT / "conf" / "squid-wu.conf").read_text()
        self.assertIn("127.0.0.0/8", conf)
        self.assertIn("169.254.0.0/16", conf)
        # Ce que le proxy relaie est décidé dans le fichier inclus, après le refus des destinations internes ;
        # le gabarit ne doit plus contenir d'autorisation inconditionnelle.
        self.assertLess(conf.index("http_access deny loco_forbidden_dst"),
                        conf.index("include /etc/squid/loco-destinations.conf"))
        self.assertNotIn("\nhttp_access allow loco_clients\n", conf)

    def destinations(self, mode):
        """Politique squid générée par loco-squid pour ce mode, comme à l'installation (sans toucher au système)."""
        from loco import wupdate
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        with mock.patch.object(config, "SQUID_DIR", os.path.join(work, "squid")):
            wupdate.write_squid_destinations(mode=mode)
            data = os.path.join(work, "squid", "destinations")
            conf = os.path.join(work, "loco-destinations.conf")
            open(os.path.join(work, "squid.conf"), "w").close()
            env = dict(os.environ, LOCO_STATE=work, LOCO_SQUID_OUT=conf,
                       LOCO_SQUID_CONF=os.path.join(work, "squid.conf"))
            done = subprocess.run(["sh", str(ROOT / "linux" / "bin" / "loco-squid")], env=env,
                                  capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            with open(data) as f, open(conf) as g:
                return f.read(), g.read()

    def test_the_proxy_relays_everything_by_default_and_caches_only_windows_update(self):
        """Le proxy WinHTTP d'un poste vaut pour tout Internet : ne relayer que Windows Update coupe le reste du
        poste, winget le premier (0x80072F19 mesuré en labo). Par défaut il relaie donc tout, et seul Windows
        Update passe par le cache."""
        from loco import wupdate
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='wu_proxy_mode'")
        self.assertEqual(wupdate.proxy_mode(), "all")
        data, conf = self.destinations(None)
        self.assertIn("mode=all\n", data)
        self.assertIn("http_access allow loco_clients\n", conf)
        self.assertNotIn("http_access deny loco_clients\n", conf)
        # Le cache reste réservé à Windows Update : lui seul est détourné vers nginx...
        self.assertIn("never_direct allow loco_cache_dom !CONNECT\n", conf)
        # ...et le proxy lui-même ne garde rien de ce qu'il relaie.
        self.assertIn("\ncache deny all\n", (ROOT / "conf" / "squid-wu.conf").read_text())

    def test_the_proxy_can_be_limited_to_windows_update(self):
        data, conf = self.destinations("wu")
        self.assertIn("mode=wu\n", data)
        listed = [line.split("=", 1)[1] for line in data.splitlines() if line.startswith("relay=")]
        for domain in config.DEFAULT_WU_DOMAINS + config.WU_PROXY_SERVICES:
            # Domaines du cache et services dont Windows Update a besoin, chacun couvert par la liste (un
            # sous-domaine d'un domaine déjà listé n'y est pas répété).
            self.assertTrue(any(domain == d or domain.endswith("." + d) for d in listed), domain)
        # Seuls les domaines de la page passent par le cache : nginx ne sait relayer que ceux-là.
        self.assertEqual([line.split("=", 1)[1] for line in data.splitlines() if line.startswith("cache=")],
                         config.DEFAULT_WU_DOMAINS)
        self.assertIn(".windowsupdate.com", conf)
        self.assertIn("http_access allow loco_clients loco_wu_dom\n", conf)
        self.assertIn("http_access deny loco_clients\n", conf)             # le reste du trafic des postes est refusé
        # Un seul cache pour ces domaines : nginx en local, jamais en direct, et squid n'en garde pas de copie.
        self.assertIn("cache_peer 127.0.0.1 parent 80 0 no-query no-digest originserver name=loco_wu\n", conf)
        self.assertIn("never_direct allow loco_cache_dom !CONNECT\n", conf)
        # Un service relayé mais absent du cache ne doit jamais être détourné vers nginx, qui le refuserait.
        cache_acl = [l for l in conf.splitlines() if l.startswith("acl loco_cache_dom")][0]
        self.assertNotIn(".update.microsoft.com", cache_acl)
        self.assertNotIn(".settings-win.data.microsoft.com", cache_acl)

    def test_the_proxy_never_cuts_what_windows_needs_to_know_it_is_online(self):
        """Régression 2.212.0 : le proxy refusait les adresses de test de connexion de Windows. Un poste qui ne
        peut plus les joindre se croit hors ligne et Windows Update renonce — alors que le proxy relayait bien
        Windows Update. Ces adresses doivent passer dans tous les modes, et rester dans les domaines redirigés."""
        for probe in ("www.msftconnecttest.com", "www.msftncsi.com"):
            self.assertIn(probe, config.DEFAULT_WU_DOMAINS)
        for mode in ("wu", "all"):
            with self.subTest(mode=mode):
                conf = self.destinations(mode)[1]
                for probe in (".msftconnecttest.com", ".msftncsi.com"):
                    self.assertIn(probe, conf)
        # Et ce que le client Windows Update consulte en plus des téléchargements.
        self.assertIn(".settings-win.data.microsoft.com", self.destinations("wu")[1])

    def test_domains_that_became_necessary_are_added_once_to_an_existing_list(self):
        from loco import wupdate
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work, True)
        path = os.path.join(work, "wu-domains.txt")
        with open(path, "w") as f:
            f.write("windowsupdate.com\ndl.delivery.mp.microsoft.com\n")       # liste d'avant la mise à jour
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='wu_domains_filled'")
        with mock.patch.object(config, "WU_DOMAINS_PATH", path):
            self.assertTrue(wupdate.fill_wu_domains())
            self.assertEqual(wupdate.read_wu_domains(),
                             ["windowsupdate.com", "dl.delivery.mp.microsoft.com",
                              "www.msftconnecttest.com", "www.msftncsi.com"])
            # Une seule fois : l'administrateur reste libre de les retirer ensuite.
            with open(path, "w") as f:
                f.write("windowsupdate.com\n")
            self.assertFalse(wupdate.fill_wu_domains())
            self.assertEqual(wupdate.read_wu_domains(), ["windowsupdate.com"])

    def test_all_traffic_mode_keeps_the_former_behaviour(self):
        data, conf = self.destinations("all")
        self.assertIn("mode=all\n", data)
        self.assertIn("http_access allow loco_clients\n", conf)
        self.assertNotIn("http_access deny loco_clients", conf)
        self.assertIn("never_direct allow loco_cache_dom !CONNECT\n", conf)   # le cache nginx reste le seul cache

    def test_what_the_proxy_refused_is_shown_per_device_and_domain(self):
        from loco import wupdate
        with transaction() as conn:            # des refus, il n'y en a que si le proxy est limité à Windows Update
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('wu_proxy_mode', 'wu')")
        published = {"denied": [{"client": "10.208.0.20", "host": "www.teamviewer.com", "count": 204, "at": 0},
                                {"client": "10.208.0.21", "host": "stats.g.doubleclick.net", "count": 3, "at": 0}],
                     "denied_total": 207}
        with mock.patch.object(wupdate, "proxy_refusals",
                               return_value={"rows": published["denied"], "total": 207, "hosts": 2}):
            page = self.admin.c.get("/windows-update").get_data(as_text=True)
        self.assertIn("Refusé par le proxy : 207 requêtes vers 2 domaines", page)
        self.assertIn("www.teamviewer.com", page)
        self.assertIn("10.208.0.21", page)

    def test_the_portal_chooses_what_the_proxy_relays(self):
        from loco import wupdate
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN ('features_disabled', 'wu_proxy_mode')")
        with mock.patch.object(wupdate, "write_squid_destinations") as written:
            page = self.admin.c.get("/windows-update").get_data(as_text=True)
            self.assertIn("Ce que le proxy relaie", page)
            self.assertIn('value="all" data-autosubmit checked', page)       # tout le trafic relayé par défaut
            self.assertEqual(self.admin.post("/windows-update/proxy", {"mode": "off"}).status_code, 302)
            self.assertEqual(wupdate.proxy_mode(), "off")
            self.assertEqual(self.win.checkin().get_json()["wu_proxy"], False)   # l'agent retire le proxy du poste
            self.assertEqual(written.call_args.kwargs, {"mode": "off"})
            self.assertEqual(self.admin.post("/windows-update/proxy", {"mode": "nawak"}).status_code, 400)
        self.assertIn("windows_update.proxy", self.admin.c.get("/log").get_data(as_text=True))

    def test_pages_show_the_manual_proxy_command(self):
        target = f"{config.HOST}:{config.WU_PROXY_PORT}"
        wu = self.admin.c.get("/windows-update").get_data(as_text=True)
        self.assertIn("netsh winhttp set proxy", wu)
        self.assertIn(target, wu)
        self.assertIn("Diriger les postes vers le cache", wu)
        enroll = self.admin.c.get("/enrollment").get_data(as_text=True)
        self.assertIn("netsh winhttp set proxy", enroll)
        self.assertIn(target, enroll)


class TestScheduling(FleetTest):
    def setUp(self):
        super().setUp()
        with transaction() as conn:
            conn.execute("DELETE FROM schedules")
        self.a = Agent(LINUX, "192.168.43.60")
        self.a.enroll()
        self.dev = device(self.a.uid)["id"]

    def plan(self, **form):
        values = {"action": "update", "target": "selection", "device": str(self.dev), "recurrence": "once",
                  "start_date": (datetime.date.today() + datetime.timedelta(days=1)).isoformat(), "at_time": "02:00"}
        values.update(form)
        return self.admin.post("/fleet/schedules/save", values, page="/fleet/schedules")

    def due(self):
        past = (datetime.datetime.now() - datetime.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        with transaction() as conn:
            conn.execute("UPDATE schedules SET next_run=? WHERE next_run!=''", (past,))

    def schedule(self):
        with transaction() as conn:
            return conn.execute("SELECT * FROM schedules ORDER BY id DESC").fetchone()

    def test_occurrences_and_wording(self):
        from loco import schedules as sc
        wednesday = datetime.datetime(2026, 10, 21, 3, 0)                   # mercredi 21 octobre 2026, 03:00
        base = {"at_time": "02:00", "start_date": "2026-10-21", "weekdays": "", "monthday": 0}
        nxt = lambda **k: sc.next_occurrence(dict(base, **k), wednesday)
        self.assertEqual(nxt(recurrence="daily"), datetime.datetime(2026, 10, 22, 2, 0))
        self.assertEqual(nxt(recurrence="weekly", weekdays="1,3"), datetime.datetime(2026, 10, 22, 2, 0))   # jeudi
        self.assertEqual(nxt(recurrence="weekly", weekdays="1"), datetime.datetime(2026, 10, 27, 2, 0))     # mardi suivant
        self.assertEqual(nxt(recurrence="monthly", monthday=31), datetime.datetime(2026, 10, 31, 2, 0))
        self.assertEqual(sc.next_occurrence(dict(base, recurrence="monthly", monthday=31), datetime.datetime(2026, 11, 1)),
                         datetime.datetime(2026, 11, 30, 2, 0))                # dernier jour d'un mois de 30 jours
        self.assertIsNone(nxt(recurrence="once"))                              # 02:00 déjà passé ce jour-là
        self.assertEqual(sc.describe(dict(base, recurrence="weekly", weekdays="1,3")), "Chaque mardi et jeudi à 02:00")
        self.assertEqual(sc.describe(dict(base, recurrence="weekly", weekdays="0,1,2,3,4")), "Du lundi au vendredi à 02:00")
        self.assertEqual(sc.describe(dict(base, recurrence="monthly", monthday=1)), "Le 1er de chaque mois à 02:00")
        self.assertEqual(sc.describe(dict(base, recurrence="monthly", monthday=31)), "Le dernier jour de chaque mois à 02:00")

    def test_one_shot_update_runs_when_due_then_finishes(self):
        self.assertEqual(self.plan().status_code, 302)
        s = self.schedule()
        self.assertEqual((s["action"], s["recurrence"]), ("update", "once"))
        self.assertTrue(s["next_run"])
        self.assertEqual(self.a.checkin().get_json()["commands"], [])            # pas avant l'heure
        self.due()
        self.assertEqual([c["action"] for c in self.a.checkin().get_json()["commands"]], ["update"])
        s = self.schedule()
        self.assertEqual((s["next_run"], s["last_result"]), ("", "1 poste"))  # terminée
        self.assertIn("Terminée", self.admin.c.get("/fleet/schedules").get_data(as_text=True))

    def test_recurring_schedule_advances_without_piling_up_missed_runs(self):
        self.plan(recurrence="weekly", weekdays=["1", "3"], start_date=datetime.date.today().isoformat())
        self.due()
        self.assertEqual([c["action"] for c in self.a.checkin().get_json()["commands"]], ["update"])
        self.assertEqual(self.a.checkin().get_json()["commands"], [])            # une seule fois par occurrence
        s = self.schedule()
        self.assertGreater(s["next_run"], datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        page = self.admin.c.get(f"/fleet/{self.dev}").get_data(as_text=True)    # fiche : planifications du poste
        self.assertIn("chaque mardi et jeudi à 02:00", page)
        self.assertIn('id="plan-update"', page)

    def test_a_planned_reboot_runs_when_due(self):
        self.assertEqual(self.plan(action="reboot").status_code, 302)
        s = self.schedule()
        self.assertEqual((s["action"], s["params"]), ("reboot", "{}"))
        self.assertEqual(self.a.checkin().get_json()["commands"], [])            # pas avant l'heure
        self.due()
        self.assertEqual([c["action"] for c in self.a.checkin().get_json()["commands"]], ["reboot"])
        self.assertEqual(self.schedule()["last_result"], "1 poste")
        page = self.admin.c.get("/fleet/schedules").get_data(as_text=True)
        self.assertIn("Redémarrage", page)

    def test_the_device_page_offers_reboot_next_to_update_with_its_planner(self):
        page = self.admin.c.get(f"/fleet/{self.dev}").get_data(as_text=True)
        actions = page[page.index('class="device-actions"'):page.index('<details class="menu">')]
        self.assertIn('value="reboot"', actions)                                 # à côté de « Mettre à jour »
        self.assertIn('data-open="#plan-reboot"', actions)
        self.assertIn('id="plan-reboot"', page)
        menu = page[page.index('<details class="menu">'):page.index("</details>", page.index('<details class="menu">'))]
        self.assertNotIn('value="reboot"', menu)                                 # plus dans « Plus »

    def test_rebooting_several_devices_needs_the_whole_fleet_right(self):
        import test_permissions
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        rebooter = test_permissions.TestPermissions.browser(
            self, "plan-reboot", test_permissions.TestPermissions.profile(self, "plan-reboot", {"fleet.reboot"}))
        tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        r = rebooter.post("/fleet/schedules/save", {"action": "reboot", "target": "all", "recurrence": "once",
                          "at_time": "02:00", "start_date": tomorrow}, page="/account")
        self.assertEqual(r.status_code, 403)
        r = rebooter.post("/fleet/schedules/save", {"action": "reboot", "target": "selection", "device": str(self.dev),
                          "recurrence": "once", "at_time": "02:00", "start_date": tomorrow}, page="/account")
        self.assertEqual(r.status_code, 302)
        updater = test_permissions.TestPermissions.browser(
            self, "plan-maj", test_permissions.TestPermissions.profile(self, "plan-maj", {"fleet.update"}))
        r = updater.post("/fleet/schedules/save", {"action": "reboot", "target": "selection", "device": str(self.dev),
                         "recurrence": "once", "at_time": "02:00", "start_date": tomorrow}, page="/account")
        self.assertEqual(r.status_code, 403)                                   # redémarrer : son propre droit

    def test_invalid_plans_create_nothing(self):
        yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        self.plan(start_date=yesterday)                                        # instant passé
        self.plan(recurrence="weekly")                                         # aucun jour choisi
        self.plan(at_time="25:00")
        self.plan(target="selection", device="")                               # aucune cible
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0], 0)

    def test_pause_resume_and_delete(self):
        self.plan(recurrence="daily", start_date=datetime.date.today().isoformat())
        sid = self.schedule()["id"]
        self.admin.post(f"/fleet/schedules/{sid}/pause", {}, page="/fleet/schedules")
        self.due()
        self.assertEqual(self.a.checkin().get_json()["commands"], [])            # en pause : rien n'est envoyé
        self.admin.post(f"/fleet/schedules/{sid}/pause", {}, page="/fleet/schedules")
        s = self.schedule()
        self.assertEqual(s["enabled"], 1)
        self.assertGreater(s["next_run"], datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))   # pas de rattrapage
        self.admin.post(f"/fleet/schedules/{sid}/delete", {}, page="/fleet/schedules")
        self.assertIsNone(self.schedule())

    def test_rights_follow_the_planned_action(self):
        import test_permissions
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        viewer = test_permissions.TestPermissions.browser(
            self, "plan-lecture", test_permissions.TestPermissions.profile(self, "plan-lecture", {"fleet.view"}))
        self.assertEqual(viewer.c.get("/fleet/schedules").status_code, 200)
        self.assertEqual(viewer.post("/fleet/schedules/save", {"action": "update", "target": "all",
                                     "recurrence": "daily", "at_time": "02:00",
                                     "start_date": datetime.date.today().isoformat()}, page="/account").status_code, 403)
        single = test_permissions.TestPermissions.browser(
            self, "plan-poste", test_permissions.TestPermissions.profile(self, "plan-poste", {"fleet.update"}))
        r = single.post("/fleet/schedules/save", {"action": "update", "target": "all", "recurrence": "daily",
                        "at_time": "02:00", "start_date": datetime.date.today().isoformat()}, page="/account")
        self.assertEqual(r.status_code, 403)                                   # tout le parc : droit « tout le parc »

    def test_whoever_edits_a_schedule_answers_for_it(self):
        import test_permissions
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        self.plan(recurrence="daily", start_date=datetime.date.today().isoformat())
        sid = self.schedule()["id"]
        editor = test_permissions.TestPermissions.browser(
            self, "plan-editeur", test_permissions.TestPermissions.profile(self, "plan-editeur", {"fleet.update"}))
        r = editor.post(f"/fleet/schedules/{sid}/save", {"action": "update", "target": "selection",
                        "device": str(self.dev), "recurrence": "daily", "at_time": "03:00",
                        "start_date": datetime.date.today().isoformat()}, page="/account")
        self.assertEqual(r.status_code, 302)
        s = self.schedule()
        self.assertEqual((s["created_by"], s["at_time"]), ("perm-plan-editeur", "03:00"))   # droits revérifiés pour lui

    def test_queued_command_can_be_cancelled_before_it_is_sent(self):
        r = self.admin.post(f"/fleet/{self.dev}/action", {"action": "update"}, page=f"/fleet/{self.dev}")
        self.assertEqual(r.status_code, 302)
        with transaction() as conn:
            cid = conn.execute("SELECT id FROM device_commands WHERE device_id=?", (self.dev,)).fetchone()[0]
        self.assertEqual(self.admin.post(f"/fleet/{self.dev}/cancel/{cid}", {}, page=f"/fleet/{self.dev}").status_code, 302)
        self.assertEqual(self.a.checkin().get_json()["commands"], [])
        self.assertEqual(self.admin.post(f"/fleet/{self.dev}/cancel/{cid}", {}, page=f"/fleet/{self.dev}").status_code, 404)


class TestSearch(FleetTest):
    def test_devices_appear_in_the_command_palette(self):
        Agent(WINDOWS, "192.168.43.50").enroll()
        Agent(LINUX, "192.168.43.60").enroll()
        data = self.admin.c.get("/fleet/search.json").get_json()
        by_name = {d["title"]: d for d in data["devices"]}
        self.assertIn("pc-compta", by_name)
        self.assertIn("srv-web", by_name)
        self.assertIn("192.168.43.60", by_name["srv-web"]["sub"])
        self.assertRegex(by_name["srv-web"]["href"], r"^/fleet/\d+$")


class TestUpdateSelected(FleetTest):
    def test_queues_update_only_for_selected_active_devices(self):
        Agent(WINDOWS, "192.168.43.50").enroll()
        Agent(LINUX, "192.168.43.60").enroll()
        with transaction() as conn:
            ids = {r["hostname"]: r["id"] for r in conn.execute("SELECT id, hostname FROM devices")}
        r = self.admin.post("/fleet/update-selected", {"ids": [str(ids["pc-compta"])]}, page="/fleet")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["ok"], True)
        with transaction() as conn:
            queued = {row[0] for row in conn.execute("SELECT device_id FROM device_commands WHERE action='update' AND state='queued'")}
        self.assertIn(ids["pc-compta"], queued)
        self.assertNotIn(ids["srv-web"], queued)

    def test_empty_selection_is_rejected(self):
        self.assertEqual(self.admin.post("/fleet/update-selected", {}, page="/fleet").status_code, 400)


class TestRename(FleetTest):
    def test_custom_name_is_shown_set_cleared_and_searchable(self):
        a = Agent(dict(LINUX, hostname="srv-07"), "192.168.43.61")
        a.enroll()
        dev_id = device(a.uid)["id"]
        self.admin.post(f"/fleet/{dev_id}/rename", {"label": "  Poste de Nina  "}, page=f"/fleet/{dev_id}")
        self.assertEqual(device(a.uid)["label"], "Poste de Nina")           # espaces normalisés
        card = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertIn("Poste de Nina", card)                                # nom personnalisé en titre
        self.assertIn("srv-07", card)                                       # nom d'hôte toujours visible
        listing = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertIn("Poste de Nina", listing)
        found = self.admin.c.get("/fleet?q=nina").get_data(as_text=True)    # cherchable par le nom personnalisé
        self.assertIn(f"/fleet/{dev_id}", found)
        self.admin.post(f"/fleet/{dev_id}/rename", {"label": "   "}, page=f"/fleet/{dev_id}")
        self.assertEqual(device(a.uid)["label"], "")                        # vidé → retour au nom d'hôte
        self.assertIn("srv-07", self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True))


class TestAdaptiveContact(FleetTest):
    def test_interval_is_short_when_active_and_calm_at_rest(self):
        a = Agent(dict(LINUX), "192.168.43.62")
        a.enroll()
        rest = a.checkin({"updates": [], "packages": [], "flatpaks": [], "system": {}}).get_json()
        self.assertEqual(rest["interval"], fleet.CHECKIN)                 # inventaire complet posé, rien à faire → repos
        dev = device(a.uid)
        self.admin.post(f"/fleet/{dev['id']}/action", {"action": "scan"}, page=f"/fleet/{dev['id']}")
        active = a.checkin().get_json()
        self.assertEqual(active["interval"], fleet.ACTIVE_INTERVAL)       # commande transmise → contacts rapprochés
        self.assertTrue(active["commands"])

    def test_partial_inventory_populates_without_counting_and_keeps_commands(self):
        a = Agent(dict(LINUX), "192.168.43.65")
        a.enroll()
        dev = device(a.uid)
        self.admin.post(f"/fleet/{dev['id']}/action", {"action": "scan"}, page=f"/fleet/{dev['id']}")
        ans = a.checkin({"partial": True, "packages": [{"name": "vim", "version": "2:9", "arch": "amd64", "manual": True, "size": 0}],
                         "system": {"cpu": "x86"}}).get_json()
        self.assertEqual(ans["commands"], [])                            # inventaire partiel : aucune commande consommée
        self.assertFalse(device(a.uid)["last_scan"])                     # voyant encore « inventaire en cours »
        self.assertEqual(status_of(a.uid)[0], "grey")
        with transaction() as conn:
            soft = json.loads(conn.execute("SELECT data FROM device_software WHERE device_id=?", (dev["id"],)).fetchone()["data"])
            self.assertEqual(soft["packages"][0]["name"], "vim")         # fiche peuplée tout de suite
            self.assertEqual(conn.execute("SELECT state FROM device_commands WHERE device_id=?", (dev["id"],)).fetchone()[0], "queued")
        full = a.checkin({"updates": [], "packages": [], "flatpaks": [], "system": {}}).get_json()
        self.assertTrue(full["commands"])                               # contact complet : la commande part
        self.assertTrue(device(a.uid)["last_scan"])                     # et le comptage est posé


class TestFleetListWithoutInventory(FleetTest):
    """La liste du parc ne relit l'inventaire d'un poste (un bloc JSON de dizaines de Kio) et ne refait la comparaison
    avec le catalogue que lorsque cet inventaire ou le catalogue a changé."""

    FETCH = {"X-Requested-With": "fetch"}

    def catalog(self, version="26.04"):
        with transaction() as conn:
            conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect) "
                         "VALUES ('7-zip', '7-Zip', ?, 'msi', '/qn', '7z.msi', ?, 'ready', '')", (version, "a" * 64))

    def test_prepared_matching_follows_the_reference_rule(self):
        patterns = ["7-Zip", "Git", "VLC", "VLC*", "Notepad++", "Mozilla Firefox", "  Python  ", "git?", "[gG]it", "", "Node.js"]
        names = ["7-Zip 26.04 (x64 edition)", "7-Zip", "7-ZipExtra", "Git", "Git Extensions", "Git - 2.47", "Git v2", "git2",
                 "VLC media player", "Notepad++ (64-bit x64)", "Notepad++", "Mozilla Firefox (x64 fr)", "Python 3.13.1 (64-bit)",
                 "Python x64", "Python x644", "Python 32-bit", "Pythonista", " Git ", "", "Node.js 22", "Node.jsx"]
        for pattern in patterns:
            for name in names:
                self.assertEqual(fleet._matcher(pattern)(name.strip().lower()), fleet.matches(pattern, name), (pattern, name))
        apps = [{"slug": f"s{i}", "name": p, "detect": "", "version": "30.1"} for i, p in enumerate(patterns) if p.strip()]
        inventory = {"apps": [{"name": n, "version": "24.09"} for n in names] + ["invalide", {"version": "1"}]}
        found = {a["slug"]: (version, outdated) for a, version, outdated in fleet.catalog_state(inventory, apps)}
        for a in apps:
            versions = [s.get("version", "") for s in inventory["apps"] if isinstance(s, dict) and fleet.matches(a["name"], s.get("name"))]
            self.assertEqual(found[a["slug"]], ("24.09", True) if versions else ("", False), a["name"])

    def test_a_poll_does_not_reread_inventories_that_did_not_change(self):
        self.catalog()
        windows, linux = Agent(WINDOWS, "192.168.43.50"), Agent(LINUX, "192.168.43.60")
        for agent in (windows, linux):
            agent.enroll()
        windows.checkin({"updates": [], "apps": [{"name": "7-Zip 24.09 (x64 edition)", "version": "24.09.00.0"}]})
        linux.checkin({"updates": [], "warning": "Dépôt injoignable"})
        first = self.admin.c.get("/fleet", headers=self.FETCH).get_json()["signature"]
        with mock.patch.object(fleet, "inventory", wraps=fleet.inventory) as read, \
                mock.patch.object(fleet, "catalog_state", wraps=fleet.catalog_state) as compare:
            self.assertEqual(self.admin.c.get("/fleet", headers=self.FETCH).get_json()["signature"], first)
            page = self.admin.c.get("/fleet").get_data(as_text=True)
            self.assertEqual((read.call_count, compare.call_count), (0, 0))
        self.assertIn("1 logiciel à mettre à jour", page)                 # tiré du condensé gardé en mémoire
        self.assertIn("Dépôt injoignable", page)
        with fixture.loco.app.test_request_context():
            row = next(r for r in fleet._rows() if r["d"]["uid"] == windows.uid)
            self.assertNotIn("inventory", row["d"].keys())                # la liste ne charge plus la colonne
            self.assertEqual(fleet.inventory(row["d"])["apps"][0]["version"], "24.09.00.0")   # relue à la demande

    def test_a_new_inventory_or_a_new_catalog_version_is_seen_at_once(self):
        self.catalog("26.04")
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        a.checkin({"updates": [], "apps": [{"name": "7-Zip 26.04 (x64 edition)", "version": "26.04.00.0"}]})
        self.assertEqual(status_of(a.uid)[0], "green")
        with transaction() as conn:
            conn.execute("UPDATE win_apps SET version='27.00' WHERE slug='7-zip'")      # le catalogue avance
        self.assertEqual(status_of(a.uid), ("orange", "1 logiciel à mettre à jour"))
        before = device(a.uid)["inv_rev"]
        a.checkin({"updates": [], "apps": [{"name": "7-Zip 27.00 (x64 edition)", "version": "27.00.00.0"}]})
        self.assertGreater(device(a.uid)["inv_rev"], before)             # révision neuve à chaque inventaire
        self.assertEqual(status_of(a.uid)[0], "green")
        a.checkin({"updates": [], "apps": [], "error": "Windows Update injoignable"})
        self.assertEqual(status_of(a.uid), ("grey", "inventaire incomplet : Windows Update injoignable"))

    def test_a_device_enrolled_again_does_not_inherit_the_digest_of_the_deleted_one(self):
        a = Agent(LINUX, "192.168.43.60")
        a.enroll()
        a.checkin({"updates": [], "error": "apt-get update : aucun dépôt joignable"})
        self.assertIn("aucun dépôt joignable", status_of(a.uid)[1])
        with transaction() as conn:
            conn.execute("DELETE FROM devices")
        again = Agent(LINUX, "192.168.43.60", uid=a.uid)
        again.enroll()
        self.assertEqual(device(again.uid)["inv_rev"], 0)
        self.assertEqual(status_of(again.uid), ("grey", "inventaire en cours"))
        again.checkin({"updates": []})
        self.assertEqual(status_of(again.uid)[0], "green")

    def test_command_lookups_use_their_indexes(self):
        """Actions en cours de tout le parc, et dernière action terminée d'un poste : jamais un parcours de l'historique."""
        with transaction() as conn:
            def plan(sql, *args):
                return " / ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, args))
            active = plan("SELECT * FROM device_commands INDEXED BY device_commands_active "
                          "WHERE state IN ('queued', 'sent', 'running') ORDER BY id")
            self.assertIn("device_commands_active", active)
            last = plan("SELECT * FROM device_commands INDEXED BY device_commands_recent WHERE device_id=? "
                        "AND state IN ('success', 'failed') AND action != 'scan' ORDER BY id DESC LIMIT 1", 1)
            self.assertIn("device_commands_recent", last)
            self.assertNotIn("TEMP B-TREE", last)                         # pas de tri : remontée depuis la fin


class TestSelectionBar(FleetTest):
    """Barre des postes cochés dans Mon parc : nombre en clair, Redémarrer, options rangées dans « Plus »."""

    def test_reboot_the_selected_devices(self):
        agents = [Agent(LINUX, f"192.168.46.{i}") for i in (10, 11)] + [Agent(WINDOWS, "192.168.46.12")]
        for a in agents:
            a.enroll()
            a.checkin({"updates": [], "apps": []})
        ids = [device(a.uid)["id"] for a in agents]
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        bar = page[page.index("data-select-bar"):page.index('<div class="table-wrap">')]
        self.assertIn('data-action="/fleet/reboot-selected"', bar)
        self.assertIn("postes sélectionnés", bar)
        self.assertIn("Mettre à jour puis redémarrer si nécessaire", bar)
        self.assertNotIn("Exiger", bar)
        self.assertNotIn("data-select-reboot", bar)                            # plus de case à cocher isolée
        self.admin.post(f"/fleet/{ids[0]}/action", {"action": "reboot"}, page=f"/fleet/{ids[0]}")
        r = self.admin.post("/fleet/reboot-selected", {"ids": [str(i) for i in ids]}, page="/fleet")
        self.assertEqual((r.get_json()["count"], r.get_json()["skipped"]), (2, 1))   # le premier redémarre déjà
        with transaction() as conn:
            self.assertEqual(sorted(r[0] for r in conn.execute("SELECT device_id FROM device_commands WHERE action='reboot'")), sorted(ids))

    def test_needs_the_reboot_right(self):
        import test_permissions
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        a = Agent(LINUX, "192.168.46.13")
        a.enroll()
        updater = test_permissions.TestPermissions.browser(
            self, "maj-sel", test_permissions.TestPermissions.profile(self, "maj-sel", {"fleet.update"}))
        self.assertEqual(updater.post("/fleet/reboot-selected", {"ids": [str(device(a.uid)["id"])]}, page="/account").status_code, 403)
        page = updater.c.get("/fleet").get_data(as_text=True)
        self.assertNotIn("/fleet/reboot-selected", page)
        self.assertNotIn("Mettre à jour puis redémarrer si nécessaire", page)


DEBIAN12 = dict(LINUX, hostname="srv-ancien", os={"family": "debian", "name": "Debian GNU/Linux 12 (bookworm)"})
TRIXIE = {"kind": "debian", "version": "13", "codename": "trixie", "name": "Debian 13 (trixie)"}


class TestOsUpgrade(FleetTest):
    """Version majeure suivante du système : annoncée par l'inventaire, proposée « Mettre à jour vers … », envoyée seule."""

    def setUp(self):
        super().setUp()
        self.a = Agent(DEBIAN12, "192.168.45.10")
        self.a.enroll()
        self.a.checkin({"updates": [], "release": TRIXIE})
        self.dev = device(self.a.uid)["id"]

    def ask(self, browser=None):
        return (browser or self.admin).post(f"/fleet/{self.dev}/action", {"action": "os-upgrade"}, page=f"/fleet/{self.dev}")

    def command(self):
        with transaction() as conn:
            return conn.execute("SELECT * FROM device_commands WHERE action='os-upgrade' ORDER BY id DESC").fetchone()

    def test_the_device_and_the_list_offer_to_update_to_the_version_by_name(self):
        page = self.admin.c.get(f"/fleet/{self.dev}").get_data(as_text=True)
        self.assertIn("Mettre à jour vers Debian 13 (trixie)", page)               # étiquette et bouton
        self.assertIn('value="os-upgrade"', page)
        self.assertIn("passe ses dépôts à la nouvelle", page)
        self.assertNotIn("Nouvelle version disponible", page)
        listing = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertIn("Mettre à jour vers Debian 13 (trixie)", listing)
        self.assertIn("Mise à jour vers une nouvelle version", listing)             # filtre « Situation »
        self.assertIn("srv-ancien", self.admin.c.get("/fleet?voir=nouvelle-version").get_data(as_text=True))
        color, reason = status_of(self.a.uid)
        self.assertEqual(color, "green")                                            # une information, pas une alerte
        self.assertIn("mise à jour vers Debian 13 (trixie) possible", reason)

    def test_malformed_announcements_are_ignored(self):
        for bad in ({"kind": "debian", "version": "13", "name": "Debian 13"},       # sans nom de code
                    {"kind": "windows", "name": "Windows 11, version 25H2"},        # sans identifiant Windows Update
                    {"kind": "solaris", "version": "12"}, {"kind": "ubuntu", "version": "26.04; reboot"}, "13"):
            self.a.checkin({"updates": [], "release": bad})
            self.assertNotIn("release", fleet.inventory(device(self.a.uid)), bad)
        self.assertNotIn('value="os-upgrade"', self.admin.c.get(f"/fleet/{self.dev}").get_data(as_text=True))

    def test_needs_the_reboot_right_too(self):
        import test_permissions
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        updater = test_permissions.TestPermissions.browser(
            self, "maj-seule", test_permissions.TestPermissions.profile(self, "maj-seule", {"fleet.update"}))
        self.assertEqual(self.ask(updater).status_code, 403)
        self.assertIsNone(self.command())

    def test_sent_alone_with_its_target_then_holds_everything_until_the_reboot(self):
        self.assertEqual(self.ask().status_code, 302)
        self.assertEqual(json.loads(self.command()["params"]),
                         {"reboot": True, "kind": "debian", "version": "13", "name": "Debian 13 (trixie)"})
        self.admin.post(f"/fleet/{self.dev}/action", {"action": "scan"}, page=f"/fleet/{self.dev}")
        commands = self.a.checkin().get_json()["commands"]
        self.assertEqual([c["action"] for c in commands], ["os-upgrade"])         # seule dans sa réponse
        self.assertEqual(commands[0]["target"], TRIXIE)
        self.a.post("/agent/api/result", {"id": commands[0]["id"], "state": "running",
                                          "progress": {"step": "os_upgrade", "phase": "sources", "percent": 11}}, self.a.token)
        self.assertEqual(self.a.checkin().get_json()["commands"], [])               # rien d'autre pendant ce temps
        page = self.admin.c.get(f"/fleet/{self.dev}").get_data(as_text=True)
        self.assertIn("Mise à jour vers Debian 13 (trixie) en cours", page)
        self.assertIn("dépôts de la nouvelle version", page)                        # étape remontée par l’agent
        actions = page[page.index('class="device-actions"'):page.index('<details class="menu">')]
        self.assertNotIn('value="reboot"', actions)                                 # pas de redémarrage en plein milieu
        self.ask()                                                                  # déjà en cours : pas de second envoi
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM device_commands WHERE action='os-upgrade'").fetchone()[0], 1)
        self.a.result(commands[0]["id"], "success", "Passé à Debian GNU/Linux 13 (trixie). Redémarrage dans une minute.")
        self.assertTrue(device(self.a.uid)["reboot_pending"])                       # la suite attend le redémarrage
        self.assertEqual(self.a.checkin().get_json()["commands"], [])
        self.assertIn("Passé à Debian GNU/Linux 13 (trixie)", self.admin.c.get("/fleet/updates").get_data(as_text=True))

    def test_a_long_upgrade_is_not_cut_at_six_hours(self):
        self.ask()
        cmd_id = self.a.checkin().get_json()["commands"][0]["id"]
        self.a.result(cmd_id, "running")
        for hours, state in ((7, "running"), (25, "failed")):
            stamp = (datetime.datetime.now() - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
            with transaction() as conn:
                conn.execute("UPDATE device_commands SET sent_at=? WHERE id=?", (stamp, cmd_id))
                fleet.expire_commands(conn)
                self.assertEqual(conn.execute("SELECT state FROM device_commands WHERE id=?", (cmd_id,)).fetchone()[0], state)

    def test_waits_for_a_recent_agent_and_fails_if_the_version_is_no_longer_offered(self):
        self.ask()
        self.a.ident["agent_version"] = "2.170.0"
        self.assertEqual(self.a.checkin().get_json()["commands"], [])              # l'agent se met d'abord à jour
        self.assertEqual(self.command()["state"], "queued")
        self.a.ident["agent_version"] = config.VERSION
        self.assertEqual(self.a.checkin({"updates": []}).get_json()["commands"], [])   # plus proposée par le poste
        self.assertEqual(self.command()["state"], "failed")
        self.assertIn("n'est plus proposée", self.command()["output"])

    def test_windows_new_version_comes_from_windows_update(self):
        w = Agent(WINDOWS, "192.168.45.11")
        w.enroll()
        offer = {"kind": "windows", "name": "Windows 11, version 25H2", "id": "6f1c2a3b-1111-4222-8333-444455556666", "version": "25H2"}
        w.checkin({"updates": [], "apps": [], "release": offer})
        dev_id = device(w.uid)["id"]
        page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertIn("Mettre à jour vers Windows 11, version 25H2", page)
        self.assertIn("Windows Update propose cette nouvelle version", page)
        self.admin.post(f"/fleet/{dev_id}/action", {"action": "os-upgrade"}, page=f"/fleet/{dev_id}")
        target = w.checkin().get_json()["commands"][0]["target"]
        self.assertEqual(target, {"kind": "windows", "name": "Windows 11, version 25H2", "id": offer["id"], "version": "25H2"})


class TestStatusColour(FleetTest):
    """La couleur seule (vue d'ensemble, métriques) est toujours celle du voyant complet : à jour, quelques ou beaucoup
    de mises à jour, inventaire en erreur, jamais relevé, retrait demandé, échec de la dernière action."""

    def test_the_colour_alone_is_the_full_status_colour(self):
        from loco.db import transaction as tx
        cases = [{"updates": []}, {"updates": [{"name": "a", "version": "1", "security": True}]},
                 {"updates": [{"name": f"p{k}", "version": "1"} for k in range(12)]}, {"updates": [], "error": "dépôt injoignable"}]
        for k, inventory in enumerate(cases):
            agent = Agent(dict(LINUX, hostname=f"couleur-{k}"), f"192.168.43.{150 + k}")
            agent.enroll()
            agent.checkin(inventory)
        silent = Agent(dict(LINUX, hostname="jamais-releve"), "192.168.43.160")
        silent.enroll()
        with tx() as conn:
            first = conn.execute("SELECT id FROM devices ORDER BY id LIMIT 1").fetchone()[0]
            conn.execute("INSERT INTO device_commands (device_id, action, params, state, created_at, finished_at) "
                         "VALUES (?, 'update', '{}', 'failed', '2026-11-24 08:00:00', '2026-11-24 08:05:00')", (first,))
            conn.execute("UPDATE devices SET state='removing' WHERE hostname='couleur-3'")
        with fixture.loco.app.test_request_context("/"):
            from loco.db import db as current
            rows = current().execute("SELECT * FROM devices").fetchall()
            colours = {(fleet.status(r)[0], fleet.status_color(r)) for r in rows}
        self.assertTrue(all(full == alone for full, alone in colours), colours)
        self.assertGreaterEqual(len({full for full, _alone in colours}), 3)               # plusieurs couleurs essayées


if __name__ == "__main__":
    unittest.main()
