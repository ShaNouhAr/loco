"""Désinstaller n'importe quel logiciel depuis la fiche d'un appareil (portal/loco/removal.py) : paquets Linux (tous,
avec confirmation de ce qui partirait avec), Snap, programmes Windows (machine et comptes connectés), applications du
Microsoft Store, applications Android (adb, sinon l'application loco). Agents simulés ; l'agent Linux réel (apt, dnf)
et l'agent Windows (Mono) ont leurs propres essais."""
import json
import unittest
from unittest import mock

from test_android import ANDROID
import test_portal as fixture
from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from loco import config, features, removal
from loco.db import transaction

OLD = "2.228.0"
KEY_MSI = "m64:{3E4A1F2B-1C2D-4E5F-8A9B-0C1D2E3F4A5B}"
KEY_USER = "u:S-1-5-21-1111111111-2222222222-3333333333-1001:Discord"


class RemovalTest(FleetTest):
    def queue(self, uid, **form):
        dev = device(uid)
        return self.admin.post(f"/fleet/{dev['id']}/action", dict(form, action="remove-package"), page=f"/fleet/{dev['id']}")

    def page(self, uid):
        """Fiche complète, onglets chargés à la demande compris (comme le navigateur quand on les ouvre)."""
        return self.admin.c.get(f"/fleet/{device(uid)['id']}", headers={"X-Loco-Zones": "lazy-paquets,lazy-logiciels"}
                                ).get_data(as_text=True).replace("&#39;", "'")

    def agent(self, ident, ip, version=None, **inventory):
        a = Agent(dict(ident, agent_version=version or config.VERSION), ip)
        a.enroll()
        a.checkin(dict({"updates": []}, **inventory))
        return a

    def commands(self, uid):
        with transaction() as conn:
            return conn.execute("SELECT * FROM device_commands WHERE device_id=? ORDER BY id", (device(uid)["id"],)).fetchall()


