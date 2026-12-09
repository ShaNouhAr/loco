"""Pages en direct plus fluides (2.222.0) : zones envoyées seules en JSON, messages d'une action rendus dans sa réponse,
signatures sans l'heure du dernier contact, « vu il y a » tenu par le navigateur, onglets lourds chargés à leur ouverture,
délai annoncé d'une action, préchargement des pages au survol."""
import json
from pathlib import Path
import re
import time
import unittest
from unittest import mock

import test_portal as fixture
from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from loco import extract_zones, fleet, pwa
from loco.db import transaction

TEMPLATES = Path(__file__).resolve().parents[1] / "portal/templates"
FULL = {
    "updates": [{"name": "curl", "version": "8.14.1", "security": True}],
    "packages": [
        {"name": "bash", "version": "5.2-2", "arch": "amd64", "manual": True, "size": 1843200},
        {"name": "curl", "version": "8.13", "arch": "amd64", "manual": True, "size": 500000},
        {"name": "libc6", "version": "2.37-1", "arch": "amd64", "manual": False, "size": 12288000},
    ],
}


def refresh(client, path, zones=None, **headers):
    headers = dict(headers, **{"X-Requested-With": "refresh"})
    if zones is not None:
        headers["X-Loco-Zones"] = ",".join(zones)
    return client.get(path, headers=headers)


class TestExtractZones(unittest.TestCase):
    def test_nested_tags_of_the_same_name_end_the_zone_at_the_right_place(self):
        html = ('<main><div class="a" data-refresh="un"><div><div>x</div></div><p>y</p></div>'
                '<table><tbody data-refresh="rows"><tr><td>1</td></tr></tbody></table>'
                '<span data-refresh="deux">z</span></main>')
        zones, names = extract_zones(html)
        self.assertEqual(names, ["un", "rows", "deux"])
        self.assertEqual(zones["un"], '<div class="a" data-refresh="un"><div><div>x</div></div><p>y</p></div>')
        self.assertEqual(zones["rows"], '<tbody data-refresh="rows"><tr><td>1</td></tr></tbody>')
        self.assertEqual(zones["deux"], '<span data-refresh="deux">z</span>')

    def test_only_the_wanted_zones_are_cut_but_all_names_are_listed(self):
        html = '<div data-refresh="a">1</div><div data-refresh="b">2</div><div data-refresh="a">3</div>'
        zones, names = extract_zones(html, {"b"})
        self.assertEqual(zones, {"b": '<div data-refresh="b">2</div>'})
        self.assertEqual(names, ["a", "b", "a"])                    # la structure se compare sur la liste entière

    def test_a_similar_tag_name_does_not_count(self):
        html = '<div data-refresh="a"><divider></divider><div>x</div></div><div>après</div>'
        self.assertEqual(extract_zones(html)[0]["a"], '<div data-refresh="a"><divider></divider><div>x</div></div>')


class LiveTest(FleetTest):
    def linux(self, ip="192.168.43.61", inventory=None):
        agent = Agent(dict(LINUX, hostname="srv-" + ip.rsplit(".", 1)[1]), ip)
        agent.enroll()
        agent.checkin(FULL if inventory is None else inventory)
        return agent, device(agent.uid)["id"]


