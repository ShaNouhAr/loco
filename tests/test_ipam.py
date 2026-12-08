"""Adresses IP : chaque adresse d'un poste reconnue, adresse principale, chemin par lequel loco le voit, plan
d'adressage (doublons, plages libres, notes, analyse du réseau du serveur) et intégration Tailscale (facultative)."""
import ipaddress
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import test_portal as fixture
from test_fleet import LINUX, Agent, FleetTest, device
from loco import auth, features, ipam, permissions, tailscale
from loco.db import transaction

PASSWORD = "Ipam-Password-2026"


def fake_key(kind, body):
    """Fausse clé Tailscale pour les tests, assemblée à l'exécution : écrite en clair, elle passe pour une vraie clé aux
    yeux des détecteurs de secrets (GitHub)."""
    return "-".join(("tskey", kind, body))


FAKE_CLIENT_SECRET = fake_key("client", "kAbCdEf123-SECRETSECRET")
FAKE_ACCESS = fake_key("acces", "1234567890")
FAKE_API_KEY = fake_key("api", "abcdefgh12345")


def member(name, grants):
    """Compte dont le profil ne porte que les droits donnés."""
    with transaction() as conn:
        conn.execute("DELETE FROM users WHERE username=?", ("ip-" + name,))
        conn.execute("DELETE FROM access_roles WHERE id=?", ("ip-" + name,))
        conn.execute("INSERT INTO access_roles (id,label,label_key,permissions) VALUES (?,?,?,?)",
                     ("ip-" + name, "IP " + name, permissions.role_key("IP " + name), json.dumps(sorted(permissions.expand(grants)))))
        auth.create_user(conn, "ip-" + name, PASSWORD, "ip-" + name, must_change=False)
    browser = fixture.Browser()
    browser.login("ip-" + name, PASSWORD)
    return browser

# Le cas réel qui a motivé tout cela : un téléphone Android avec Tailscale. Ses données passent par le routeur de
# sous-réseau Tailscale (un LXC à 192.168.42.215) même à la maison : loco le voit depuis 192.168.42.215, et l'agent
# déclarait d'abord des IPv6 temporaires, si bien que la liste affichait une IPv6 au lieu de son adresse Wi-Fi.
PHONE = {"hostname": "OnePlus 12", "agent_version": "2.220.0", "os": {"family": "android", "name": "Android 17 · CPH2581"},
         "addresses": ["2a01:e0a:84e:fe90:d86d:e8ff:fe82:e692", "192.168.42.156", "fd7a:115c:a1e0::fd2b:9816",
                       "100.77.152.21", "10.191.197.234"],
         "interfaces": [
             {"name": "wlan0", "type": "wifi", "addresses": ["2a01:e0a:84e:fe90:d86d:e8ff:fe82:e692/64", "192.168.42.156/24"]},
             {"name": "tun0", "type": "tunnel", "addresses": ["100.77.152.21/32", "fd7a:115c:a1e0::fd2b:9816/128"]},
             {"name": "rmnet_data2", "type": "mobile", "addresses": ["10.191.197.234/30"]}]}
OLD_PHONE = {k: v for k, v in PHONE.items() if k != "interfaces"}
DOCKER_HOST = dict(LINUX, hostname="docker-host", addresses=["172.17.0.1", "192.168.42.52"],
                   interfaces=[{"name": "docker0", "type": "virtual", "addresses": ["172.17.0.1/16"]},
                               {"name": "eth0", "type": "ethernet", "addresses": ["192.168.42.52/24", "2a01:e0a::5/64", "2a01:e0a::99/64"],
                                "temporary": ["2a01:e0a::99"]}])

