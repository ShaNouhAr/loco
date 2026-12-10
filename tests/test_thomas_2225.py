"""Retours de Thomas (2.225.0) : ressources de la liste (processeur Android lu par adb ou « n/d », relevé ancien daté),
versions du système (Windows Server, Debian, filtre « Système »), système et logiciels séparés (réglage par poste et
par groupe, blocage sur un seul poste, « Système seulement »), échecs de logiciels classés et espacés (installeur servi
par loco), actions interrompues (cause dite, reprise), canal distant des appareils Android suivi à part de leur
présence."""
import importlib.util
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import test_portal as fixture
from test_device_state_2223 import AndroidStateTest, METRICS
from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from test_fleet_pages import add_devices
from test_software_updates import SoftwareTest
from loco import adb, fleet, remote, software_failures
from loco.db import transaction

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GITHUB_FAILURE = ("ÉCHEC : Example.Tool : 0x80072eff : La connexion avec le serveur a été réinitialisée (0x80072EFF) — "
                  "téléchargement depuis github.com impossible : accès Internet du poste à vérifier (pare-feu, filtrage) "
                  "(réessayé à la prochaine mise à jour)")


def request():
    return fixture.loco.app.test_request_context("/", headers={"Accept-Language": "fr"})


def load_agent(name="loco_client_2225"):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "portal", "agents", "loco-client.py"))
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    return agent


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def write(path, value):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f)


def row_of(page, dev_id):
    start = page.index(f'href="/fleet/{dev_id}"')
    return page[start:page.index("</tr>", start)]


# --------------------------------------------------------------------------- 2. ressources

