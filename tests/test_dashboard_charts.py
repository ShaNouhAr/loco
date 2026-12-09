"""Vue d'ensemble : historique Windows Update par jour (journaux tournants) et graphiques SVG."""
import datetime
import gzip
import html
import os
import re
import tempfile
import unittest
import urllib.parse
from unittest import mock

from test_fleet import FleetTest, Agent, LINUX, WINDOWS
from loco import config, dashboard, linux, util, wupdate
from loco.db import transaction

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def line(day, cache, size):
    stamp = f"{day.day:02d}/{MONTHS[day.month - 1]}/{day.year}:10:00:00 +0000"
    return f'192.168.43.50 [{stamp}] "GET /filestreamingservice/files/x HTTP/1.1" 200 {size} {cache} "dl.delivery.mp.microsoft.com"\n'


class TestWindowsUpdateHistory(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.log = os.path.join(self.work.name, "loco-wu.log")
        patcher = mock.patch.object(config, "WU_LOG", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)
        wupdate._DAILY.clear()
        self.today = datetime.date.today()

    def day(self, ago):
        return self.today - datetime.timedelta(days=ago)

    def test_days_span_current_rotated_and_compressed_logs(self):
        with gzip.open(self.log + ".2.gz", "wt") as f:
            f.write(line(self.day(3), "HIT", 300) + line(self.day(3), "MISS", 50))
        with open(self.log + ".1", "w") as f:
            f.write(line(self.day(1), "HIT", 100) + line(self.day(0), "HIT", 7))     # rotation en cours de journée
        with open(self.log, "w") as f:
            f.write(line(self.day(0), "HIT", 10) + line(self.day(0), "MISS", 20) + "ligne illisible\n")
        days = {d: (h, m) for d, h, m in wupdate.wu_daily(14)}
        self.assertEqual(len(days), 14)
        self.assertEqual(days[self.day(0).isoformat()], (17, 20))
        self.assertEqual(days[self.day(1).isoformat()], (100, 0))
        self.assertEqual(days[self.day(3).isoformat()], (300, 50))
        self.assertEqual(days[self.day(2).isoformat()], (0, 0))
        self.assertNotIn(self.day(14).isoformat(), days)

    def test_current_log_is_read_incrementally_and_survives_truncation(self):
        with open(self.log, "w") as f:
            f.write(line(self.day(0), "HIT", 10))
        self.assertEqual(wupdate.wu_daily(1)[0][1:], (10, 0))
        with open(self.log, "a") as f:
            f.write(line(self.day(0), "MISS", 5) + line(self.day(0), "HIT", 1)[:30])    # dernière ligne incomplète
        self.assertEqual(wupdate.wu_daily(1)[0][1:], (10, 5))
        with open(self.log, "a") as f:
            f.write(line(self.day(0), "HIT", 1)[30:])
        self.assertEqual(wupdate.wu_daily(1)[0][1:], (11, 5))
        with open(self.log, "w") as f:                                                      # copytruncate
            f.write(line(self.day(0), "HIT", 2))
        self.assertEqual(wupdate.wu_daily(1)[0][1:], (2, 0))


class TestDashboardCharts(FleetTest):
    def test_dashboard_draws_the_charts(self):
        a = Agent(WINDOWS, "192.168.43.50")
        a.enroll()
        a.checkin({"updates": [], "apps": []})
        with mock.patch("loco.wupdate.wu_daily", return_value=[("2026-10-17", 3 * 2**30, 2**30), ("2026-10-18", 0, 0)]):
            page = self.admin.c.get("/").get_data(as_text=True)
        self.assertIn("Windows Update, 14 derniers jours", page)
        self.assertIn("75 % servis par le cache", page)
        self.assertIn('class="bar-hit"', page)
        self.assertIn("17/10 : 3,00 Go depuis le cache, 1,00 Go depuis Internet", page)
        self.assertIn('class="ring-arc ring-green"', page)
        self.assertIn("Stockage", page)
        self.assertIn('class="usage-list"', page)
        self.assertNotIn("<script", page.split("Windows Update, 14 derniers jours")[1].split("Services")[0])

    def test_the_fleet_ring_has_clean_separations(self):
        """Anneau du parc : chaque tiret est suivi d'un vide plus long que le cercle (jamais répété : un éclat du premier
        arc réapparaissait juste avant midi), et rien sous les arcs (les séparations montrent le fond)."""
        from flask import render_template_string
        fleet = {"total": 13, "ring": [{"key": "green", "count": 9, "label": "à jour"}, {"key": "orange", "count": 2, "label": "x"},
                                       {"key": "red", "count": 0, "label": "y"}, {"key": "grey", "count": 2, "label": "z"}]}
        macro = '{% from "_charts.html" import status_ring %}{{ status_ring(fleet) }}'
        from loco import app
        with app.test_request_context("/"):
            svg = render_template_string(macro, fleet=fleet)
            single = render_template_string(macro, fleet={"total": 3, "ring": [{"key": "green", "count": 3, "label": "à jour"}]})
            empty = render_template_string(macro, fleet={"total": 0, "ring": [{"key": "green", "count": 0, "label": "à jour"}]})
        self.assertEqual(re.findall(r'stroke-dasharray="([^"]+)"', svg), ["67.43 100", "13.58 100", "13.58 100"])
        self.assertEqual(re.findall(r'stroke-dashoffset="([^"]+)"', svg), ["0.00", "-69.23", "-84.62"])
        self.assertNotIn("ring-track", svg)
        self.assertEqual(re.findall(r'stroke-dasharray="([^"]+)"', single), ["100.00 0"])     # cercle plein
        self.assertIn("ring-track", empty)                                                    # aucun poste : l'anneau vide

    def test_latest_additions_lead_to_their_page(self):
        deb = {"file": "acme.deb", "package": "acme-agent", "version": "1.2", "description": "", "arch": "amd64", "size": 1,
               "mtime": 1793600000, "repository": "debian/trixie", "url": "/x"}
        with transaction() as conn:
            conn.execute("DELETE FROM win_apps")
            conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect, updated_at) "
                         "VALUES ('notepad', 'Notepad++', '8.9', 'exe', '/S', 'npp.exe', ?, 'ready', '', '2026-11-02 10:00')", ("b" * 64,))
        with mock.patch.object(dashboard, "list_debs", return_value=[deb]):
            page = self.admin.c.get("/").get_data(as_text=True)
        panel = page.split("Derniers ajouts", 1)[1]
        self.assertIn('<table data-row-links>', panel)
        self.assertIn('<a class="strong-link" href="/windows-apps/software/notepad">Notepad++</a>', panel)
        # Dépôt filtré sur le paquet : comparé décodé (les anciens Werkzeug écrivent debian%2Ftrixie).
        link = urllib.parse.urlsplit(html.unescape(re.search(r'<a class="strong-link" href="([^"]+)">acme-agent</a>', panel).group(1)))
        self.assertEqual(link.path, "/linux")
        self.assertEqual(urllib.parse.parse_qs(link.query), {"repository": ["debian/trixie"], "q": ["acme-agent"]})
        self.assertEqual(self.admin.c.get("/windows-apps/software/notepad").status_code, 200)

    def test_package_filter_can_be_prefilled_from_a_link(self):
        deb = {"file": "acme.deb", "package": "acme", "version": "1", "description": "", "arch": "amd64", "size": 1,
               "mtime": 1793600000, "repository": "legacy", "url": "/x"}
        with mock.patch.object(linux, "list_debs", return_value=[deb]), mock.patch.object(linux, "LEGACY", "legacy"), \
                mock.patch.object(linux, "require_repository", return_value="/x"):
            page = self.admin.c.get('/linux?repository=legacy&q="><b>').get_data(as_text=True)
        self.assertIn('class="search-sm" value="&#34;&gt;&lt;b&gt;"', page)      # repris tel quel, et échappé

    def test_fleet_chart_follows_permissions(self):
        import test_permissions
        browser = test_permissions.TestPermissions.browser
        profile = test_permissions.TestPermissions.profile
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        viewer = browser(self, "graphiques", profile(self, "graphiques", {"dashboard.view"}))
        page = viewer.c.get("/").get_data(as_text=True)
        self.assertIn("Windows Update, 14 derniers jours", page)
        self.assertNotIn('class="chart status-ring"', page)