class TestLinux(RemovalTest):
    PACKAGES = [{"name": "curl", "version": "8.14", "arch": "amd64", "manual": True, "size": 1},
                {"name": "libcurl4t64", "version": "8.14", "arch": "amd64", "manual": False, "size": 1}]

    def test_every_package_has_its_trash_and_dependants_are_confirmed_first(self):
        a = self.agent(LINUX, "192.168.43.80", packages=self.PACKAGES)
        page = self.page(a.uid)
        self.assertEqual(page.count('name="kind" value="pkg"'), 2)                      # la dépendance aussi
        self.assertIn("rien n’est retiré avant votre confirmation", page)
        self.assertEqual(self.queue(a.uid, kind="pkg", package="libcurl4t64").status_code, 302)
        self.assertIn("désinstallation en attente", self.page(a.uid))                   # la ligne le dit
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["kind"], cmd["packages"], cmd.get("cascade")), ("pkg", ["libcurl4t64"], None))
        a.result(cmd["id"], "failed", "Rien n'a été désinstallé : confirmation demandée.\n1 autre(s) paquet(s) en dépendent et partiraient avec : curl.\n@@also curl")
        page = self.page(a.uid)
        self.assertIn("La désinstallation de libcurl4t64 attend votre confirmation", page)
        self.assertIn("1 autre paquet en dépend et partirait avec : curl.", page)
        self.assertIn("à confirmer", page)
        self.assertIn("Désinstallation à confirmer", page)                              # pas « Échec : désinstallation »
        self.assertNotIn("chec : désinstallation", page)
        self.assertNotIn("@@also", page)                                                # le journal sans la ligne technique
        self.queue(a.uid, kind="pkg", package="libcurl4t64", cascade="1")
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["packages"], cmd["cascade"]), (["libcurl4t64"], True))
        a.result(cmd["id"], "success", "Removing libcurl4t64…", inventory={"updates": [], "packages": self.PACKAGES[:0]})
        self.assertNotIn("attend votre confirmation", self.page(a.uid))

    def test_the_agent_needs_are_said(self):
        a = self.agent(LINUX, "192.168.43.81", packages=[{"name": "python3", "version": "3.13", "arch": "amd64", "manual": False, "size": 1}])
        self.queue(a.uid, kind="pkg", package="python3")
        cmd = a.checkin().get_json()["commands"][0]
        a.result(cmd["id"], "failed", "Rien n'a été désinstallé : confirmation demandée.\n@@also \n@@vital python3")
        self.assertIn("L'agent loco a besoin de python3 : après ce retrait, le poste ne contactera plus loco.", self.page(a.uid))

    def test_older_agents_keep_what_they_had(self):
        a = self.agent(LINUX, "192.168.43.82", version=OLD, packages=self.PACKAGES)
        page = self.page(a.uid)
        self.assertEqual(page.count('name="kind" value="pkg"'), 1)                      # paquets installés volontairement
        self.assertEqual(self.queue(a.uid, kind="pkg", package="curl").status_code, 302)
        self.assertEqual(a.checkin().get_json()["commands"][0]["packages"], ["curl"])
        self.queue(a.uid, kind="pkg", package="curl", cascade="1")                       # « avec ce qui en dépend » : 2.229
        self.assertEqual(a.checkin().get_json()["commands"], [])
        self.queue(a.uid, kind="snap", package="firefox")
        self.assertEqual(a.checkin().get_json()["commands"], [])

    def test_snaps_have_their_tab(self):
        snaps = [{"name": "firefox", "version": "146.0", "rev": "7423", "tracking": "latest/stable/ubuntu-24.04", "publisher": "mozilla", "notes": ""},
                 {"name": "core22", "version": "20251125", "rev": "2216", "tracking": "latest/stable", "publisher": "canonical", "notes": "base"},
                 {"name": "Bad Name!", "version": "1"}]
        a = self.agent(LINUX, "192.168.43.83", packages=self.PACKAGES, snaps=snaps)
        page = self.page(a.uid)
        self.assertIn('data-tab="snap"', page)
        self.assertIn("latest/stable/ubuntu-24.04", page)
        self.assertNotIn("Bad Name!", page)
        self.assertEqual(page.count('name="kind" value="snap"'), 2)
        self.queue(a.uid, kind="snap", package="firefox")
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["kind"], cmd["packages"]), ("snap", ["firefox"]))

    def test_bad_requests_are_refused(self):
        a = self.agent(LINUX, "192.168.43.84", packages=self.PACKAGES)
        for form in ({"kind": "pkg", "package": "-rf"}, {"kind": "pkg", "package": "x; reboot"}, {"kind": "program", "key": KEY_MSI},
                     {"kind": "appx", "package": "Microsoft.BingWeather"}, {"kind": "app", "package": "com.example"}):
            self.assertEqual(self.queue(a.uid, **form).status_code, 400, form)
        self.assertEqual(self.commands(a.uid), [])


