"""Retours de Thomas (2.223.0) : version de Windows dans la liste du parc, mémoire et stockage des appareils Android,
contrôle à distance coupé signalé sur la fiche."""
import json
import re
import unittest

import test_android
from test_fleet import Agent, FleetTest, device
from loco import features, fleet
from loco.db import transaction

ANDROID = test_android.ANDROID
GIB = 1024 ** 3
METRICS = {"mem_total": 8 * GIB, "mem_used": 5 * GIB, "uptime": 7200, "cores": 8,
           "disks": [{"mount": "Stockage interne", "fs": "", "total": 256 * GIB, "used": 64 * GIB}]}


class TestWindowsRelease(unittest.TestCase):
    def test_the_list_shows_the_windows_release(self):
        cases = {
            "Microsoft Windows 11 Professionnel (10.0.26200)": "Windows 11 Professionnel 25H2",       # agent d'avant 2.223
            "Microsoft Windows 11 Professionnel 26H2 (10.0.26300)": "Windows 11 Professionnel 26H2",  # agent 2.223 : registre
            "Microsoft Windows 11 Professionnel (10.0.26300)": "Windows 11 Professionnel 26H2",
            "Microsoft Windows 10 Professionnel (10.0.19045)": "Windows 10 Professionnel 22H2",
            "Microsoft Windows 10 Entreprise LTSC 2021 (10.0.19044)": "Windows 10 Entreprise LTSC 2021",   # déjà daté
            "Microsoft Windows Server 2025 Standard (10.0.26100)": "Windows Server 2025 Standard · 26100",     # nommé par année : le build
            "Microsoft Windows Server 2025 Standard (10.0.26100.4349)": "Windows Server 2025 Standard · 26100.4349",  # agent 2.225 : révision
            "Microsoft Windows 11 Professionnel 25H2 (10.0.26200.7462)": "Windows 11 Professionnel 25H2",
            "Microsoft Windows 11 Famille (10.0.99999)": "Windows 11 Famille",                            # build inconnu
            "Debian GNU/Linux 13 (trixie)": "Debian 13 (trixie)",
            "Android 16 · Honor 400": "Android 16 · Honor 400",
        }
        for name, short in cases.items():
            with self.subTest(name=name):
                self.assertEqual(fleet.short_os(name), short)


class AndroidStateTest(FleetTest):
    """Appareils Android (fonctionnalité expérimentale allumée le temps du test). Pas de test_android.AndroidTest comme
    base : ses propres tests repasseraient ici."""
    def setUp(self):
        super().setUp()
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, json.dumps(["android"])))
        self.addCleanup(self.reset_experimental)

    def reset_experimental(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (features.EXPERIMENTAL_SETTING,))

    def phone(self, system=None, metrics=None, ip="192.168.43.72"):
        agent = Agent(dict(ANDROID, hostname="honor-" + ip.rsplit(".", 1)[1]), ip)
        agent.enroll()
        data = dict(agent.ident, inventory={"updates": [], "apps": [], "system": dict({"sdk": 36}, **(system or {}))})
        if metrics is not None:
            data["metrics"] = metrics
        agent.post("/agent/api/checkin", data, agent.token)
        return agent, device(agent.uid)

    def row(self, page, dev_id):
        start = page.index(f'href="/fleet/{dev_id}"')
        return page[start:page.index("</tr>", start)]


class TestAndroidResources(AndroidStateTest):
    def test_memory_and_storage_show_without_a_cpu_row(self):
        _agent, dev = self.phone(metrics=METRICS)
        row = self.row(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"])
        self.assertIn("RAM", row)
        self.assertIn("62 %", row)                                       # 5 Gio sur 8
        self.assertIn("Disque", row)
        self.assertIn("25 %", row)                                       # 64 Gio sur 256
        self.assertIn('<span class="res-v na">n/d</span>', row)        # illisible par une application Android (2.225 : dit)
        self.assertIn("depuis Android 8", row)
        sheet = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        self.assertIn("non lisible sur Android", sheet)
        self.assertIn("Stockage interne", sheet)
        self.assertNotIn("data-live=", sheet)                            # pas de direct toutes les 2 s sur Android
        self.assertNotIn("pas de fichier d'échange", sheet)

    def test_an_app_without_metrics_still_shows_a_dash(self):
        _agent, dev = self.phone()
        row = self.row(self.admin.c.get("/fleet").get_data(as_text=True), dev["id"])
        self.assertRegex(row, r'<span class="faint">—</span>')


class TestRemoteControlState(AndroidStateTest):
    NOTE = "Contrôle à distance inactif sur cet appareil"

    def test_the_page_says_when_android_turned_remote_control_off(self):
        _agent, off = self.phone(system={"control": False, "files": True}, ip="192.168.43.73")
        _agent, on = self.phone(system={"control": True, "files": True}, ip="192.168.43.74")
        _agent, old = self.phone(ip="192.168.43.75")                    # application d'avant 2.223 : ne le dit pas
        self.assertIn(self.NOTE, self.admin.c.get(f"/fleet/{off['id']}").get_data(as_text=True))
        self.assertNotIn(self.NOTE, self.admin.c.get(f"/fleet/{on['id']}").get_data(as_text=True))
        self.assertNotIn(self.NOTE, self.admin.c.get(f"/fleet/{old['id']}").get_data(as_text=True))
        with transaction() as conn:
            stored = json.loads(conn.execute("SELECT data FROM device_software WHERE device_id=?", (off["id"],)).fetchone()[0])
        self.assertEqual((stored["system"]["control"], stored["system"]["files"]), (False, True))

    def test_only_booleans_are_kept(self):
        _agent, dev = self.phone(system={"control": "oui", "files": 1})
        with transaction() as conn:
            stored = json.loads(conn.execute("SELECT data FROM device_software WHERE device_id=?", (dev["id"],)).fetchone()[0])
        self.assertNotIn("control", stored["system"])
        self.assertNotIn("files", stored["system"])


class TestAndroidAppSources(unittest.TestCase):
    """Ce que l'application envoie et fait (le code Kotlin n'a pas de test ici : ses clés doivent rester celles du serveur)."""
    ROOT = test_android.ROOT / "android/client/app/src/main/kotlin/org/loco/agent"

    def test_metrics_use_the_keys_the_server_reads(self):
        source = (self.ROOT / "Inventory.kt").read_text(encoding="utf-8")
        for key in ("mem_total", "mem_used", "disks", "uptime", "cores", "net_rx", "net_tx"):
            self.assertIn(f'"{key}"', source)
        self.assertIn('put("metrics", metrics(context))', source)
        self.assertRegex(source, r'system\.put\("control", ControlKeeper\.enabled\(context\)\)\.put\("files"')

    def test_remote_control_is_turned_back_on_only_when_loco_manages_the_device(self):
        source = (self.ROOT / "ControlKeeper.kt").read_text(encoding="utf-8")
        self.assertRegex(source, r"store\.adbManaged && canWrite\(context\) && enable\(context\)")
        service = (self.ROOT / "LocoService.kt").read_text(encoding="utf-8")
        self.assertIn('optBoolean("managed", false)', service)
        self.assertLess(service.index("ControlKeeper.ensure("), service.index("val answer = agent.checkin()"))
        self.assertTrue(re.search(r"control_off_text", (test_android.ROOT / "android/client/app/src/main/res/values-es/strings.xml")
                                  .read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