class TestWindowsUpdatePage(FleetTest):
    def setUp(self):
        super().setUp()
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.log = os.path.join(work.name, "loco-wu.log")
        patcher = mock.patch.object(config, "WU_LOG", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)
        wupdate._DAILY.clear()
        wupdate._CACHE.clear()
        service = mock.patch("loco.wupdate.service_active", return_value=True)   # nginx absent des VM de test
        self.nginx = service.start()
        self.addCleanup(service.stop)

    def test_page_names_known_devices_and_counts_the_last_14_days(self):
        page = self.admin.c.get("/windows-update").get_data(as_text=True)
        self.assertIn("Aucun poste n'est encore passé par loco", page)
        self.nginx.return_value = False
        self.assertIn("Le cache est arrêté (nginx)", self.admin.c.get("/windows-update").get_data(as_text=True))
        self.nginx.return_value = True
        Agent(WINDOWS, "192.168.43.50").enroll()                            # même adresse que le journal
        today = datetime.date.today()
        with open(self.log, "w") as f:
            f.write(line(today - datetime.timedelta(days=20), "MISS", 999) + line(today, "MISS", 2**20)
                    + line(today, "HIT", 3 * 2**20))
        data = self.admin.c.get("/api/wu").get_json()
        self.assertEqual(data["period"], {"hit": 3 * 2**20, "miss": 2**20, "ratio": 75})
        self.assertEqual(data["recent"][0]["name"], WINDOWS["hostname"])
        self.assertEqual([r["source"] for r in data["recent"]], ["cache", "Internet", "Internet"])
        self.assertEqual(data["clients"], 1)
        self.assertTrue(data["last"].startswith(today.isoformat()))
        page = self.admin.c.get("/windows-update").get_data(as_text=True)
        self.assertNotIn("Aucun poste n'est encore passé", page)
        self.assertIn(f'<span>{WINDOWS["hostname"]}</span><span class="sub mono">192.168.43.50</span>', page)
        self.assertIn('id="domains"', page)
        self.assertIn('class="bar-hit"', page)

    def test_only_windows_postes_are_named_and_a_shared_nat_address_names_them_all(self):
        with open(self.log, "w") as f:
            f.write(line(datetime.date.today(), "HIT", 10))
        Agent(LINUX, "192.168.43.50").enroll()                              # Debian derrière la même adresse
        self.assertEqual(self.admin.c.get("/api/wu").get_json()["recent"][0]["name"], "")
        Agent(WINDOWS, "192.168.43.50").enroll()
        Agent(dict(WINDOWS, hostname="pc-accueil"), "192.168.43.50").enroll()   # NAT : deux postes, une adresse
        recent = self.admin.c.get("/api/wu").get_json()["recent"][0]
        self.assertEqual((recent["name"], recent["shared"]), ("pc-accueil ou pc-compta", True))
        self.assertIn("adresse partagée (NAT)", self.admin.c.get("/windows-update").get_data(as_text=True))

    def test_viewers_without_fleet_rights_see_addresses_only(self):
        import test_permissions
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        viewer = test_permissions.TestPermissions.browser(
            self, "wu-lecture", test_permissions.TestPermissions.profile(self, "wu-lecture", {"wu.view"}))
        Agent(WINDOWS, "192.168.43.50").enroll()
        with open(self.log, "w") as f:
            f.write(line(datetime.date.today(), "HIT", 10))
        self.assertEqual(viewer.c.get("/api/wu").get_json()["recent"][0]["name"], "")
        page = viewer.c.get("/windows-update").get_data(as_text=True)
        self.assertNotIn('id="domains"', page)
        self.assertNotIn(WINDOWS["hostname"], page)