class TestWindows(RemovalTest):
    APPS = [{"name": "7-Zip 24.09 (x64 edition)", "version": "24.09", "publisher": "Igor Pavlov", "key": KEY_MSI, "how": "msi"},
            {"name": "Discord", "version": "1.0.9200", "publisher": "Discord Inc.", "key": KEY_USER, "how": "quiet", "user": "ninou"},
            {"name": "Vieux pilote", "version": "1.0", "publisher": "ACME", "key": "m32:Vieux pilote", "how": "none"},
            {"name": "Clé douteuse", "version": "1", "publisher": "x", "key": "m64:..\\..\\Run", "how": "msi"},
            {"name": "loco-client", "version": "2.229.0.0", "publisher": "loco", "key": "m64:{C9B897AB-22E1-4922-85F9-020015B03554}", "how": "msi"}]
    STORE = [{"name": "Microsoft.BingWeather", "version": "4.53.1", "publisher": "8wekyb3d8bbwe", "signature": "Store"},
             {"name": "bad name", "version": "1"}]

    def test_programs_and_store_apps_have_their_trash(self):
        a = self.agent(WINDOWS, "192.168.43.85", apps=self.APPS, store_apps=self.STORE)
        page = self.page(a.uid)
        self.assertEqual(page.count('name="kind" value="program"'), 2)                 # MSI et programme du compte, pas l'agent
        self.assertIn("agent loco", page)
        self.assertIn(f'value="{KEY_MSI}"', page)
        self.assertIn("pour ninou", page)
        self.assertIn("Installé pour ninou : désinstallé dans sa session", page)
        self.assertIn("Windows Installer le retire sans fenêtre", page)
        self.assertIn("à la main", page)                                                # pas de méthode silencieuse
        self.assertNotIn("Run", page.split("Clé douteuse")[1][:300])                   # clé refusée : pas de corbeille
        self.assertIn("Applications du Microsoft Store", page)
        self.assertEqual(page.count('name="kind" value="appx"'), 1)
        self.assertNotIn("bad name", page)

    def test_a_program_is_removed_by_its_key(self):
        a = self.agent(WINDOWS, "192.168.43.86", apps=self.APPS, store_apps=self.STORE)
        self.queue(a.uid, kind="program", key=KEY_USER)
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["kind"], cmd["key"], cmd["name"], cmd["packages"], cmd["label"]),
                         ("program", KEY_USER, "Discord", ["Discord"], "Discord (ninou)"))
        self.queue(a.uid, kind="appx", package="Microsoft.BingWeather")
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["kind"], cmd["packages"]), ("appx", ["Microsoft.BingWeather"]))
        # Pas de méthode silencieuse, programme parti de l'inventaire : dit, rien n'est envoyé ; clé mal formée : 400.
        self.assertEqual(self.queue(a.uid, kind="program", key="m32:Vieux pilote").status_code, 302)
        self.assertEqual(self.queue(a.uid, kind="program", key="m64:Inconnu").status_code, 302)
        self.assertEqual(self.queue(a.uid, kind="program", key="HKLM:Run").status_code, 400)
        self.assertEqual(self.queue(a.uid, kind="program", key="m64:{C9B897AB-22E1-4922-85F9-020015B03554}").status_code, 302)   # l'agent
        self.assertEqual(a.checkin().get_json()["commands"], [])

    def test_a_program_for_one_account_is_not_the_catalog_one(self):
        """Le catalogue pose des installeurs pour toute la machine : un Discord installé pour un seul compte n'est pas le sien."""
        from loco import fleet
        row = {"slug": "discord", "name": "Discord", "detect": "Discord", "version": "9.0"}
        with fixture.loco.app.test_request_context("/"):
            self.assertEqual(fleet.catalog_state({"apps": [self.APPS[1]]}, [row])[0][1:], ("", False))
            self.assertEqual(fleet.catalog_state({"apps": [dict(self.APPS[1], user=None)]}, [row])[0][1:], ("1.0.9200", True))

    def test_older_agents_get_nothing_new(self):
        a = self.agent(WINDOWS, "192.168.43.87", version=OLD, apps=[{"name": "7-Zip", "version": "24", "publisher": "x"}])
        page = self.page(a.uid)
        self.assertNotIn('name="kind" value="program"', page)


class TestAndroid(RemovalTest):
    APPS = [{"name": "VLC", "version": "3.6", "publisher": "org.videolan.vlc", "code": 13060000},
            {"name": "Paramètres", "version": "14", "publisher": "com.android.settings", "system": True},
            {"name": "Agent loco", "version": config.VERSION, "publisher": "org.loco.agent"}]

    def phone(self, version=None):
        with transaction() as conn:              # appareils Android : fonctionnalité expérimentale, allumée le temps de l'essai
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, json.dumps(["android"])))
        self.addCleanup(self.android_off)
        return self.agent(ANDROID, "192.168.43.88", version=version, apps=self.APPS)

    def android_off(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (features.EXPERIMENTAL_SETTING,))

    def test_user_apps_only_and_the_app_asks_android(self):
        a = self.phone()
        page = self.page(a.uid)
        self.assertEqual(page.count('name="kind" value="app"'), 1)                     # ni appli système, ni loco
        self.assertIn("L’appareil affiche la confirmation d’Android", page)
        self.queue(a.uid, kind="app", package="org.videolan.vlc")
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["action"], cmd["kind"], cmd["packages"], cmd["label"]), ("remove-package", "app", ["org.videolan.vlc"], "VLC"))
        for package in ("com.android.settings", "org.loco.agent"):
            self.assertEqual(self.queue(a.uid, kind="app", package=package).status_code, 302)
        self.assertEqual(a.checkin().get_json()["commands"], [])

    def test_an_older_app_gets_no_trash(self):
        """Avant 2.229, l'application ne dit pas quelles applications sont celles du système : aucune corbeille."""
        a = self.phone(version=OLD)
        self.assertNotIn('name="kind" value="app"', self.page(a.uid))
        self.assertEqual(self.queue(a.uid, kind="app", package="org.videolan.vlc").status_code, 302)
        self.assertEqual(a.checkin().get_json()["commands"], [])

    def test_with_adb_loco_removes_it_itself(self):
        a = self.phone()
        with mock.patch.object(removal, "adb_ready", return_value=True), \
                mock.patch("loco.adb.ensure", return_value="192.168.43.88:5555"), \
                mock.patch("loco.adb._sh", return_value=(0, "Success")) as shell, \
                mock.patch.object(removal.threading, "Thread", ImmediateThread):
            self.assertIn("Retirée par adb, sans question sur l’appareil.", self.page(a.uid))
            self.queue(a.uid, kind="app", package="org.videolan.vlc")
        shell.assert_called_once_with("192.168.43.88:5555", "pm", "uninstall", "org.videolan.vlc", timeout=120)
        cmd = self.commands(a.uid)[-1]
        self.assertEqual((cmd["state"], cmd["output"]), ("success", "VLC : désinstallée (adb)."))
        self.assertEqual(a.checkin().get_json()["commands"], [])                       # jamais transmise à l'application
        self.assertNotIn("org.videolan.vlc", self.page(a.uid))                          # retirée de l'inventaire aussitôt

    def test_adb_out_of_reach_hands_over_to_the_app(self):
        a = self.phone()
        with mock.patch.object(removal, "adb_ready", return_value=True), \
                mock.patch("loco.adb.ensure", side_effect=ValueError("Connexion adb impossible : refusée.")), \
                mock.patch.object(removal.threading, "Thread", ImmediateThread):
            self.queue(a.uid, kind="app", package="org.videolan.vlc")
        cmd = a.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["kind"], cmd["packages"]), ("app", ["org.videolan.vlc"]))
        self.assertIn("demande transmise à l'application loco", self.commands(a.uid)[-1]["output"])


