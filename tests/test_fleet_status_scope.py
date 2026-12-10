"""Retours de Thomas (2.224.0) : le bouton « Mettre à jour » de Mon parc ne disparaît plus derrière une autre action en
cours ; option « pastille d'après le système seul » ; page de session qui dit pourquoi un appareil ne répond pas."""
from pathlib import Path
import re
import unittest

from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from loco import fleet
from loco.db import transaction

ROOT = Path(__file__).resolve().parents[1]


class RowTest(FleetTest):
    def machine(self, ident=WINDOWS, ip="192.168.43.81", **counts):
        agent = Agent(dict(ident, hostname=ident["hostname"] + "-" + ip.rsplit(".", 1)[1]), ip)
        agent.enroll()
        agent.checkin({"updates": []})
        dev = device(agent.uid)
        if counts:
            with transaction() as conn:
                conn.execute("UPDATE devices SET " + ", ".join(f"{k}=?" for k in counts) + " WHERE id=?", (*counts.values(), dev["id"]))
        return agent, device(agent.uid)

    def queue(self, dev, action, state="queued"):
        with transaction() as conn:
            conn.execute("INSERT INTO device_commands (device_id, action, state, created_at, created_by) VALUES (?,?,?,?,?)",
                         (dev["id"], action, state, fleet._now(), "admin"))

    def row(self, dev_id, page=None):
        page = page or self.admin.c.get("/fleet").get_data(as_text=True)
        start = page.index(f'href="/fleet/{dev_id}"')
        return page[start:page.index("</tr>", start)]


class TestUpdateButtonStays(RowTest):
    def test_another_action_in_progress_no_longer_hides_the_update_button(self):
        _a, dev = self.machine(updates=3)
        self.queue(dev, "scan")                                          # inventaire demandé, pas encore pris
        row = self.row(dev["id"])
        self.assertIn("Inventaire en attente".lower(), row.lower())
        self.assertIn('name="action" value="update"', row)              # le bouton reste
        self.queue(dev, "agent-update", state="running")                # mise à jour de l'agent en cours
        self.assertIn('name="action" value="update"', self.row(dev["id"]))

    def test_an_update_already_asked_is_not_offered_twice(self):
        _a, dev = self.machine(updates=3)
        self.queue(dev, "update")
        row = self.row(dev["id"])
        self.assertIn("Mise à jour en attente".lower(), row.lower())
        self.assertNotIn('name="action" value="update"', row)

    def test_a_restart_in_progress_hides_only_the_restart_button(self):
        _a, dev = self.machine(updates=2, reboot_required=1)
        self.queue(dev, "reboot")
        row = self.row(dev["id"])
        self.assertNotIn('name="action" value="reboot"', row)
        self.assertIn('name="action" value="update"', row)


class TestStatusScope(RowTest):
    def set_scope(self, scope, threshold="10"):
        return self.admin.post("/fleet/threshold", {"threshold": threshold, "scope": scope}, page="/fleet/settings")

    def test_by_default_software_counts_in_the_badge(self):
        agent, _dev = self.machine(updates=0, software_updates=1)
        with fixture_request():
            self.assertEqual(fleet.status(device(agent.uid))[0], "orange")

    def test_system_only_keeps_a_device_green_and_flags_software_apart(self):
        agent, dev = self.machine(updates=0, software_updates=1)
        self.assertEqual(self.set_scope("system").status_code, 302)
        with fixture_request():
            color, reason = fleet.status(device(agent.uid))
        self.assertEqual(color, "green")
        self.assertIn("1 logiciel à mettre à jour", reason)               # le retard des logiciels reste dit
        row = self.row(dev["id"])
        self.assertIn('class="st ok', row)
        self.assertIn("upd-pill app", row)                                # pastille Logiciels à part
        self.assertIn('name="action" value="update"', row)               # et toujours de quoi les mettre à jour
        other, _ = self.machine(ip="192.168.43.82", updates=2)
        with fixture_request():
            self.assertEqual(fleet.status(device(other.uid))[0], "orange")  # le système compte toujours
        page = self.admin.c.get("/fleet/settings").get_data(as_text=True)
        self.assertRegex(page, r'name="scope" value="system" checked')
        self.set_scope("all")
        with fixture_request():
            self.assertEqual(fleet.status(device(agent.uid))[0], "orange")

    def test_an_unknown_scope_falls_back_to_everything(self):
        self.set_scope("n'importe quoi")
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT value FROM settings WHERE key='fleet_status_scope'").fetchone()[0], "all")

    def tearDown(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN ('fleet_status_scope', 'fleet_red_threshold')")
        super().tearDown()


class TestSlowSessionHint(RowTest):
    def test_the_session_page_explains_a_silent_device(self):
        agent = Agent(dict(LINUX, agent_version="2.223.0"), "192.168.43.83")
        agent.enroll()
        agent.checkin({"updates": []})
        dev = device(agent.uid)
        r = self.admin.post(f"/fleet/{dev['id']}/session", {"kind": "terminal"})
        page = self.admin.c.get(r.headers["Location"]).get_data(as_text=True)
        self.assertIn("data-slow-hint=", page)
        self.assertIn("il est peut-être éteint, en veille ou hors réseau", page)
        script = (ROOT / "portal/static/remote.js").read_text(encoding="utf-8")
        self.assertIn("const hint = root.dataset.hintNow || root.dataset.slowHint;", script)
        self.assertRegex(script, r"if \(hint\) setTimeout\(")


class TestVendorLaunchGuidance(unittest.TestCase):
    def test_honor_and_huawei_get_the_launch_setting(self):
        source = (ROOT / "android/client/app/src/main/kotlin/org/loco/agent/VendorLaunch.kt").read_text(encoding="utf-8")
        self.assertIn('setOf("honor", "huawei")', source)
        self.assertIn("ACTION_APPLICATION_DETAILS_SETTINGS", source)           # repli si l'écran du fabricant manque
        activity = (ROOT / "android/client/app/src/main/kotlin/org/loco/agent/MainActivity.kt").read_text(encoding="utf-8")
        self.assertIn("VendorLaunch.needed()", activity)
        for lang in ("values", "values-en", "values-es"):
            strings = (ROOT / f"android/client/app/src/main/res/{lang}/strings.xml").read_text(encoding="utf-8")
            for key in ("launch_title", "launch_state", "launch_hint", "launch_on"):
                self.assertTrue(re.search(f'name="{key}"', strings), (lang, key))


def fixture_request():
    import test_portal
    return test_portal.loco.app.test_request_context("/", headers={"Accept-Language": "fr"})


if __name__ == "__main__":
    unittest.main()