class TestFragments(LiveTest):
    def test_a_refresh_receives_only_the_zones_in_json(self):
        _agent, dev_id = self.linux()
        full = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        r = refresh(self.admin.c, f"/fleet/{dev_id}", ["summary", "tab-historique"])
        self.assertEqual(r.mimetype, "application/json")
        data = r.get_json()
        self.assertEqual(set(data["zones"]), {"summary", "tab-historique"})
        self.assertTrue(data["zones"]["summary"].startswith('<div class="refresh-contents" data-refresh="summary">'))
        self.assertEqual(data["names"], re.findall(r'data-refresh="([^"]+)"', full))
        signature = re.search(r'data-poll="[^"]*"[^>]*data-signature="([^"]+)"', full).group(1)
        self.assertEqual(data["signature"], signature)
        self.assertLess(abs(data["now"] - time.time()), 5)
        self.assertLess(len(r.get_data()), len(full) / 2)

    def test_all_zones_without_a_list(self):
        refresh(self.admin.c, "/fleet")                              # page sans poste : rien ne casse
        _agent, _dev_id = self.linux()
        data = refresh(self.admin.c, "/fleet").get_json()
        self.assertTrue({"actions", "filters", "rows"} <= set(data["zones"]))

    def test_an_ordinary_visit_is_untouched(self):
        _agent, dev_id = self.linux()
        r = self.admin.c.get(f"/fleet/{dev_id}")
        self.assertEqual(r.mimetype, "text/html")

    def test_the_six_pages_that_used_to_reload_have_zones(self):
        for path, zone in (("/network", "net"), ("/homeassistant", "instances")):
            with self.subTest(path=path):
                page = self.admin.c.get(path)
                if page.status_code != 200:
                    continue                                         # fonctionnalité coupée : page absente
                self.assertIn(f'data-refresh="{zone}"', page.get_data(as_text=True))
        for name, zone in (("script_run", "run"), ("deployment_detail", "deploy"), ("network", "net"),
                           ("homeassistant", "instances"), ("android_store", "store"), ("android_sources", "sources")):
            with self.subTest(template=name):
                text = (TEMPLATES / f"{name}.html").read_text(encoding="utf-8")
                self.assertIn(f'data-refresh="{zone}"', text)
                poll = text.index("data-poll=")
                self.assertGreater(text.index(f'data-refresh="{zone}"'), poll)   # dans la partie suivie


class TestMessages(LiveTest):
    def test_an_action_sent_in_the_background_gets_its_messages_in_the_answer(self):
        _agent, dev_id = self.linux()
        token = self.admin.token(f"/fleet/{dev_id}")
        r = self.admin.c.post(f"/fleet/{dev_id}/action", data={"csrf": token, "action": "scan"},
                              headers={"X-Requested-With": "fetch", "X-Loco-Toasts": "1"})
        data = r.get_json()
        self.assertEqual(data["redirect"], f"/fleet/{dev_id}")
        self.assertTrue(data["messages"])
        self.assertEqual(data["messages"][0][0], "ok")
        page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertNotIn("data-flash=", page)                        # déjà montrés : pas une seconde fois

    def test_without_the_header_messages_wait_for_the_next_page(self):
        _agent, dev_id = self.linux()
        token = self.admin.token(f"/fleet/{dev_id}")
        r = self.admin.c.post(f"/fleet/{dev_id}/action", data={"csrf": token, "action": "scan"}, headers={"X-Requested-With": "fetch"})
        self.assertNotIn("messages", r.get_json())
        self.assertIn("data-flash=", self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True))

    def test_a_refresh_or_a_prefetch_does_not_swallow_messages(self):
        _agent, dev_id = self.linux()
        token = self.admin.token(f"/fleet/{dev_id}")
        self.admin.c.post(f"/fleet/{dev_id}/action", data={"csrf": token, "action": "scan"}, headers={"X-Requested-With": "fetch"})
        data = refresh(self.admin.c, f"/fleet/{dev_id}").get_json()
        self.assertNotIn("data-flash=", json.dumps(data))
        prefetched = self.admin.c.get(f"/fleet/{dev_id}", headers={"Sec-Purpose": "prefetch"}).get_data(as_text=True)
        self.assertNotIn("data-flash=", prefetched)
        self.assertIn("data-flash=", self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True))   # la vraie page les montre


