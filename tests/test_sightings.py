"""Une version déclarée par un poste est recherchée aussitôt sur les autres postes qu'elle peut concerner, chacun
tranchant avec ses propres sources."""
import datetime
import unittest

import test_portal as fixture  # noqa: F401  (application de test)
from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from test_software_updates import SoftwareTest
from loco import fleet, sightings
from loco.db import transaction

DEFENDER = "Mise à jour de la sélection disjointe pour Microsoft Defender Antivirus – 2267602 Ko (version %s)"


def update(name, version="", **extra):
    return dict({"name": name, "version": version, "security": False}, **extra)


def forget():
    with transaction() as conn:
        conn.execute("DELETE FROM update_sightings")


class Sightings(FleetTest):
    count = 0

    def setUp(self):
        super().setUp()
        forget()

    def linux(self, packages, updates=(), os_name="Debian GNU/Linux 13.8 (trixie)", family="debian"):
        Sightings.count += 1
        ident = dict(LINUX, hostname=f"srv-{Sightings.count}", os={"family": family, "name": os_name})
        return self.start(ident, {"updates": list(updates), "packages": [
            {"name": n, "version": v, "arch": "amd64"} for n, v in packages.items()], "system": {"kernel": "6.12"}})

    def windows(self, updates=()):
        Sightings.count += 1
        return self.start(dict(WINDOWS, hostname=f"pc-{Sightings.count}"), {"updates": list(updates), "apps": []})

    def start(self, ident, inv):
        agent = Agent(ident, f"192.168.43.{100 + Sightings.count}")
        agent.enroll()
        self.assertEqual(agent.checkin(inv).status_code, 200)
        return agent

    def asked(self, agent):
        return [c["action"] for c in agent.checkin().get_json()["commands"]]


class TestLinux(Sightings):
    NEW = [update("openssl", "3.5.5-1")]

    def test_the_other_machines_with_an_older_version_look_at_once_and_only_once(self):
        other = self.linux({"openssl": "3.5.4-1"})
        first = self.linux({"openssl": "3.5.4-1"}, self.NEW)
        commands = other.checkin().get_json()["commands"]
        self.assertEqual([c["action"] for c in commands], ["scan"])
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT created_by FROM device_commands WHERE id=?", (commands[0]["id"],)).fetchone()[0], "")
        # Rien n'est affiché avant que le poste n'ait confirmé.
        self.assertEqual(device(other.uid)["updates"], 0)
        other.result(commands[0]["id"], "success", inventory={"updates": self.NEW, "packages": [
            {"name": "openssl", "version": "3.5.4-1", "arch": "amd64"}]})
        self.assertEqual(device(other.uid)["updates"], 1)
        # Ni boucle ni seconde recherche, pour l'un comme pour l'autre.
        first.checkin({"updates": self.NEW, "packages": []})
        self.assertEqual((self.asked(other), self.asked(first)), ([], []))

    def test_machines_that_the_version_cannot_concern_are_left_alone(self):
        quiet = [self.linux({"openssl": "3.5.5-1"}),                                       # déjà à cette version
                 self.linux({"openssl": "3.6.1-1"}),                                       # plus récente (autres dépôts)
                 self.linux({"bash": "5.2"}),                                              # paquet absent
                 self.linux({"openssl": "3.0.1"}, os_name="Debian GNU/Linux 12.11 (bookworm)"),
                 self.linux({"openssl": "3.0.1"}, os_name="Ubuntu 24.04.5 LTS"),
                 self.windows()]
        self.linux({"openssl": "3.5.4-1"}, self.NEW)
        for agent in quiet:
            self.assertEqual(self.asked(agent), [], agent.ident["hostname"])

    def test_a_machine_that_does_not_find_the_version_never_shows_it(self):
        other = self.linux({"libc6": "2.41-12"})
        self.linux({"libc6": "2.44-6"}, [update("libc6", "2.45-1")])        # dépôts mélangés
        cmd = other.checkin().get_json()["commands"][0]
        other.result(cmd["id"], "success", inventory={"updates": [], "packages": [{"name": "libc6", "version": "2.41-12", "arch": "amd64"}]})
        self.assertEqual(device(other.uid)["updates"], 0)
        self.assertEqual(self.asked(other), [])

    def test_releases(self):
        same = sightings._release
        self.assertEqual(same("Debian GNU/Linux 13.8 (trixie)"), same("Debian GNU/Linux 13 (trixie)"))
        self.assertEqual(same("Rocky Linux 9.5 (Blue Onyx)"), same("Rocky Linux 9.6 (Blue Onyx)"))
        self.assertEqual(same("Ubuntu 24.04.5 LTS"), same("Ubuntu 24.04.4 LTS"))
        self.assertNotEqual(same("Ubuntu 24.04.5 LTS"), same("Ubuntu 24.10"))
        self.assertNotEqual(same("Rocky Linux 9.6"), same("AlmaLinux 9.6"))

    def test_versions_in_doubt_are_checked(self):
        for installed, declared, expected in (("1.0~rc1", "1.0", True), ("1:1.0", "1:1.1", True), ("2.0", "1.9", False),
                                              ("1:1.0", "2.0", True), ("2.0", "1:1.0", False), ("1.0", "1.0", False)):
            self.assertEqual(sightings._maybe_older(installed, declared), expected, (installed, declared))