class TestResources(FleetTest):
    def test_a_stale_reading_is_greyed_and_dated(self):
        agent = Agent(dict(LINUX, hostname="thomas-voyage"), "192.168.43.91")
        agent.enroll()
        agent.post("/agent/api/checkin", dict(agent.ident, metrics={"cpu": 22.0, "mem_total": 100, "mem_used": 61,
                                                                    "disks": [{"mount": "/", "total": 100, "used": 70}]}), agent.token)
        dev = device(agent.uid)
        week_ago = time.time() - 7 * 86400
        with transaction() as conn:
            m = json.loads(dev["metrics"])
            m["at"] = int(week_ago)
            conn.execute("UPDATE devices SET metrics=?, last_seen=? WHERE id=?",
                         (json.dumps(m), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(week_ago)), dev["id"]))
        row = row_of(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"])
        self.assertIn('class="res stale"', row)
        self.assertIn('<span class="res-when">relevé le ' + time.strftime("%d/%m", time.localtime(week_ago)), row)
        self.assertIn("ces valeurs ne sont pas actuelles", row)

    def test_dumpsys_cpuinfo_gives_the_total(self):
        sample = ("Load: 6.37 / 6.25 / 6.09\nCPU usage from 66123ms to 6107ms ago (2026-12-10 21:10:01.123 to …):\n"
                  "  12% 1234/system_server: 7.1% user + 5% kernel\n27% TOTAL: 15% user + 10% kernel + 0.3% iowait\n")
        self.assertEqual(adb.parse_cpuinfo(sample), 27.0)
        self.assertEqual(adb.parse_cpuinfo("137.5% TOTAL: …"), 100.0)
        self.assertIsNone(adb.parse_cpuinfo("rien de lisible"))
        with mock.patch.dict(adb._CPU, {7: (12.5, time.time())}):
            self.assertEqual(adb.cpu_reading(7), 12.5)
        with mock.patch.dict(adb._CPU, {7: (12.5, time.time() - adb.CPU_FRESH - 1)}):
            self.assertIsNone(adb.cpu_reading(7))                         # trop ancienne : plus montrée


class TestAndroidCpu(AndroidStateTest):
    def test_the_cpu_read_through_adb_replaces_n_a(self):
        _agent, dev = self.phone(metrics=METRICS)
        row = row_of(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"])
        self.assertIn('<span class="res-v na">n/d</span>', row)
        with mock.patch.dict(adb._CPU, {dev["id"]: (42.0, time.time())}):
            row = row_of(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"])
            self.assertIn("Lu par adb", row)
            self.assertIn("42 %", row)
            self.assertNotIn("n/d", row)
            sheet = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
            self.assertIn("lu par adb", sheet)


# --------------------------------------------------------------------------- 3. versions du système

class TestOsVersions(FleetTest):
    def test_debian_tells_its_point_release(self):
        agent = load_agent()
        debian = {"PRETTY_NAME": "Debian GNU/Linux 13 (trixie)", "ID": "debian", "VERSION_ID": "13"}
        with mock.patch("builtins.open", mock.mock_open(read_data="13.2\n")):
            self.assertEqual(agent.os_name(debian), "Debian GNU/Linux 13.2 (trixie)")
        with mock.patch("builtins.open", mock.mock_open(read_data="trixie/sid\n")):     # version de test : laissée telle quelle
            self.assertEqual(agent.os_name(debian), "Debian GNU/Linux 13 (trixie)")
        ubuntu = {"PRETTY_NAME": "Ubuntu 24.04.3 LTS", "ID": "ubuntu", "VERSION_ID": "24.04"}
        self.assertEqual(agent.os_name(ubuntu), "Ubuntu 24.04.3 LTS")
        self.assertEqual(fleet.short_os("Debian GNU/Linux 13.2 (trixie)"), "Debian 13.2 (trixie)")

    def test_versions_for_the_filter(self):
        cases = {("windows", "Microsoft Windows 11 Professionnel 25H2 (10.0.26200.7462)"): "25H2",
                 ("windows", "Microsoft Windows 11 Entreprise (10.0.26300)"): "26H2",
                 ("windows", "Microsoft Windows Server 2025 Standard (10.0.26100.4349)"): "",
                 ("debian", "Debian GNU/Linux 13.2 (trixie)"): "13", ("debian", "Ubuntu 24.04.3 LTS"): "24.04",
                 ("debian", "Zorin OS 18.2"): "18", ("rhel", "Rocky Linux 9.6 (Blue Onyx)"): "9",
                 ("android", "Android 16 · HONOR 400 Lite"): "16"}
        for (family, name), version in cases.items():
            with self.subTest(name=name):
                self.assertEqual(fleet.os_version({"os_family": family, "os_name": name}), version)

    def test_the_system_filter_offers_each_version(self):
        add_devices(2, prefix="w25", os_name="Microsoft Windows 11 Professionnel 25H2 (10.0.26200)")
        add_devices(1, prefix="w26", os_name="Microsoft Windows 11 Entreprise 26H2 (10.0.26300)")
        add_devices(1, prefix="srv", os_name="Microsoft Windows Server 2025 Standard (10.0.26100.4349)")
        add_devices(1, prefix="a16", family="android", os_name="Android 16 · HONOR 400 Lite")
        add_devices(1, prefix="a17", family="android", os_name="Android 17 · OnePlus 12")
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertIn('dist=windows-11--25h2"', page.replace("&amp;", "&"))
        self.assertIn(">Android 17<", page.replace('<span class="menu-count">', "<"))
        self.assertIn("Windows Server 2025 Standard · 26100.4349", page)
        filtered = self.admin.c.get("/fleet?dist=windows-11--25h2").get_data(as_text=True)
        self.assertEqual(sorted(set(fixture_hosts(filtered))), ["w25-000", "w25-001"])
        self.assertIn("Windows 11 25H2 <b>2</b>", filtered)
        self.assertEqual(fixture_hosts(self.admin.c.get("/fleet?dist=android--17").get_data(as_text=True)), ["a17-000"])


def fixture_hosts(page):
    import re
    return re.findall(r'class="host">([^<]+)<', page)


# --------------------------------------------------------------------------- 4. système et logiciels

class TestStatusScopes(FleetTest):
    def tearDown(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='fleet_status_scope'")
            conn.execute("DELETE FROM device_groups")
        super().tearDown()

    def server(self, ip="192.168.43.81"):
        agent = Agent(dict(WINDOWS, hostname="pandora-" + ip.rsplit(".", 1)[1]), ip)
        agent.enroll()
        agent.checkin({"updates": []})
        with transaction() as conn:
            conn.execute("UPDATE devices SET software_updates=1 WHERE uid=?", (agent.uid,))
        return device(agent.uid)

    def colour(self, dev):
        with request():
            return fleet.status(device(dev["uid"]))[0]

    def test_a_device_or_its_group_says_what_up_to_date_means(self):
        pandora, poste = self.server(), self.server("192.168.43.82")
        self.assertEqual(self.colour(pandora), "orange")                   # par défaut : système et logiciels
        r = self.admin.post(f"/fleet/{pandora['id']}/status-scope", {"scope": "system"}, page=f"/fleet/{pandora['id']}")
        self.assertEqual(r.status_code, 302)
        self.assertEqual((self.colour(pandora), self.colour(poste)), ("green", "orange"))
        sheet = self.admin.c.get(f"/fleet/{pandora['id']}").get_data(as_text=True)
        self.assertRegex(sheet, r'name="scope" value="system" data-autosubmit checked')
        with transaction() as conn:                                       # groupe SERVEURS : système seulement
            group = conn.execute("INSERT INTO device_groups (name, updated_at) VALUES ('SERVEURS', ?)", (fleet._now(),)).lastrowid
            conn.execute("INSERT INTO device_group_members (device_id, group_id) VALUES (?, ?)", (poste["id"], group))
        self.admin.post(f"/fleet/groups/{group}/status-scope", {"scope": "system"}, page="/fleet/groups")
        self.assertEqual(self.colour(poste), "green")
        self.admin.post(f"/fleet/{poste['id']}/status-scope", {"scope": "all"}, page=f"/fleet/{poste['id']}")
        self.assertEqual(self.colour(poste), "orange")                     # le réglage du poste l'emporte
        with transaction() as conn:
            other = conn.execute("INSERT INTO device_groups (name, updated_at) VALUES ('CORP', ?)", (fleet._now(),)).lastrowid
            conn.execute("UPDATE device_groups SET status_scope='all' WHERE id=?", (other,))
            conn.execute("INSERT INTO device_group_members (device_id, group_id) VALUES (?, ?)", (pandora["id"], other))
            conn.execute("INSERT INTO device_group_members (device_id, group_id) VALUES (?, ?)", (pandora["id"], group))
            conn.execute("UPDATE devices SET status_scope='' WHERE id=?", (pandora["id"],))
        self.assertEqual(self.colour(pandora), "orange")                   # groupes contraires : rien n'est caché
        with transaction() as conn:
            self.assertTrue(conn.execute("SELECT 1 FROM audit WHERE action='parc.pastille' AND detail LIKE 'groupe SERVEURS%'").fetchone())

    def test_the_list_separates_system_and_software(self):
        pandora = self.server()
        row = row_of(self.admin.c.get("/fleet").get_data(as_text=True), pandora["id"])
        self.assertIn("système à jour", row)
        self.assertIn("upd-pill app", row)
        page = self.admin.c.get("/fleet?voir=logiciels").get_data(as_text=True)
        self.assertIn(f'href="/fleet/{pandora["id"]}"', page)
        self.assertNotIn(f'href="/fleet/{pandora["id"]}"', self.admin.c.get("/fleet?voir=systeme").get_data(as_text=True))


class TestDeviceBlock(SoftwareTest):
    def test_a_software_can_be_ignored_on_one_device(self):
        agent = self.machine(software=[{"id": "Example.Tool", "version": "1.0"}, {"id": "VideoLAN.VLC", "version": "3.0.21"}])
        dev = device(agent.uid)
        self.assertEqual(dev["software_updates"], 2)
        page = self.page(agent)
        self.assertIn("Ignorer ici", page)
        r = self.admin.post("/fleet/blocks", {"family": "windows", "pattern": "Example.Tool", "device": f"device:{dev['id']}",
                                              "return_device": str(dev["id"]), "reason": "ignoré sur ce poste"}, page=f"/fleet/{dev['id']}")
        self.assertEqual(r.status_code, 302)
        self.assertIn(f"/fleet/{dev['id']}", r.headers["Location"])
        self.assertEqual(device(agent.uid)["software_updates"], 1)
        with transaction() as conn:
            rule = conn.execute("SELECT * FROM update_blocks").fetchone()
        self.assertEqual((rule["device_id"], rule["group_id"]), (dev["id"], None))
        self.queue(agent.uid, "update")
        command = self.commands(agent)[0]
        self.assertNotIn("Example.Tool", command["software"])
        self.assertIn("VideoLAN.VLC", command["software"])
        listing = self.admin.c.get("/fleet/blocks").get_data(as_text=True)
        self.assertIn(f"Poste {dev['hostname']}", listing)


class TestSystemOnly(SoftwareTest):
    def test_update_all_can_leave_the_software_alone(self):
        agent = self.machine(software=[{"id": "Example.Tool", "version": "1.0"}],
                             updates=[{"name": "2026-12 Correctif cumulatif", "id": "e2af09f9-0dae-448b-ae45-21b4f718487a"}])
        r = self.admin.post("/fleet/update-all", {"system_only": "1"}, page="/fleet")
        self.assertIn(r.status_code, (200, 302))
        command = self.commands(agent)[0]
        self.assertEqual((command["software"], command["apps"]), ([], []))
        with transaction() as conn:
            params = json.loads(conn.execute("SELECT params FROM device_commands WHERE action='update'").fetchone()[0])
        self.assertTrue(params["system_only"])

    def test_a_device_with_only_software_late_is_not_asked(self):
        self.machine(software=[{"id": "Example.Tool", "version": "1.0"}])
        self.admin.post("/fleet/update-all", {"system_only": "1"}, page="/fleet")
        with transaction() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM device_commands WHERE action='update'").fetchone())


# --------------------------------------------------------------------------- 5. échecs de logiciels

class TestFailureParsing(unittest.TestCase):
    def test_failures_are_read_and_classified_in_every_language(self):
        output = "\n".join([
            "Windows Update : aucune mise à jour.",
            GITHUB_FAILURE,
            "FAILED: Vendor.Busy : 0x80070020 : The process cannot access the file (0x80070020) (will be retried at the next update)",
            "FALLO: Vendor.Broken : Installer hash does not match (0x8A150011) (se reintentará en la próxima actualización)",
            "ÉCHEC : 2026-12 Correctif de sécurité (KB5143580) : 0x80240022",
            "ÉCHEC : Surfshark.Surfshark : 0x80072ee7 : unknown error — downloads2.surfshark.com introuvable depuis ce poste"])
        found = {pid: (software_failures.classify(code, message), software_failures.host_of(message))
                 for pid, code, message in software_failures.parse(output)}
        self.assertEqual(found, {"Example.Tool": ("network", "github.com"), "Vendor.Busy": ("rights", ""),
                                 "Vendor.Broken": ("package", ""), "Surfshark.Surfshark": ("network", "downloads2.surfshark.com")})
        self.assertEqual([software_failures.backoff(n) for n in (1, 2, 3, 9)], [3600, 7200, 14400, 86400])


class TestNetworkFailures(SoftwareTest):
    def setUp(self):
        super().setUp()
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.cache = cache.name
        for patch in (mock.patch.object(software_failures, "CACHE", self.cache), mock.patch.object(software_failures, "fetch_soon")):
            self.fetch = patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.forget_failures)

    def forget_failures(self):
        with transaction() as conn:
            conn.execute("DELETE FROM software_failures")

    def fail(self, agent):
        self.queue(agent.uid, "update")
        command = self.commands(agent)[0]
        agent.result(command["id"], "failed", GITHUB_FAILURE)
        return command

    def colour(self, agent):
        with request():
            return fleet.status(device(agent.uid))

    def test_a_download_refused_by_the_network_is_spaced_and_not_counted(self):
        agent = self.machine(software=[{"id": "Example.Tool", "version": "1.0"}])
        self.assertEqual(self.colour(agent)[0], "orange")
        self.fail(agent)
        with transaction() as conn:
            row = conn.execute("SELECT * FROM software_failures").fetchone()
        self.assertEqual((row["package"], row["kind"], row["host"], row["count"], row["version"]),
                         ("Example.Tool", "network", "github.com", 1, "2.0"))
        self.assertGreater(row["retry_at"], fleet._now())
        self.fetch.assert_called_with("Example.Tool")                     # loco va chercher l'installeur
        color, reason = self.colour(agent)
        self.assertEqual(color, "green")                                  # ni le poste ni le logiciel n'y sont pour rien
        self.assertIn("1 logiciel en attente du réseau", reason)
        dev = device(agent.uid)
        row_html = row_of(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"])
        self.assertIn("1 en attente du réseau", row_html)
        self.assertNotIn('value="update"', row_html)                     # rien d'autre à mettre à jour
        self.assertIn("github.com injoignable depuis le poste (réseau)", self.page(agent))
        self.queue(agent.uid, "update")                                   # demandé quand même : sans lui
        self.assertNotIn("Example.Tool", self.commands(agent)[0]["software"])
        with transaction() as conn:                                       # nouvel essai dû : il repart
            conn.execute("UPDATE software_failures SET retry_at=?", (fleet._now(),))
            conn.execute("DELETE FROM device_commands")
        self.queue(agent.uid, "update")
        self.assertIn("Example.Tool", self.commands(agent)[0]["software"])

    def test_loco_serves_the_installer_it_kept(self):
        agent = self.machine(software=[{"id": "Example.Tool", "version": "1.0"}])
        self.fail(agent)
        sha = "ab" * 32
        os.makedirs(os.path.join(self.cache, sha))
        with open(os.path.join(self.cache, sha, "example-tool-2.0.exe"), "wb") as f:
            f.write(b"MZ")
        with open(os.path.join(self.cache, "index.json"), "w") as f:
            json.dump({"Example.Tool": {"sha256": sha, "file": "example-tool-2.0.exe", "type": "inno",
                                        "args": "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-", "version": "2.0"}}, f)
        with request():
            self.assertEqual(fleet.status(device(agent.uid))[0], "orange")  # servi par loco : la prochaine mise à jour l'installe
        self.queue(agent.uid, "update")
        command = self.commands(agent)[0]
        self.assertIn("Example.Tool", command["software"])
        served = command["software_fallback"]["Example.Tool"]
        self.assertEqual(served["url"], f"/win/files/_winget/{sha}/example-tool-2.0.exe")
        self.assertEqual((served["sha256"], served["source"]), (sha, "loco"))
        self.assertIn("loco sert son installeur", self.page(agent))
        old = dict(device(agent.uid), agent_version="2.224.0")            # agent d'avant 2.225 : il ne saurait pas le poser
        with fixture.loco.app.app_context():
            from loco.db import db
            self.assertEqual(software_failures.plan(db(), old, ["Example.Tool"]), ([], {}))   # nouvel essai pas encore dû

    def test_an_updated_software_is_forgotten(self):
        agent = self.machine(software=[{"id": "Example.Tool", "version": "1.0"}])
        self.fail(agent)
        agent.checkin({"updates": [], "apps": [], "reboot_required": False, "error": "",
                       "software": [{"id": "Example.Tool", "version": "2.0"}]})
        with transaction() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM software_failures").fetchone())

    def test_the_agent_installs_what_loco_serves_by_checksum(self):
        source = read(ROOT, "windows", "client", "LocoClient.cs")
        self.assertIn('bool fromLoco = url.StartsWith("/win/files/", StringComparison.Ordinal)', source)
        self.assertIn("if (Sha256File(file) != sha)", source)
        self.assertIn('RunCapture("msiexec.exe", "/i \\"" + file', source)


# --------------------------------------------------------------------------- 6. actions interrompues

class TestInterruptedActions(FleetTest):
    def running(self, action="update", progress=None):
        agent = Agent(dict(WINDOWS, hostname="thomas-voyage"), "192.168.43.95")
        agent.enroll()
        agent.checkin({"updates": []})
        dev = device(agent.uid)
        with transaction() as conn:
            cmd = conn.execute("INSERT INTO device_commands (device_id, action, params, state, created_at, created_by, sent_at, attempts, progress) "
                               "VALUES (?,?,?,?,?,?,?,?,?)", (dev["id"], action, '{"reboot": false}', "running", fleet._now(), "admin",
                                                              fleet._now(), 1, json.dumps(progress or {"step": "updates", "phase": "prepare"}))).lastrowid
        return agent, cmd

    def command(self, cmd_id):
        with transaction() as conn:
            return conn.execute("SELECT * FROM device_commands WHERE id=?", (cmd_id,)).fetchone()

    def test_a_planned_restart_resumes_the_update(self):
        agent, cmd = self.running()
        r = agent.post("/agent/api/result", {"id": cmd, "state": "interrupted", "planned": True,
                                             "output": "Le poste a redémarré pendant l'action (redémarrage demandé à 20:41 par Windows Update, MoUsoCoreWorker.exe)."},
                       agent.token)
        self.assertEqual(r.status_code, 200)
        row = self.command(cmd)
        self.assertEqual(row["state"], "queued")
        self.assertIn("MoUsoCoreWorker.exe", row["output"])
        self.assertIn("Reprise automatique", row["output"])

    def test_a_crash_fails_with_its_cause(self):
        agent, cmd = self.running()
        agent.post("/agent/api/result", {"id": cmd, "state": "interrupted", "planned": False,
                                         "output": "Le poste a redémarré pendant l'action : arrêt brutal (coupure de courant ou plantage)."},
                   agent.token)
        row = self.command(cmd)
        self.assertEqual(row["state"], "failed")
        self.assertIn("arrêt brutal", row["output"])

    def test_a_finished_action_whose_report_was_lost_says_so(self):
        agent, cmd = self.running(progress={"step": "finish"})
        agent.post("/agent/api/checkin", dict(agent.ident, holding=[]), agent.token)
        row = self.command(cmd)
        self.assertEqual(row["state"], "failed")
        self.assertIn("Résultat perdu : le poste a terminé l'action", row["output"])
        _agent, other = self.running()
        _agent.post("/agent/api/checkin", dict(_agent.ident, holding=[]), _agent.token)
        self.assertIn("dernière étape vue : Mises à jour du système", self.command(other)["output"])

    def test_a_long_install_says_since_when(self):
        agent, cmd = self.running()
        step = {"step": "install", "app": "VentisMedia.MediaMonkey.2024", "index": 1, "total": 7}
        agent.post("/agent/api/result", {"id": cmd, "state": "running", "output": "", "exit_code": None, "progress": step}, agent.token)
        since = json.loads(self.command(cmd)["progress"])["since"]
        agent.post("/agent/api/result", {"id": cmd, "state": "running", "output": "", "exit_code": None, "progress": step}, agent.token)
        self.assertEqual(json.loads(self.command(cmd)["progress"])["since"], since)   # même logiciel : même début
        with transaction() as conn:
            conn.execute("UPDATE device_commands SET progress=? WHERE id=?", (json.dumps(dict(step, since=int(time.time()) - 23 * 60)), cmd))
        with request():
            label = fleet.progress_view(self.command(cmd)["progress"])["label"]
        self.assertIn("depuis 23 min (arrêt au bout de 30)", label)


class TestLinuxAgentKeepsItsResults(unittest.TestCase):
    def setUp(self):
        self.agent = load_agent("loco_client_results")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.agent.RESULTS = os.path.join(tmp.name, "results.json")
        self.agent.CURRENT = os.path.join(tmp.name, "current.json")
        self.sent = []
        self.agent.log = lambda text: None

    def call(self, fail):
        def fake(server, path, data, token=None, **_kw):
            if fail:
                raise OSError("réseau coupé")
            self.sent.append(data)
            return {}
        return fake

    def test_a_result_that_could_not_be_sent_is_delivered_at_the_next_contact(self):
        conf = {"server": "https://loco", "token": "t"}
        self.agent.action_started(41, "update")
        with mock.patch.object(self.agent, "call", self.call(True)):
            self.assertFalse(self.agent.report(conf, 41, "success", "OK : paquets à jour", 0))
        self.assertFalse(os.path.exists(self.agent.CURRENT))               # l'action est finie : pas « interrompue »
        with mock.patch.object(self.agent, "call", self.call(True)):
            self.assertEqual(self.agent.flush_results(conf), [41])         # toujours en attente : tenue
        with mock.patch.object(self.agent, "call", self.call(False)):
            self.assertEqual(self.agent.flush_results(conf), [])
        self.assertEqual([(d["id"], d["state"]) for d in self.sent], [(41, "success")])
        self.assertFalse(os.path.exists(self.agent.RESULTS))

    def test_an_action_cut_by_a_restart_is_reported_with_its_cause(self):
        conf = {"server": "https://loco", "token": "t"}
        self.agent.action_started(42, "update")
        current = json.loads(read(self.agent.CURRENT))
        current["boot"] -= 3600                                            # le poste a redémarré depuis
        write(self.agent.CURRENT, current)
        with mock.patch.object(self.agent, "call", self.call(False)):
            self.agent.report_interrupted(conf)
        self.assertEqual((self.sent[0]["id"], self.sent[0]["state"], self.sent[0]["planned"]), (42, "interrupted", False))
        self.assertRegex(self.sent[0]["output"], "Le poste a redémarré pendant l'action|The machine restarted during the action|"
                                                 "El equipo se reinició durante la acción")
        self.assertFalse(os.path.exists(self.agent.CURRENT))
        self.agent.action_started(43, "update")
        current = json.loads(read(self.agent.CURRENT))
        current["agent"] = "2.224.0"                                       # l'agent s'est mis à jour depuis
        write(self.agent.CURRENT, current)
        with mock.patch.object(self.agent, "call", self.call(False)):
            self.agent.report_interrupted(conf)
        self.assertTrue(self.sent[1]["planned"])

    def test_the_windows_agent_keeps_the_same_journal(self):
        source = read(ROOT, "windows", "client", "LocoClient.cs")
        for needle in ("ReportInterrupted(conf);", 'data["holding"] = FlushResults(conf);', "ActionStarted(id, action);",
                       "if (final) ActionDone(id);", "EventID=1074 or EventID=6008 or EventID=41"):
            self.assertIn(needle, source)


# --------------------------------------------------------------------------- 7. canal distant Android

class TestRemoteChannel(AndroidStateTest):
    def silent(self, dev):
        self.addCleanup(lambda: remote._channel.pop(dev["id"], None))
        remote._channel[dev["id"]] = time.time() - 300
        patch = mock.patch.object(remote, "_started", time.time() - 1000)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_silent_channel_is_shown_apart_and_restarted(self):
        agent, dev = self.phone(system={"control": True, "files": True})
        self.silent(dev)
        answer = agent.post("/agent/api/checkin", dict(agent.ident), agent.token).get_json()
        self.assertEqual(answer.get("remote"), "restart")                 # l'application relance son canal
        row = row_of(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"])
        self.assertIn("accès à distance coupé", row)
        self.assertTrue(fleet.is_online(device(agent.uid)))                # toujours « en ligne » : deux états distincts
        sheet = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        self.assertIn("ne relève plus ses sessions", sheet)
        agent.post("/agent/api/remote", {"sessions": []}, agent.token)     # le canal reparle
        self.assertNotIn("remote", agent.post("/agent/api/checkin", dict(agent.ident), agent.token).get_json())
        self.assertNotIn("accès à distance coupé", row_of(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"]))

    def test_a_session_the_device_never_took_says_why(self):
        agent, dev = self.phone(system={"control": True, "files": True})
        self.silent(dev)
        r = self.admin.post(f"/fleet/{dev['id']}/session", {"kind": "terminal"})
        page = self.admin.c.get(r.headers["Location"]).get_data(as_text=True)
        self.assertIn("data-hint-now=", page)                              # dit tout de suite, sans attendre 15 s
        sid = r.headers["Location"].rstrip("/").rsplit("/", 1)[-1].split("?")[0]
        with transaction() as conn:
            conn.execute("UPDATE remote_sessions SET created=created-40 WHERE id=?", (sid,))
        self.admin.c.get(r.headers["Location"])                            # passage du ménage des sessions
        with transaction() as conn:
            error = conn.execute("SELECT error FROM remote_sessions WHERE id=?", (sid,)).fetchone()[0]
        self.assertIn("ne relève plus ses sessions", error)

    def test_the_app_restarts_its_channel(self):
        source = read(ROOT, "android", "client", "app", "src", "main", "kotlin", "org", "loco", "agent", "LocoService.kt")
        self.assertIn('if (answer.optString("remote") == "restart") keepRemote(true)', source)
        self.assertIn("keepRemote(false)                           // fil du canal des sessions arrêté : relancé", source)
        inventory = read(ROOT, "android", "client", "app", "src", "main", "kotlin", "org", "loco", "agent", "Inventory.kt")
        self.assertIn('"Android ${Build.VERSION.RELEASE} · ${modelName()}"', inventory)
        self.assertIn('"ro.config.marketing_name"', inventory)


if __name__ == "__main__":
    unittest.main()