API_DEVICES = {"devices": [
    {"addresses": ["100.121.93.11", "fd7a:115c:a1e0::1"], "nodeId": "nRouter", "id": "1", "name": "tailscale.tail22138b.ts.net",
     "hostname": "tailscale", "os": "linux", "clientVersion": "1.106.4-t0123", "updateAvailable": False,
     "connectedToControl": True, "keyExpiryDisabled": True, "authorized": True, "isExternal": False,
     "advertisedRoutes": ["192.168.42.0/24"], "enabledRoutes": ["192.168.42.0/24"],
     "clientConnectivity": {"endpoints": ["90.1.2.3:41641", "192.168.42.215:41641"]}},
    {"addresses": ["100.77.152.21", "fd7a:115c:a1e0::fd2b:9816"], "nodeId": "nPhone", "id": "2", "name": "oneplus-12.tail22138b.ts.net.",
     "hostname": "OnePlus 12", "os": "android", "clientVersion": "v1.104.0", "updateAvailable": True,
     "connectedToControl": False, "lastSeen": "2026-12-07T20:00:00Z", "keyExpiryDisabled": False,
     "expires": "2026-12-15T00:00:00Z", "authorized": True,
     "advertisedRoutes": ["0.0.0.0/0", "::/0"], "enabledRoutes": []},
    {"addresses": ["100.66.13.106"], "nodeId": "nOther", "name": "zorin-jacques.tail22138b.ts.net", "hostname": "zorin-jacques",
     "os": "linux", "clientVersion": "1.90.0", "connectedToControl": True, "keyExpiryDisabled": False,
     "expires": "2020-01-01T00:00:00Z", "authorized": False, "advertisedRoutes": ["10.10.0.0/16"], "enabledRoutes": []},
]}


def dev_row(ident, ip):
    """Ligne de base d'un poste fictif, sans passer par l'inscription."""
    return {"id": 1, "ip": ip, "addresses": " ".join(ident["addresses"]),
            "ifaces": ipam.clean(ident) if "interfaces" in ident else ""}


class TestClassification(unittest.TestCase):
    def test_each_address_of_the_phone_is_recognized(self):
        found = {e["ip"]: e["kind"] for e in ipam.addresses(dev_row(PHONE, "192.168.42.215"))}
        self.assertEqual(found, {"192.168.42.156": "lan", "100.77.152.21": "tailscale", "fd7a:115c:a1e0::fd2b:9816": "tailscale",
                                 "10.191.197.234": "mobile", "2a01:e0a:84e:fe90:d86d:e8ff:fe82:e692": "ipv6"})

    def test_the_main_address_is_the_wifi_one_not_an_ipv6(self):
        self.assertEqual(ipam.main_address(dev_row(PHONE, "192.168.42.215")), "192.168.42.156")
        # Même avec un agent d'avant 2.220 (adresses seules) : la première IPv4 privée déclarée.
        self.assertEqual(ipam.main_address(dev_row(OLD_PHONE, "192.168.42.215")), "192.168.42.156")

    def test_the_address_seen_by_loco_wins_when_declared_but_never_a_docker_bridge(self):
        self.assertEqual(ipam.main_address(dev_row(DOCKER_HOST, "192.168.42.52")), "192.168.42.52")
        self.assertEqual(ipam.main_address(dev_row(DOCKER_HOST, "172.17.0.1")), "192.168.42.52")
        found = {e["ip"]: e for e in ipam.addresses(dev_row(DOCKER_HOST, "192.168.42.52"))}
        self.assertEqual(found["172.17.0.1"]["kind"], "virtual")
        self.assertTrue(found["2a01:e0a::99"]["temporary"])
        self.assertEqual(found["192.168.42.52"]["network"], "192.168.42.0/24")

    def test_old_agents_keep_their_order_and_the_range_decides(self):
        old = {"id": 1, "ip": "10.0.0.9", "addresses": "192.168.43.10 172.17.0.1 100.70.1.2 fd7a:115c:a1e0::5", "ifaces": ""}
        kinds = [(e["ip"], e["kind"]) for e in ipam.addresses(old)]
        self.assertEqual(kinds[0], ("192.168.43.10", "lan"))
        self.assertIn(("100.70.1.2", "cgnat"), kinds)                        # opérateur ou Tailscale : on ne sait pas
        self.assertIn(("fd7a:115c:a1e0::5", "tailscale"), kinds)               # plage propre à Tailscale
        self.assertEqual(ipam.classify("100.70.1.2", tailscale=frozenset({"100.70.1.2"})), "tailscale")

    def test_android_virtual_gateway_is_not_a_local_network(self):
        """OxygenOS (OnePlus) ajoute une carte « vgate0 » en 172.30.x.x/32 : interne au téléphone, pas un réseau local."""
        phone = dict(PHONE, interfaces=PHONE["interfaces"] + [{"name": "vgate0", "type": "", "addresses": ["172.30.240.76/32"]}])
        found = {e["ip"]: e["kind"] for e in ipam.addresses(dev_row(phone, "192.168.42.215"))}
        self.assertEqual(found["172.30.240.76"], "virtual")
        self.assertEqual(ipam.main_address(dev_row(phone, "192.168.42.215")), "192.168.42.156")

    def test_reported_interfaces_are_cleaned(self):
        dirty = {"interfaces": [{"name": "x" * 100, "type": "weird", "addresses": ["999.1.1.1/24", "127.0.0.1/8", "fe80::1/64",
                                                                                   "192.168.1.5/24", "not-an-ip"], "temporary": ["nope"]},
                                "junk", {"name": "empty", "addresses": []}] + [{"name": f"n{i}", "addresses": ["10.0.0.1"]} for i in range(30)]}
        found = json.loads(ipam.clean(dirty))
        self.assertEqual(found[0], {"name": "x" * 60, "type": "", "addresses": ["192.168.1.5/24"], "temporary": []})
        self.assertLessEqual(len(found), ipam.MAX_IFACES)
        self.assertIsNone(ipam.clean({"addresses": []}))                      # agent ancien : rien à changer