PROC_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo:  500000    1000    0    0    0     0          0         0   500000    1000    0    0    0     0       0          0
  eth0: 9000000   12000    0    0    0     0          0         0  4000000    9000    0    0    0     0       0          0
docker0:  700000    800    0    0    0     0          0         0   300000     400    0    0    0     0       0          0
vethab12:  100000    100    0    0    0     0          0         0   200000     100    0    0    0     0       0          0
"""
PROC_ROUTE = """Iface	Destination	Gateway 	Flags	RefCnt	Use	Metric	Mask		MTU	Window	IRTT
eth0	00000000	FE2AA8C0	0003	0	0	0	00000000	0	0	0
eth0	002AA8C0	00000000	0001	0	0	0	00FFFFFF	0	0	0
docker0	000011AC	00000000	0001	0	0	0	0000FFFF	0	0	0
"""


class TestLiveNetwork(FleetTest):
    """Réseau en direct : compteurs de l'interface de la route par défaut, débit calculé par le navigateur."""

    def counters(self, dev, route):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        paths = []
        for name, text in (("dev", dev), ("route", route)):
            path = os.path.join(work.name, name)
            if text is not None:
                with open(path, "w") as f:
                    f.write(text)
            paths.append(path)
        with mock.patch.object(util, "PROC_NET_DEV", paths[0]), mock.patch.object(util, "PROC_NET_ROUTE", paths[1]), \
                mock.patch.object(config, "WINDOWS", False):
            return util.net_counters()

    def test_default_route_interface_is_measured(self):
        self.assertEqual(self.counters(PROC_DEV, PROC_ROUTE), {"iface": "eth0", "rx": 9000000, "tx": 4000000})

    def test_without_default_route_physical_interfaces_are_summed(self):
        extra = PROC_DEV + "  eth1:  1000000   10    0    0    0     0          0         0  2000000    10    0    0    0     0       0          0\n"
        self.assertEqual(self.counters(extra, None), {"iface": "eth0, eth1", "rx": 10000000, "tx": 6000000})

    def test_missing_counters_are_reported_unavailable(self):
        self.assertIsNone(self.counters(None, None))
        page = self.admin.c.get("/").get_data(as_text=True)
        self.assertIn('data-net="/api/network"', page)
        with mock.patch("loco.dashboard.net_counters", return_value=None):
            self.assertIs(self.admin.c.get("/api/network").get_json()["available"], False)

    def test_api_returns_counters_with_a_monotonic_timestamp(self):
        with mock.patch("loco.dashboard.net_counters", return_value={"iface": "eth0", "rx": 10, "tx": 20}):
            first = self.admin.c.get("/api/network").get_json()
            second = self.admin.c.get("/api/network").get_json()
        self.assertEqual((first["available"], first["iface"], first["rx"], first["tx"]), (True, "eth0", 10, 20))
        self.assertGreaterEqual(second["t"], first["t"])

    def test_api_carries_processor_and_memory_for_the_live_curves(self):
        # Compteurs cumulés du processeur : le navigateur en déduit la charge entre deux relevés ; ils restent servis
        # même sans compteurs réseau, et valent None quand le serveur ne sait pas les lire.
        with mock.patch("loco.dashboard.net_counters", return_value=None), \
                mock.patch("loco.dashboard.cpu_counters", return_value=[1000, 400]), \
                mock.patch("loco.dashboard.mem_info", return_value={"pct": 37, "used": 1, "total": 2}):
            data = self.admin.c.get("/api/network").get_json()
        self.assertEqual((data["available"], data["cpu"], data["mem"]), (False, [1000, 400], 37))
        with mock.patch("loco.dashboard.cpu_counters", return_value=None), mock.patch("loco.dashboard.mem_info", return_value=None):
            data = self.admin.c.get("/api/network").get_json()
        self.assertEqual((data["cpu"], data["mem"]), (None, None))

    def test_processor_counters_are_total_and_idle_time(self):
        with mock.patch.object(config, "WINDOWS", False), mock.patch.object(util, "_cpu_times", return_value=(5000, 4200)):
            self.assertEqual(util.cpu_counters(), [5000, 4200])
        with mock.patch.object(config, "WINDOWS", False), mock.patch.object(util, "_cpu_times", side_effect=OSError):
            self.assertIsNone(util.cpu_counters())
        with mock.patch.object(config, "WINDOWS", True):
            self.assertIsNone(util.cpu_counters())

    def test_curves_and_refresh_zones_are_on_the_overview(self):
        page = self.admin.c.get("/").get_data(as_text=True)
        for mark in ('data-spark="cpu"', 'data-spark="mem"', 'data-refresh="attention"', 'data-refresh="fleet"', 'data-refresh="storage"',
                     'data-refresh="latest"', 'data-refresh-url="/"'):
            self.assertIn(mark, page)


if __name__ == "__main__":
    unittest.main()