class TestQuietSignatures(LiveTest):
    def test_a_contact_does_not_change_the_signatures_but_moves_seen(self):
        agent, dev_id = self.linux()
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=datetime('now', 'localtime', '-50 seconds') WHERE id=?", (dev_id,))
        fetch = {"X-Requested-With": "fetch"}
        with mock.patch.object(fleet, "QUIET_EVERY", 10 ** 9):          # pas de changement de créneau pendant le test
            before = self.admin.c.get("/fleet", headers=fetch).get_json()
            page_before = self.admin.c.get(f"/fleet/{dev_id}", headers=fetch).get_json()
            agent.checkin()                                              # un contact, sans inventaire
            after = self.admin.c.get("/fleet", headers=fetch).get_json()
            page_after = self.admin.c.get(f"/fleet/{dev_id}", headers=fetch).get_json()
        self.assertEqual(before["signature"], after["signature"])
        self.assertEqual(page_before["signature"], page_after["signature"])
        self.assertGreater(after["seen"][str(dev_id)], before["seen"][str(dev_id)])
        self.assertEqual(page_after["seen"], {str(dev_id): after["seen"][str(dev_id)]})

    def test_seen_texts_carry_their_instant_their_device_and_their_sentence(self):
        _agent, dev_id = self.linux()
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        span = re.search(r'<span data-ago="(\d+)" data-ago-dev="%d" data-ago-pattern="vu %%\(seen\)s">vu à l&#39;instant</span>' % dev_id, page)
        self.assertIsNotNone(span, "texte « vu… » sans ses attributs")
        self.assertLess(abs(int(span.group(1)) - time.time()), 30)
        self.assertRegex(page, r'<body[^>]* data-now="\d+"')                # heure du serveur, pour le navigateur

    def test_live_ago_translates_its_sentence_and_escapes(self):
        with fixture.loco.app.test_request_context("/", headers={"Accept-Language": "fr"}):
            html = str(fleet.live_ago("2026-12-09 10:00:00", "vu %(seen)s", device='1"><b>'))
            self.assertIn('data-ago-dev="1&#34;&gt;&lt;b&gt;"', html)
            self.assertIn('data-ago-pattern="vu %(seen)s"', html)
            self.assertEqual(str(fleet.live_ago("", "vu %(seen)s")), "vu jamais")       # instant illisible : texte seul