class TestLinuxAgentInterfaces(unittest.TestCase):
    def test_the_linux_agent_describes_its_cards(self):
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("loco_client_ipam", Path(__file__).resolve().parents[1] / "portal/agents/loco-client.py")
        agent = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(agent)
        out = ("2: wlp2s0    inet 192.168.1.50/24 brd 192.168.1.255 scope global dynamic wlp2s0\\       valid_lft 86000sec\n"
               "2: wlp2s0    inet6 2a01:e0a::99/64 scope global temporary dynamic \\       valid_lft 86000sec\n"
               "2: wlp2s0    inet6 2a01:e0a::5/64 scope global dynamic mngtmpaddr \\       valid_lft 86000sec\n"
               "3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\\       valid_lft forever\n"
               "6: tailscale0    inet 100.64.0.7/32 scope global tailscale0\\       valid_lft forever\n")
        with tempfile.TemporaryDirectory() as sysnet:
            os.makedirs(os.path.join(sysnet, "wlp2s0", "wireless"))
            with mock.patch.object(agent, "SYS_NET", sysnet), \
                    mock.patch.object(agent.subprocess, "run", return_value=mock.Mock(stdout=out)):
                found = {n["name"]: n for n in agent.interfaces()}
        self.assertEqual(found["wlp2s0"]["type"], "wifi")
        self.assertEqual(found["wlp2s0"]["addresses"], ["192.168.1.50/24", "2a01:e0a::99/64", "2a01:e0a::5/64"])
        self.assertEqual(found["wlp2s0"]["temporary"], ["2a01:e0a::99"])
        self.assertEqual((found["docker0"]["type"], found["tailscale0"]["type"]), ("virtual", "tunnel"))
        cleaned = {e["ip"]: e["kind"] for e in ipam.addresses({"ip": "", "addresses": "", "ifaces": ipam.clean({"interfaces": list(found.values())})})}
        self.assertEqual(cleaned["100.64.0.7"], "tailscale")
        self.assertEqual(cleaned["172.17.0.1"], "virtual")