class TestWindows(Sightings):
    def test_a_new_defender_version_is_looked_for_on_every_windows_machine(self):
        others = [self.windows(), self.windows()]
        linux = self.linux({"openssl": "1"})
        first = self.windows([update(DEFENDER % "1.469.41.0")])
        self.assertEqual([self.asked(a) for a in others], [["scan"], ["scan"]])
        self.assertEqual((self.asked(linux), self.asked(first)), ([], []))

    def test_a_machine_that_already_declares_it_is_not_asked(self):
        first, second = (self.windows([update(DEFENDER % "1.469.41.0")]) for _ in range(2))
        # La seconde l'avait déjà ; seule la première déclaration compte.
        self.assertEqual((self.asked(first), self.asked(second)), ([], []))

    def test_a_busy_machine_is_asked_afterwards(self):
        other = self.windows()
        with transaction() as conn:
            conn.execute("INSERT INTO device_commands (device_id, action, params, state, created_at, sent_at, created_by) "
                         "VALUES (?, 'install-app', '{}', 'running', ?, ?, 'admin')", (device(other.uid)["id"], fleet._now(), fleet._now()))
        self.windows([update(DEFENDER % "1.469.41.0")])
        self.assertEqual(self.asked(other), [])
        with transaction() as conn:
            conn.execute("UPDATE device_commands SET state='success'")
        self.assertEqual(self.asked(other), ["scan"])

    def test_an_inventory_made_long_after_answers_the_request(self):
        """Poste éteint : il refait son inventaire à son retour, loco n'en demande pas un second."""
        other = self.windows()
        self.windows([update(DEFENDER % "1.469.41.0")])
        with transaction() as conn:
            conn.execute("UPDATE devices SET recheck=? WHERE uid=?",
                         ((datetime.datetime.now() - datetime.timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S"), other.uid))
        self.assertEqual(other.checkin({"updates": [], "apps": []}).get_json()["commands"], [])
        self.assertEqual(device(other.uid)["recheck"], "")

    def test_a_scheduled_action_does_not_hold_the_search(self):
        other = self.windows()
        with transaction() as conn:
            conn.execute("INSERT INTO device_commands (device_id, action, params, created_at, created_by, run_after) "
                         "VALUES (?, 'update', '{}', ?, 'admin', '2099-01-01 00:00:00')", (device(other.uid)["id"], fleet._now()))
        self.windows([update(DEFENDER % "1.469.41.0")])
        self.assertEqual(self.asked(other), ["scan"])


class TestWinget(SoftwareTest):
    def setUp(self):
        super().setUp()
        forget()

    def pc(self, name, ip, software):
        agent = Agent(dict(WINDOWS, hostname=name), ip)
        agent.enroll()
        agent.checkin({"updates": [], "apps": [], "software": software})
        return agent

    def test_only_machines_with_the_software_in_an_older_version(self):
        # Inventaires d'avant la nouvelle version : l'index ne la connaissait pas.
        known = {"7zip.7zip": "26.06", "Notepad++.Notepad++": "8.9.9.1"}
        old = self.pc("pc-old", "192.168.43.51", [{"id": "7zip.7zip", "version": "24.09"}])
        recent = self.pc("pc-recent", "192.168.43.52", [{"id": "7zip.7zip", "version": known["7zip.7zip"]}])
        without = self.pc("pc-without", "192.168.43.53", [{"id": "Notepad++.Notepad++", "version": known["Notepad++.Notepad++"]}])
        forget()
        with transaction() as conn:
            conn.execute("UPDATE devices SET recheck='', inventory='{}', inv_rev=inv_rev+1")
        self.pc("pc-first", "192.168.43.54", [{"id": "7zip.7zip", "version": "25.01"}])
        self.assertEqual([[c["action"] for c in self.commands(a)] for a in (old, recent, without)], [["scan"], [], []])

    def test_a_quick_inventory_keeps_the_winget_list(self):
        agent = self.pc("pc-quick", "192.168.43.55", [{"id": "7zip.7zip", "version": "25.01"}])
        agent.checkin({"updates": [], "apps": [], "system": {"kernel": "10.0"}})
        with fixture.loco.app.test_request_context():
            self.assertEqual(fleet.software(device(agent.uid))["winget"], {"7zip.7zip": "25.01"})


del FleetTest, SoftwareTest         # classes de base : déjà jouées dans leur propre fichier

if __name__ == "__main__":
    unittest.main()