class TestMcp(RemovalTest):
    def test_uninstall_software_finds_the_entry_and_queues_it(self):
        from test_mcp import Client, create
        win = self.agent(WINDOWS, "192.168.43.89", apps=TestWindows.APPS + [dict(TestWindows.APPS[0], key="m32:7zip-32")],
                         store_apps=TestWindows.STORE)
        linux = self.agent(LINUX, "192.168.43.90", packages=TestLinux.PACKAGES)
        token, _ = create(self.admin, "Désinstallations", ["uninstall_software", "find_installed_software"])
        self.addCleanup(self.forget_token)
        client = Client(token)
        found = client.data("find_installed_software", name="discord")["devices"][0]["matches"]
        self.assertEqual(found, [{"name": "Discord (ninou)", "version": "1.0.9200", "kind": "program", "key": KEY_USER}])
        self.assertIn("Close matches: curl, libcurl4t64", client.call("uninstall_software", device="srv-web", name="cur")["content"][0]["text"])
        ambiguous = client.call("uninstall_software", device="pc-compta", name="7-zip 24.09 (x64 edition)")
        self.assertTrue(ambiguous["isError"])
        self.assertIn("Several entries match", ambiguous["content"][0]["text"])
        done = client.data("uninstall_software", device="pc-compta", name="7-Zip 24.09 (x64 edition)", kind="program", key=KEY_MSI)
        self.assertTrue(done["queued"])
        cmd = win.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["kind"], cmd["key"]), ("program", KEY_MSI))
        self.assertTrue(client.call("uninstall_software", device="pc-compta", name="Vieux pilote")["isError"])   # pas silencieux
        client.data("uninstall_software", device="srv-web", name="libcurl4t64", with_dependents=True)
        cmd = linux.checkin().get_json()["commands"][0]
        self.assertEqual((cmd["packages"], cmd["cascade"]), (["libcurl4t64"], True))

    def forget_token(self):
        with transaction() as conn:
            conn.execute("DELETE FROM mcp_tokens WHERE name='Désinstallations'")


class ImmediateThread:
    """Fil d'exécution remplacé par un appel direct : le résultat est là quand la requête rend la main."""
    def __init__(self, target, args=(), name=None, daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class TestFilter(unittest.TestCase):
    def test_markers_are_hidden_from_the_journal(self):
        self.assertEqual(removal.without_markers("Rien n'a été désinstallé.\n@@also curl wget\n@@vital python3\n"), "Rien n'a été désinstallé.")
        self.assertEqual(removal.without_markers(""), "")


if __name__ == "__main__":
    unittest.main()