class TestPages(FleetTest):
    def tearDown(self):
        with transaction() as conn:
            conn.execute("DELETE FROM ip_notes")
            conn.execute("DELETE FROM ip_hosts")
            conn.execute("DELETE FROM settings WHERE key IN ('ip_scan', ?, ?, ?)", (features.OPTIONAL_SETTING, tailscale.SETTING, tailscale.STATE))

    def phone(self, ident=PHONE, ip="192.168.42.215"):
        agent = Agent(ident, ip)
        agent.enroll()
        agent.checkin()
        return agent, device(agent.uid)

    def test_the_fleet_and_the_device_show_the_wifi_address_and_the_route(self):
        _agent, dev = self.phone()
        self.assertTrue(json.loads(dev["ifaces"]))                            # cartes gardées à l'inscription et au contact
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertIn('<span class="mono">192.168.42.156</span>', page)
        self.assertNotIn('<span class="mono">2a01:e0a:84e:fe90:d86d:e8ff:fe82:e692</span>', page)
        self.assertIn("via 192.168.42.215", page)
        details = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        for text in ("Adresse principale", "192.168.42.156", "Données mobiles", "rmnet_data2", "tun0", "routeur ou NAT"):
            self.assertIn(text, details)

    def test_old_agents_still_work(self):
        _agent, dev = self.phone(OLD_PHONE)
        self.assertEqual(dev["ifaces"], "")
        details = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        self.assertIn("genre déduit de la plage", details)

    def test_the_ip_plan_lists_networks_conflicts_and_free_ranges(self):
        self.phone()
        twin = Agent(dict(LINUX, hostname="clone", addresses=["192.168.42.156"],
                          interfaces=[{"name": "eth0", "type": "ethernet", "addresses": ["192.168.42.156/24"]}]), "192.168.42.156")
        twin.enroll()
        twin.checkin()
        html = self.admin.c.get("/fleet/ip").get_data(as_text=True)
        self.assertIn("192.168.42.0/24", html)
        self.assertIn("en double", html)                                    # deux postes en ligne sur 192.168.42.156
        self.assertIn("Libres (", html)
        self.assertIn("Données mobiles", html)                              # autres adresses des postes
        # Le second poste se tait depuis longtemps : il n'est plus qu'une ancienne adresse, pas un conflit.
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen='2026-01-01 00:00:00' WHERE uid=?", (twin.uid,))
        html = self.admin.c.get("/fleet/ip").get_data(as_text=True)
        self.assertNotIn("en double</span>", html)
        self.assertIn("(ancienne adresse)", html)

    def test_free_ranges_skip_everything_known(self):
        net = ipaddress.ip_network("192.168.1.0/29")
        self.assertEqual(ipam._free_ranges(net, {"192.168.1.1", "192.168.1.4"}),
                         [("192.168.1.2", "192.168.1.3", 2), ("192.168.1.5", "192.168.1.6", 2)])

    def test_notes_on_an_address(self):
        self.phone()
        r = self.admin.c.post("/fleet/ip/note", data={"csrf": self.admin.token("/fleet/ip"), "address": "192.168.42.10", "label": "Traceur A3 du bureau"})
        self.assertEqual(r.status_code, 302)
        html = self.admin.c.get("/fleet/ip").get_data(as_text=True)
        self.assertIn("Traceur A3 du bureau", html)
        self.assertNotIn("192.168.42.10 –", html)                            # la plage libre s'arrête avant l'adresse notée
        self.admin.c.post("/fleet/ip/note", data={"csrf": self.admin.token("/fleet/ip"), "address": "192.168.42.10", "label": ""})
        self.assertNotIn("Traceur A3 du bureau", self.admin.c.get("/fleet/ip").get_data(as_text=True))
        bad = self.admin.c.post("/fleet/ip/note", data={"csrf": self.admin.token("/fleet/ip"), "address": "pas une ip", "label": "x"}, follow_redirects=True)
        self.assertIn("Adresse IP invalide", bad.get_data(as_text=True))

    def test_scanning_the_server_network_finds_unknown_devices(self):
        self.phone()
        arp = ("IP address       HW type     Flags       HW address            Mask     Device\n"
               "192.168.42.254   0x1         0x2         aa:bb:cc:dd:ee:ff     *        eth0\n"
               "192.168.42.30    0x1         0x0         00:00:00:00:00:00     *        eth0\n"
               "192.168.42.31    0x1         0x2         11:22:33:44:55:66     *        eth0\n")
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(arp)
        try:
            with mock.patch.object(ipam, "ARP", f.name), mock.patch.object(ipam, "SCAN_WAIT", 0), \
                    mock.patch.object(ipam, "server_addresses", return_value=[("eth0", "192.168.42.208/24")]), \
                    mock.patch.object(ipam, "_probe") as probe, \
                    mock.patch.object(ipam, "_names", return_value={"192.168.42.254": "box.lan"}):
                html = self.admin.c.get("/fleet/ip").get_data(as_text=True)
                self.assertIn("réseau de ce serveur", html)
                self.assertIn("Analyser le réseau", html)
                r = self.admin.c.post("/fleet/ip/scan", data={"csrf": self.admin.token("/fleet/ip"), "network": "192.168.42.0/24"}, follow_redirects=True)
                self.assertIn("2 appareils répondent", r.get_data(as_text=True))
                self.assertTrue(probe.called)
                html = self.admin.c.get("/fleet/ip").get_data(as_text=True)
                self.assertIn("box.lan", html)
                self.assertIn("11:22:33:44:55:66", html)
                self.assertIn("Inconnu de loco", html)
                self.assertNotIn("192.168.42.30<", html)                    # entrée ARP incomplète : personne
                # Un réseau qui n'est pas celui du serveur ne s'analyse pas.
                r = self.admin.c.post("/fleet/ip/scan", data={"csrf": self.admin.token("/fleet/ip"), "network": "10.9.9.0/24"}, follow_redirects=True)
                self.assertIn("pas un réseau de ce serveur", r.get_data(as_text=True))
        finally:
            os.unlink(f.name)

    def test_assistants_get_the_classified_addresses(self):
        from test_mcp import Client, create
        _agent, dev = self.phone()
        client = Client(create(self.admin, "Assistant adresses", ["get_device"])[0])
        net = client.data("get_device", device=dev["hostname"])["network"]
        self.assertEqual(net["main_address"], "192.168.42.156")
        self.assertEqual(net["reached_via"], {"address": "192.168.42.215", "kind": "router_or_nat"})
        kinds = {a["address"]: a["kind"] for a in net["addresses"]}
        self.assertEqual((kinds["100.77.152.21"], kinds["10.191.197.234"]), ("tailscale", "mobile"))
        self.assertIsNone(net["tailscale"])

    def test_scan_and_notes_need_the_right(self):
        viewer = member("lecteur", ["fleet.view"])
        self.assertEqual(viewer.c.get("/fleet/ip").status_code, 200)
        self.assertNotIn("Noter", viewer.c.get("/fleet/ip").get_data(as_text=True))
        r = viewer.c.post("/fleet/ip/note", data={"csrf": viewer.token("/fleet/ip"), "address": "192.168.42.10", "label": "x"})
        self.assertEqual(r.status_code, 403)
        r = viewer.c.post("/fleet/ip/scan", data={"csrf": viewer.token("/fleet/ip"), "network": "192.168.42.0/24"})
        self.assertEqual(r.status_code, 403)