class TestLazyTabs(LiveTest):
    def test_packages_arrive_when_their_tab_asks_for_them(self):
        _agent, dev_id = self.linux()
        page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertIn('data-refresh="lazy-paquets" data-lazy>', page)
        self.assertIn("Chargement des paquets…", page)
        self.assertNotIn('id="packages"', page)
        data = refresh(self.admin.c, f"/fleet/{dev_id}", ["lazy-paquets"]).get_json()
        zone = data["zones"]["lazy-paquets"]
        self.assertIn('id="packages"', zone)
        self.assertIn('data-key="libc6:amd64"', zone)
        self.assertNotIn("data-lazy", zone.split(">", 1)[0])

    def test_android_opens_on_its_applications_so_they_come_at_once(self):
        android = {"hostname": "pixel", "agent_version": "2.222.0", "addresses": ["192.168.43.62"],
                   "os": {"family": "android", "name": "Android 15"}}
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('experimental', ?)", (json.dumps(["android"]),))
        self.addCleanup(self._no_android)
        agent = Agent(android, "192.168.43.62")
        if agent.enroll().status_code != 200:
            self.skipTest("Android non activable ici")
        agent.checkin({"updates": [], "apps": [{"name": "Firefox", "version": "140", "package": "org.mozilla.firefox"}]})
        page = self.admin.c.get(f"/fleet/{device(agent.uid)['id']}").get_data(as_text=True)
        self.assertNotIn('data-refresh="lazy-logiciels" data-lazy', page)

    def _no_android(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='experimental'")

    def test_windows_software_also_waits_for_its_tab(self):
        agent = Agent(WINDOWS, "192.168.43.63")
        agent.enroll()
        agent.checkin({"updates": [], "apps": [{"name": "7-Zip", "version": "24.09"}]})
        dev_id = device(agent.uid)["id"]
        page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertIn("Chargement des logiciels…", page)
        zone = refresh(self.admin.c, f"/fleet/{dev_id}", ["lazy-logiciels"]).get_json()["zones"]["lazy-logiciels"]
        self.assertIn("7-Zip", zone)


class TestAnnouncedDelay(LiveTest):
    def queue(self, dev_id):
        token = self.admin.token(f"/fleet/{dev_id}")
        self.admin.c.post(f"/fleet/{dev_id}/action", data={"csrf": token, "action": "scan"})

    def test_a_device_on_its_channel_gets_the_action_within_a_second(self):
        _agent, dev_id = self.linux()
        self.queue(dev_id)
        with mock.patch("loco.relay.connected", return_value=True):
            page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        self.assertIn("transmise dans la seconde", page)

    def test_otherwise_the_page_says_when_the_next_contact_is_due(self):
        _agent, dev_id = self.linux()
        self.queue(dev_id)
        with mock.patch("loco.relay.connected", return_value=False):
            page = self.admin.c.get(f"/fleet/{dev_id}").get_data(as_text=True)
        due = time.strftime("%H:%M", time.localtime(fleet.epoch(device_last_seen(dev_id)) + fleet.CHECKIN))
        self.assertIn(f"au prochain contact, vers {due}", page)


def device_last_seen(dev_id):
    with transaction() as conn:
        return conn.execute("SELECT last_seen FROM devices WHERE id=?", (dev_id,)).fetchone()[0]


class TestBackgroundForms(unittest.TestCase):
    def test_actions_of_the_live_pages_are_sent_in_the_background(self):
        device_page = (TEMPLATES / "fleet_device.html").read_text(encoding="utf-8")
        for endpoint in ("fleet_cancel_command", "fleet_windows_update", "fleet_group_membership", "fleet_rename"):
            with self.subTest(endpoint=endpoint):
                tag = re.search(r"<form[^>]*url_for\('%s'[^>]*>" % endpoint, device_page).group(0)
                self.assertIn("data-ajax", tag)
        tag = re.search(r"<form[^>]*data-update-select[^>]*>", device_page).group(0)
        self.assertIn("data-ajax", tag)
        # Ouvertures de session, réservation et déverrouillage : de vraies navigations, comme avant.
        for endpoint in ("remote_open", "fleet_reserve", "fleet_reservation_unlock"):
            for tag in re.findall(r"<form[^>]*url_for\('%s'[^>]*>" % endpoint, device_page):
                self.assertNotIn("data-ajax", tag)


class TestPrefetch(FleetTest):
    def test_signed_in_pages_offer_the_rules_and_the_rules_exclude_actions(self):
        r = self.admin.c.get("/fleet")
        self.assertEqual(r.headers.get("Speculation-Rules"), '"/speculation-rules.json"')
        rules = self.admin.c.get("/speculation-rules.json")
        self.assertEqual(rules.mimetype, "application/speculationrules+json")
        where = rules.get_json()["prefetch"][0]["where"]["and"]
        excluded = where[2]["not"]["href_matches"]
        for path in ("/logout*", "/agent/*", "/*.msi", "/*download*"):
            self.assertIn(path, excluded)
        self.assertIsNone(fixture.Browser().c.get("/login").headers.get("Speculation-Rules"))   # pas avant la connexion
        self.assertIsNone(refresh(self.admin.c, "/fleet").headers.get("Speculation-Rules"))

    def test_the_server_refuses_to_prefetch_what_must_not_be(self):
        for path in ("/logout", "/agent/windows/enroll.msi", "/log/export", "/api/status"):
            with self.subTest(path=path):
                r = self.admin.c.get(path, headers={"Sec-Purpose": "prefetch"})
                self.assertEqual(r.status_code, 503)
        self.assertEqual(self.admin.c.get("/fleet", headers={"Sec-Purpose": "prefetch"}).status_code, 200)
        self.assertEqual(self.admin.c.get("/fleet").status_code, 200)        # toujours connecté : /logout pas exécuté
        self.assertTrue(any(pwa.fnmatch.fnmatchcase("/fleet/12/adb/screen", p) for p in pwa.NO_PREFETCH))


if __name__ == "__main__":
    unittest.main()