class TestTailscale(FleetTest):
    def setUp(self):
        super().setUp()
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.OPTIONAL_SETTING, '["tailscale"]'))
        tailscale._token.update(key="", value="", until=0.0)

    def tearDown(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, ?, ?)", (features.OPTIONAL_SETTING, tailscale.SETTING, tailscale.STATE))

    def api(self, devices=API_DEVICES, fail=None):
        """Faux api.tailscale.com : jeton OAuth puis liste des appareils ; garde les requêtes reçues."""
        calls = []

        def call(url, data=None, headers=None, timeout=20):
            calls.append((url, data, dict(headers or {})))
            if fail:
                raise tailscale.TailscaleError(fail)
            if url.endswith("/oauth/token"):
                return {"access_token": FAKE_ACCESS, "token_type": "Bearer", "expires_in": 3600}
            return devices
        return mock.patch.object(tailscale, "_call", side_effect=call), calls

    def link(self):
        patch, calls = self.api()
        with patch:
            r = self.admin.c.post("/tailscale/settings", data={"csrf": self.admin.token("/fleet/ip"), "mode": "oauth", "client_id": "kAbCdEf123",
                                                               "secret": FAKE_CLIENT_SECRET, "tailnet": "-"},
                                  follow_redirects=True)
        return r, calls

    def test_disabled_by_default(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (features.OPTIONAL_SETTING,))
        self.assertEqual(self.admin.c.get("/tailscale").status_code, 403)
        self.assertNotIn(">Tailscale</a>", self.admin.c.get("/fleet").get_data(as_text=True))

    def test_linking_with_an_oauth_client_reads_the_tailnet(self):
        r, calls = self.link()
        html = r.get_data(as_text=True)
        self.assertIn("Tailscale relié : 3 appareils", html)
        token_call = calls[0]
        self.assertTrue(token_call[0].endswith("/api/v2/oauth/token"))
        self.assertIn(b"grant_type=client_credentials", token_call[1])
        devices_call = calls[1]
        self.assertTrue(devices_call[0].endswith("/api/v2/tailnet/-/devices?fields=all"))
        self.assertEqual(devices_call[2]["Authorization"], "Bearer " + FAKE_ACCESS)
        # Le secret est scellé, jamais en clair dans la base ni dans la page.
        with transaction() as conn:
            stored = conn.execute("SELECT value FROM settings WHERE key=?", (tailscale.SETTING,)).fetchone()[0]
        self.assertNotIn("SECRETSECRET", stored)
        self.assertNotIn("SECRETSECRET", self.admin.c.get("/tailscale").get_data(as_text=True))
        with fixture.loco.app.test_request_context():
            self.assertEqual(tailscale.load()["secret"], FAKE_CLIENT_SECRET)

    def test_the_page_lists_devices_alerts_and_fleet_matches(self):
        Agent(PHONE, "192.168.42.215").enroll()
        self.link()
        html = self.admin.c.get("/tailscale").get_data(as_text=True)
        for text in ("tail22138b.ts.net", "100.121.93.11", "oneplus-12.tail22138b.ts.net", "1.104.0", "mise à jour disponible",
                     "expirée", "à autoriser", "nœud de sortie", "à approuver", "10.10.0.0/16", "192.168.42.0/24", "n'expire pas"):
            self.assertIn(text, html)
        self.assertIn('href="/fleet/', html)                                # le téléphone est rapproché de sa fiche
        self.assertIn("1 dans le parc", html)
        self.assertEqual(html.count('<span class="sub st warn">mise à jour disponible</span>'), 1)   # le seul client en retard

    def test_the_subnet_router_is_named_on_the_fleet_and_the_device(self):
        agent = Agent(PHONE, "192.168.42.215")
        agent.enroll()
        self.link()
        self.assertIn("via Tailscale · tailscale", self.admin.c.get("/fleet").get_data(as_text=True))
        dev = device(agent.uid)
        details = self.admin.c.get(f"/fleet/{dev['id']}").get_data(as_text=True)
        self.assertIn("routeur de sous-réseau Tailscale « tailscale »", details)
        self.assertIn("oneplus-12.tail22138b.ts.net", details)
        ip_page = self.admin.c.get("/fleet/ip").get_data(as_text=True)
        self.assertIn("Appareil du tailnet", ip_page)
        self.assertIn("100.66.13.106", ip_page)

    def test_a_refused_access_is_not_saved_and_errors_are_kept(self):
        patch, _calls = self.api(fail="Tailscale refuse l'accès (HTTP 401)")
        with patch:
            r = self.admin.c.post("/tailscale/settings", data={"csrf": self.admin.token("/fleet/ip"), "mode": "token",
                                                               "secret": FAKE_API_KEY, "tailnet": "-"}, follow_redirects=True)
        self.assertIn("Réglages non enregistrés", r.get_data(as_text=True))
        with fixture.loco.app.test_request_context():
            self.assertFalse(tailscale.configured())
        self.link()
        patch, _calls = self.api(fail="API Tailscale injoignable")
        with patch:
            r = self.admin.c.post("/tailscale/refresh", data={"csrf": self.admin.token("/fleet/ip")}, follow_redirects=True)
        html = r.get_data(as_text=True)
        self.assertIn("injoignable", html)
        self.assertIn("100.121.93.11", html)                                 # la dernière lecture reste affichée

    def test_bad_secrets_are_refused_before_any_call(self):
        patch, calls = self.api()
        with patch:
            r = self.admin.c.post("/tailscale/settings", data={"csrf": self.admin.token("/fleet/ip"), "mode": "token", "secret": "pas-une-cle"},
                                  follow_redirects=True)
        self.assertIn("tskey-", r.get_data(as_text=True))
        self.assertEqual(calls, [])

    def test_the_background_reads_again_after_five_minutes(self):
        self.link()
        patch, calls = self.api()
        with patch, mock.patch.object(tailscale, "lease", return_value=True):
            self.assertFalse(tailscale.tick())                               # lu à l'instant
            self.assertTrue(tailscale.tick(now=time.time() + tailscale.POLL + 5))
        self.assertTrue(any("/devices" in c[0] for c in calls))
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (features.OPTIONAL_SETTING,))
        with mock.patch.object(tailscale, "lease", return_value=True):
            self.assertFalse(tailscale.tick(now=time.time() + 10 * tailscale.POLL))   # fonctionnalité coupée

    def test_unlink_forgets_everything(self):
        self.link()
        r = self.admin.c.post("/tailscale/unlink", data={"csrf": self.admin.token("/fleet/ip")}, follow_redirects=True)
        self.assertIn("Tailscale délié", r.get_data(as_text=True))
        with fixture.loco.app.test_request_context():
            self.assertFalse(tailscale.configured())
            self.assertEqual(tailscale.nodes(), [])

    def test_viewers_cannot_link(self):
        viewer = member("ts", ["fleet.view", "tailscale.view"])
        self.assertEqual(viewer.c.get("/tailscale").status_code, 200)
        r = viewer.c.post("/tailscale/settings", data={"csrf": viewer.token("/tailscale"), "mode": "token", "secret": FAKE_API_KEY})
        self.assertEqual(r.status_code, 403)

    def test_normalize_survives_odd_answers(self):
        node = tailscale.normalize({"addresses": ["bad", "100.1.2.3"], "clientConnectivity": {"endpoints": ["[2a01::5]:41641", "junk"]},
                                    "expires": "0001-01-01T00:00:00Z", "lastSeen": "pas une date", "tags": "pas une liste"})
        self.assertEqual(node["addresses"], ["100.1.2.3"])
        self.assertEqual(node["endpoint_ips"], ["2a01::5"])
        self.assertEqual((node["expires"], node["last_seen"], node["tags"]), (0, 0, []))


if __name__ == "__main__":
    unittest.main()
