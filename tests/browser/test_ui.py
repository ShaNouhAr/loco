"""Parcours dans un vrai navigateur : vrai portail sur une base temporaire, vrai JavaScript, mêmes en-têtes de sécurité.

Ces tests couvrent ce que le client de test de Flask ne voit pas : scripts, rafraîchissement en direct, géométrie de
la page, erreurs de la console. Ils demandent Playwright et Chromium, installés seulement en CI (voir ci.yml) :
    pip install playwright && playwright install --with-deps chromium
    python3 tests/browser/test_ui.py
Sans Chromium sur la machine, LOCO_BROWSER_CDP désigne un navigateur déjà lancé et LOCO_BROWSER_PORT le port du portail,
que ce navigateur doit pouvoir joindre sur 127.0.0.1.
"""
import base64
import datetime
import hashlib
import json
import logging
import os
import select
import socket
import socketserver
from pathlib import Path
import re
import sys
import threading
import time
import unittest
from unittest import mock

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

import test_portal as fixture  # noqa: E402  (crée la base temporaire et le compte admin)
from test_fleet import Agent, LINUX, WINDOWS, device  # noqa: E402
from test_fleet_pages import add_devices  # noqa: E402
import locoadmin  # noqa: E402
from loco import alerts, app, config, dashboard, deployments, relay, wake  # noqa: E402
from loco.db import transaction  # noqa: E402

ARTIFACTS = ROOT / "test-results" / "browser"
PORT = int(os.environ.get("LOCO_BROWSER_PORT", "0"))
DESKTOP = {"width": 1440, "height": 900}
PHONE = {"width": 360, "height": 800}       # petit Android courant (les plus étroits encore répandus)
# Pages que le parcours ne doit ni suivre ni charger comme une page.
NOT_PAGES = re.compile(r"/(logout|lang|set-language|agent/|win/|apt/|rpm/|flatpak/|flathub/|ca\.crt|sw\.js|metrics|healthz)|\.(msi|deb|rpm|exe|tar|gz|json|ps1|sh)(\?|$)")
LONG = 30000            # ms : ce qui dépend d'un rafraîchissement en direct (10 à 15 s)
logging.disable(logging.INFO)


server = make_server("127.0.0.1", 0, app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
sessions_relay = relay.Relay()
assert sessions_relay.start(0)


class Front(socketserver.BaseRequestHandler):
    """Le rôle de nginx devant le portail : les connexions persistantes vont au relais, tout le reste au portail."""
    def handle(self):
        head = b""
        while b"\r\n" not in head and len(head) < 8192:
            chunk = self.request.recv(8192)
            if not chunk:
                return
            head += chunk
        path = head.split(b" ", 2)[1] if head.count(b" ") >= 2 else b""
        persistent = path in (b"/agent/relay", b"/live/ws") or re.match(rb"^/fleet/session/[0-9a-f]+/ws$", path)
        with socket.create_connection(("127.0.0.1", sessions_relay.port if persistent else server.server_port)) as backend:
            backend.sendall(head)
            pair = {self.request: backend, backend: self.request}
            while True:
                for ready in select.select(list(pair), [], [], 60)[0]:
                    data = ready.recv(65536)
                    if not data:
                        return
                    pair[ready].sendall(data)


class FrontServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


front = FrontServer(("127.0.0.1", PORT), Front)
threading.Thread(target=front.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{front.server_address[1]}"


def stamp(hours=0):
    return (datetime.datetime.now() - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def add_app(slug, name, status="ready"):
    with transaction() as conn:
        conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect, updated_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?)", (slug, name, "1.0", "exe", "/S", slug + ".exe", "b" * 64, status, "", stamp()))


def commands(action="update"):
    with transaction() as conn:
        return conn.execute("SELECT COUNT(*) FROM device_commands WHERE action=?", (action,)).fetchone()[0]


class BrowserTest(unittest.TestCase):
    viewport = DESKTOP
    signed_in = True

    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cdp = os.environ.get("LOCO_BROWSER_CDP")
        cls.browser = cls.playwright.chromium.connect_over_cdp(cdp) if cdp else cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        with transaction() as conn:
            for table in ("update_blocks", "device_commands", "device_group_members", "device_groups", "devices", "win_apps"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM settings WHERE key='fleet_red_threshold'")
            conn.execute("UPDATE users SET appearance='' WHERE username='admin'")
        fixture.reset_failures()
        dashboard._state_cache.clear()
        self.problems = []
        self.context = self.browser.new_context(viewport=self.viewport, locale="fr-FR", base_url=BASE)
        self.context.set_default_timeout(10000)
        self.page = self.watch(self.context.new_page())
        if self.signed_in:
            self.sign_in(self.page)
            self.page.wait_for_url(BASE + "/")

    def tearDown(self):
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        try:
            self.page.screenshot(path=ARTIFACTS / f"{self.id().rsplit('.', 2)[-2]}.{self._testMethodName}.png", full_page=True)
        finally:
            self.context.close()
        self.assertEqual(self.problems, [], "erreurs dans la console du navigateur")

    def watch(self, page):
        page.on("pageerror", lambda error: self.problems.append(f"{page.url} : exception : {error}"))

        def console(message):
            # Une navigation interrompt les requêtes en cours : ce n'est pas une erreur de la page.
            if message.type == "error" and not re.search(r"favicon|ERR_ABORTED|ERR_NETWORK_CHANGED", message.text):
                self.problems.append(f"{page.url} : console : {message.text}")
        page.on("console", console)
        return page

    def sign_in(self, page, password=fixture.ADMIN_PW):
        page.goto("/login")
        page.fill("[name=username]", "admin")
        page.fill("[name=password]", password)
        page.click(".auth-form button.primary")

    def confirm(self, accept=True):
        dialog = self.page.locator("dialog[open]")
        expect(dialog).to_be_visible()
        dialog.locator("[data-ok]" if accept else "[data-cancel]").click()

    def overflow(self):
        return self.page.evaluate("document.documentElement.scrollWidth - innerWidth")


class TestTopBarOnPhones(BrowserTest):
    """La barre du haut tient sur sa ligne sur un téléphone, même avec tous les menus : elle se resserre (chevrons, puis
    libellés des menus fermés) et chaque entrée garde une icône visible."""
    viewport = {"width": 360, "height": 800}

    def test_every_entry_fits_and_stays_visible(self):
        from loco import features
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, '["android"]'))
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.OPTIONAL_SETTING, '["homeassistant"]'))
        self.addCleanup(self.restore)
        for path in ("/fleet", "/system", "/"):
            self.page.goto(path)
            nav = self.page.locator(".top .nav")
            self.assertLessEqual(nav.evaluate("n => n.scrollWidth - n.clientWidth"), 0, path)
            self.assertLessEqual(self.overflow(), 0, path)
            hidden = nav.evaluate("""n => [...n.children].filter(c => ![...c.querySelectorAll(':scope > svg, :scope > span, :scope > summary > svg, :scope > summary > span')]
                                          .some(e => e.getBoundingClientRect().width > 0)).map(c => c.className)""")
            self.assertEqual(hidden, [], path)                                  # aucune entrée sans icône ni libellé
        expect(self.page.locator(".nav-admin > summary")).to_have_attribute("aria-label", "Administration")

    def restore(self):
        from loco import features
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, ?)", (features.EXPERIMENTAL_SETTING, features.OPTIONAL_SETTING))


class TestIpAddresses(BrowserTest):
    """Adresses IP et Tailscale : pages sans débordement ni erreur, sur ordinateur et sur téléphone."""

    def seed(self):
        import test_ipam
        from loco import features, tailscale
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.OPTIONAL_SETTING, '["tailscale"]'))
            tailscale._save(conn, {"mode": "oauth", "client_id": "kAbCdEf123", "secret": test_ipam.fake_key("client", "kAbCdEf123-SECRET"), "tailnet": "-"})
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (tailscale.STATE, json.dumps(
                {"at": time.time(), "devices": [tailscale.normalize(d) for d in test_ipam.API_DEVICES["devices"]], "error": ""})))
            conn.execute("INSERT OR REPLACE INTO ip_notes (address, label) VALUES ('192.168.42.10', 'Imprimante du bureau')")
        self.addCleanup(self.restore)
        phone = Agent(test_ipam.PHONE, "192.168.42.215")
        phone.enroll()
        Agent(test_ipam.DOCKER_HOST, "192.168.42.52").enroll()
        return device(phone.uid)

    def restore(self):
        from loco import features, tailscale
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, ?, ?)", (features.OPTIONAL_SETTING, tailscale.SETTING, tailscale.STATE))
            conn.execute("DELETE FROM ip_notes")

    def check(self, paths):
        for path in paths:
            self.page.goto(path)
            self.assertLessEqual(self.overflow(), 0, path)
            sub = self.page.locator(".subnav")
            if sub.count():
                self.assertLessEqual(sub.evaluate("n => n.getBoundingClientRect().right - innerWidth"), 0, path)
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            name = path.strip("/").replace("/", "-") or "home"
            self.page.screenshot(path=ARTIFACTS / f"ip-{self.viewport['width']}-{name}.png", full_page=True)

    def test_pages_fit_on_a_desktop(self):
        dev = self.seed()
        self.check(["/fleet/ip", "/tailscale", f"/fleet/{dev['id']}", "/fleet"])
        self.page.goto(f"/fleet/{dev['id']}")
        self.page.locator("[data-tab=details]").first.click()
        expect(self.page.locator("table.ip-addresses")).to_contain_text("192.168.42.156")
        expect(self.page.locator("body")).to_contain_text("routeur de sous-réseau Tailscale")
        self.assertLessEqual(self.overflow(), 0)
        self.page.screenshot(path=ARTIFACTS / "ip-1440-device-details.png", full_page=True)

    def test_pages_fit_on_a_phone(self):
        self.context.close()
        self.context = self.browser.new_context(viewport=PHONE, locale="fr-FR", base_url=BASE)
        self.page = self.watch(self.context.new_page())
        self.sign_in(self.page)
        self.page.wait_for_url(BASE + "/")
        self.viewport = PHONE
        dev = self.seed()
        self.check(["/fleet/ip", "/tailscale", f"/fleet/{dev['id']}"])


class TestAllNetworksAndQr(BrowserTest):
    """« Tous les réseaux » de la page Configuration (le champ disparaît et revient) et QR code de l'enrôlement Android,
    sans débordement ni erreur sur ordinateur et sur téléphone."""

    def appliance(self):
        import test_appliance
        agent = test_appliance.TempAgent("setUp")
        agent.setUp()
        self.addCleanup(agent.tearDown)
        from loco import appliance as appliance_view
        for patcher in (mock.patch.object(config, "APPLIANCE", True), mock.patch.object(config, "SERVER_UPDATES", True),
                        mock.patch.object(appliance_view, "locoadmin", test_appliance.locoadmin, create=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        with open(test_appliance.locoadmin.HEARTBEAT, "w") as f:
            f.write("vivant")

    def android(self):
        from loco import features
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, '["android"]'))
        self.addCleanup(self.restore)

    def restore(self):
        from loco import features
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, 'android_qr_links')", (features.EXPERIMENTAL_SETTING,))

    def shoot(self, name):
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(path=ARTIFACTS / f"any-{self.viewport['width']}-{name}.png", full_page=True)

    def test_all_networks_hides_the_field(self):
        self.appliance()
        self.page.goto("/system/configuration")
        field = self.page.locator('input[name="ALLOW"]')
        expect(field).to_be_visible()
        self.page.locator('input[name="ALLOW_MODE"][value="any"]').check(force=True)
        expect(field).to_be_hidden()
        expect(field).to_be_disabled()
        expect(self.page.locator("body")).to_contain_text("« any » d")
        self.assertLessEqual(self.overflow(), 0)
        self.shoot("configuration")
        self.page.locator('input[name="ALLOW_MODE"][value="list"]').check(force=True)
        expect(field).to_be_visible()

    def test_qr_code_on_the_enrollment_page(self):
        self.android()
        self.page.goto("/enrollment#android")
        tab = self.page.locator('[data-tab="android"]')
        if tab.count():
            tab.first.click()
        expect(self.page.locator(".enroll-qr svg")).to_be_visible()
        self.assertLessEqual(self.overflow(), 0)
        self.shoot("enrollment")

    def test_on_a_phone(self):
        self.context.close()
        self.context = self.browser.new_context(viewport=PHONE, locale="fr-FR", base_url=BASE)
        self.page = self.watch(self.context.new_page())
        self.sign_in(self.page)
        self.page.wait_for_url(BASE + "/")
        self.viewport = PHONE
        self.appliance()
        self.android()
        for path, name in (("/system/configuration", "configuration"), ("/enrollment#android", "enrollment")):
            self.page.goto(path)
            tab = self.page.locator('[data-tab="android"]')
            if name == "enrollment" and tab.count():
                tab.first.click()
            self.assertLessEqual(self.overflow(), 0, path)
            self.shoot(name)


class TestSignIn(BrowserTest):
    signed_in = False

    def test_wrong_then_right_password(self):
        self.sign_in(self.page, "mauvais-mot-de-passe")
        expect(self.page).to_have_url(re.compile(r"/login"))
        self.problems[:] = [p for p in self.problems if "401" not in p]      # refus attendu du serveur
        self.sign_in(self.page)
        expect(self.page.locator("h1")).to_have_text("Vue d'ensemble")


class EveryPage(BrowserTest):
    """Toutes les pages atteignables depuis les menus : aucune erreur, aucun ascenseur horizontal."""

    def crawl(self):
        ids = add_devices(3, prefix="poste", updates=4, inventory='{"updates": [{"name": "curl", "version": "1", "security": true}]}')
        add_app("7-zip", "7-Zip")
        add_app("gimp", "GIMP", "error")
        seen, queue, broken, wide = set(), ["/", f"/fleet/{ids[0]}", "/windows-apps/software/7-zip", "/account"], [], []
        request = self.context.request
        while queue and len(seen) < 150:
            path = queue.pop(0)
            if path in seen or NOT_PAGES.search(path):
                continue
            seen.add(path)
            head = request.get(path, max_redirects=0)
            if head.status in (301, 302) or "text/html" not in head.headers.get("content-type", "") or "content-disposition" in head.headers:
                continue
            response = self.page.goto(path, wait_until="load")
            if response.status >= 400:
                broken.append(f"{path} : {response.status}")
                continue
            if self.overflow() > 1:
                wide.append(f"{path} : {self.overflow()} px")
            for href in self.page.eval_on_selector_all(
                    "nav a[href], .nav a[href], .nav-panel a[href], .subnav a[href]", "links => links.map(a => a.getAttribute('href'))"):
                target = re.split(r"[?#]", href)[0]         # une page par adresse : ses filtres ne changent pas le gabarit
                if target.startswith("/") and target not in seen:
                    queue.append(target)
        print(f"{len(seen)} adresses visitées : {' '.join(sorted(seen))}", file=sys.stderr)
        missing = {"/", "/fleet", "/fleet/updates", "/fleet/settings", "/system", "/system/ha", "/windows-apps", "/windows-update", "/linux", "/account"} - seen
        self.assertEqual(missing, set(), "le parcours n'a pas atteint ces pages")
        self.assertEqual(broken, [])
        self.assertEqual(wide, [], "ascenseur horizontal")


class TestEveryPageDesktop(EveryPage):
    def test_every_page(self):
        self.crawl()


class TestEveryPagePhone(EveryPage):
    viewport = PHONE

    def test_every_page(self):
        self.crawl()


class TestFleet(BrowserTest):
    def setUp(self):
        super().setUp()
        add_devices(4, prefix="urgent", updates=40)
        add_devices(3, prefix="eteint", last_seen=stamp(3))
        add_devices(120, prefix="pc")

    def next_page(self):
        self.page.locator(".fleet-pager a", has_text="Suivante").click()

    def pick(self, filter_label, choice):
        """Ouvre une liste de filtre et choisit une ligne."""
        self.page.locator(f"summary[aria-label='{filter_label}']").click()
        self.page.locator("details.filter[open] .menu-item", has_text=re.compile(r"^\s*" + re.escape(choice))).first.click()

    def test_pages_keep_the_most_urgent_first_and_the_filters(self):
        self.page.goto("/fleet")
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(50)
        expect(self.page.locator(".host").first).to_have_text("urgent-000")
        expect(self.page.locator(".fleet-pager")).to_contain_text("Page 1 sur 3 · 127 postes")
        self.next_page()
        expect(self.page).to_have_url(re.compile(r"page=2"))
        self.pick("Filtrer par système", "Windows")
        expect(self.page).not_to_have_url(re.compile(r"page="))
        expect(self.page).to_have_url(re.compile(r"os=windows"))

    def test_search_finds_a_machine_on_another_page_and_keeps_the_cursor(self):
        self.page.goto("/fleet")
        expect(self.page.locator(".host", has_text="pc-119")).to_have_count(0)
        box = self.page.locator("[name=q]")
        box.click()
        self.page.keyboard.type("PC-11", delay=30)
        expect(self.page).to_have_url(re.compile(r"q=PC-11"))
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(10)
        expect(box).to_be_focused()
        self.page.keyboard.type("9", delay=30)
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(1)
        expect(self.page.locator(".host")).to_have_text("pc-119")
        self.assertEqual(box.evaluate("e => [e.selectionStart, e.value.length]"), [6, 6])

    def test_no_result_offers_to_clear(self):
        self.page.goto("/fleet?q=introuvable")
        self.page.get_by_role("link", name="Effacer la recherche").click()
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(50)

    def test_selection_follows_pages_and_only_what_is_selected_is_updated(self):
        self.page.goto("/fleet")
        boxes = self.page.locator("[data-select]")
        bar = self.page.locator("[data-select-bar]")
        expect(bar).to_be_hidden()
        boxes.nth(0).check()
        boxes.nth(1).check()
        expect(bar).to_contain_text("2 postes sélectionnés")
        self.next_page()
        expect(self.page).to_have_url(re.compile(r"page=2"))
        expect(bar).to_contain_text("dont 2 hors de cette page")
        boxes.nth(0).check()
        expect(bar).to_contain_text("3 postes sélectionnés")
        self.page.locator("[data-select-submit].primary").click()
        self.confirm(accept=False)
        self.assertEqual(commands(), 0)
        self.page.locator("[data-select-submit].primary").click()
        self.confirm()
        expect(bar).to_be_hidden(timeout=LONG)
        self.assertEqual(commands(), 3)
        self.assertIn(self.page.evaluate("sessionStorage.getItem('loco-fleet-selection')"), (None, "[]"))

    def test_select_all_only_covers_the_page(self):
        self.page.goto("/fleet")
        self.page.locator("[data-select-all]").check()
        expect(self.page.locator("[data-select-bar]")).to_contain_text("50 postes sélectionnés")
        self.next_page()
        expect(self.page).to_have_url(re.compile(r"page=2"))
        expect(self.page.locator("[data-select-all]")).not_to_be_checked()
        self.page.locator("[data-select-clear]").click()
        expect(self.page.locator("[data-select-bar]")).to_be_hidden()

    def test_offline_filter_and_second_click_removes_it(self):
        self.page.goto("/fleet")
        self.pick("Filtrer par situation", "Hors ligne")
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(3)
        expect(self.page.locator("summary[aria-label='Filtrer par situation']")).to_contain_text("Hors ligne")
        self.pick("Filtrer par situation", "Toutes les situations")
        expect(self.page).not_to_have_url(re.compile(r"voir="))

    def test_the_system_list_filters_by_distribution_and_closes_on_escape(self):
        add_devices(2, start=500, prefix="deb", family="debian", os_name="Debian GNU/Linux 13 (trixie)")
        add_devices(1, start=510, prefix="ubu", family="debian", os_name="Ubuntu 24.04.1 LTS")
        self.page.goto("/fleet")
        summary = self.page.locator("summary[aria-label='Filtrer par système']")
        summary.click()
        menu = self.page.locator("details.filter[open] .menu-list")
        expect(menu.locator(".menu-item.sub", has_text="Debian")).to_be_visible()
        self.assertLessEqual(self.overflow(), 0)
        self.page.keyboard.press("Escape")
        expect(menu).to_have_count(0)
        self.pick("Filtrer par système", "Ubuntu")
        expect(self.page).to_have_url(re.compile(r"dist=ubuntu"))
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(1)
        expect(summary).to_contain_text("Ubuntu")
        self.page.get_by_role("link", name="Effacer les filtres").click()
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(50)

    def test_update_all_says_what_it_really_does(self):
        self.page.goto("/fleet?os=linux")
        button = self.page.locator('[data-open="#update-all"]')
        expect(button).to_contain_text("(4)")
        button.click()
        dialog = self.page.locator("#update-all")
        expect(dialog).to_contain_text("Mettre à jour 4 postes ?")
        dialog.locator(".btn.primary").click()
        expect(self.page).to_have_url(re.compile(r"/fleet/updates"))
        self.assertEqual(commands(), 4)


class TestFleetFitsItsFrame(BrowserTest):
    """Retour de Thomas (2.225.0) : de longs noms d'appareil et « Mettre à jour vers Windows 11, version 26H2 » élargissaient
    le tableau au-delà de son cadre ; la colonne d'actions finissait coupée (« Me… »), à toutes les largeurs."""
    def setUp(self):
        super().setUp()
        release = {"kind": "windows", "id": "ece31378-7abf-486e-8e0a-22629c1b9982", "name": "Windows 11, version 26H2", "version": "26H2"}
        with_release = json.dumps({"updates": [{"name": "2026-12 Correctif cumulatif", "version": "", "security": True}], "release": release})
        metrics = json.dumps({"at": int(time.time()), "cpu": 3, "mem_total": 100, "mem_used": 16,
                              "disks": [{"mount": "C:", "fs": "NTFS", "total": 100, "used": 37}]})
        add_devices(1, prefix="pandora", software_updates=1, os_name="Microsoft Windows Server 2025 Standard (10.0.26100)", metrics=metrics)
        add_devices(1, prefix="thomas-voyage", updates=1, software_updates=1, inventory=with_release, metrics=metrics,
                    os_name="Microsoft Windows 11 Professionnel 25H2 (10.0.26200)")
        for name in ("Honor 400 5G de voyage de Thomas", "HONOR 400 Lite de Thomas"):
            dev_id = add_devices(1, prefix="phone", family="android", os_name="Android 16 · ABR-NX1", metrics=metrics)[0]
            with transaction() as conn:
                conn.execute("UPDATE devices SET hostname=? WHERE id=?", (name, dev_id))
                conn.execute("INSERT INTO device_commands (device_id, action, state, created_at, created_by, sent_at) VALUES (?,?,?,?,?,?)",
                             (dev_id, "agent-update", "running", stamp(), "admin", stamp()))

    def test_the_row_actions_stay_inside_the_table_at_every_width(self):
        for width in (1600, 1366, 1280, 1024, 900, 760):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                self.page.goto("/fleet")
                expect(self.page.locator("#fleet-table .row-acts button").first).to_be_visible()
                cut = self.page.evaluate("""() => {
                    const wrap = document.querySelector('#fleet-table').closest('.table-wrap').getBoundingClientRect();
                    return [...document.querySelectorAll('#fleet-table .row-acts > *')]
                        .filter(e => { const r = e.getBoundingClientRect(); return r.right > wrap.right + 0.5 || r.left < wrap.left - 0.5; })
                        .map(e => e.textContent.trim());
                }""")
                self.assertEqual(cut, [])
                buttons = self.page.locator("#fleet-table tr", has_text="thomas-voyage").locator(".row-acts button")
                expect(buttons).to_have_text(["Tout mettre à jour", "Mettre à jour système", "Mettre à jour logiciels"])
                for button in buttons.all():
                    expect(button.locator(".ui-icon")).to_be_visible()
                self.assertEqual(self.page.evaluate("(w => w.scrollWidth - w.clientWidth)(document.querySelector('#fleet-table').closest('.table-wrap'))"), 0)
                self.assertLessEqual(self.overflow(), 0)

    def test_an_update_button_stays_on_the_list(self):
        self.page.goto("/fleet?q=thomas-voyage")
        row = self.page.locator("#fleet-table tr", has_text="thomas-voyage")
        row.get_by_role("button", name="Mettre à jour logiciels").click()
        expect(row).to_contain_text("mise à jour en attente")
        expect(row.locator(".upd-btn")).to_have_count(0)
        self.assertEqual(self.page.url, BASE + "/fleet?q=thomas-voyage")                      # même page, même filtre


class TestContainersInMyFleet(BrowserTest):
    """Conteneurs LXC d'un Proxmox relié, choisis sur la page du serveur : ceux que loco gère sont dans Mon parc (poste
    quand l'agent y est, sinon son installation, son échec ou son attente), les autres non ; « Démarrer » pour un
    conteneur arrêté ; rien ne déborde, du bureau au téléphone."""
    def setUp(self):
        super().setUp()
        from loco import features
        lxc = {"type": "lxc", "node": "pve", "template": False, "backups": [], "count": 0}
        api = {"version": "9.2.21", "storages": [], "nodes": ["pve"], "missing": [],
               "node_status": {"pve": {"online": True, "cpu": 12.5, "cpus": 8, "mem": 8 * 2 ** 30, "mem_total": 32 * 2 ** 30,
                                       "disk": 20 * 2 ** 30, "disk_total": 100 * 2 ** 30, "uptime": 3600}},
               "guests": [dict(lxc, vmid=106, name="mc-shatoro", status="running",
                               resources={"cpu": 1.5, "mem": 600 * 2 ** 20, "mem_total": 8 * 2 ** 30, "disk": 3 * 2 ** 30, "disk_total": 10 * 2 ** 30}),
                          dict(lxc, vmid=111, name="seedzone-avec-un-nom-un-peu-long", status="stopped"),
                          dict(lxc, vmid=112, name="ca-non-gere", status="running"),
                          dict(lxc, vmid=113, name="npm", status="stopped")]}
        survey = {"hostname": "pve", "pve": "9.2.21", "updates": [], "removals": [], "reboot_required": False,
                  "containers": [{"vmid": 106, "hostname": "mc-shatoro", "ostype": "debian", "ips": ["192.168.42.210"], "ifs": ["eth0"],
                                  "running": True, "os": "Debian GNU/Linux 13 (trixie)", "agent": "none"},
                                 {"vmid": 111, "hostname": "seedzone-avec-un-nom-un-peu-long", "ostype": "debian", "ips": ["192.168.42.207"],
                                  "ifs": ["eth0"], "running": False, "os": "", "agent": ""},
                                 {"vmid": 112, "hostname": "ca-non-gere", "ostype": "debian", "ips": ["192.168.42.212"], "ifs": ["eth0"],
                                  "running": True, "os": "Debian GNU/Linux 13 (trixie)", "agent": "none"}]}
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.OPTIONAL_SETTING, '["proxmox"]'))
            conn.execute("DELETE FROM proxmox_hosts")
            host = conn.execute("INSERT INTO proxmox_hosts (name, host, port, token_id, secret, fingerprint, info, checked, created_at, "
                                "host_key, sys_info, sys_checked, lxc_auto) VALUES ('Proxmox (pve)', '192.0.2.10', 8006, 'loco@pve!loco', 'x', ?, ?, ?, ?, ?, ?, ?, 1)",
                                ("AB" * 32, json.dumps(api), time.time(), stamp(), "ssh-ed25519 AAAA", json.dumps(survey), time.time())).lastrowid
            conn.execute("INSERT INTO proxmox_lxc (host_id, vmid, managed, changed_by) VALUES (?, 112, 0, 'admin')", (host,))
            conn.execute("INSERT INTO proxmox_system_jobs (host_id, action, label, state, output, created_at, finished_at, created_by, "
                         "guest_vmid, guest_node, guest_name) VALUES (?, 'lxc-agent', 'mc-shatoro · LXC 106', 'failed', ?, ?, ?, 'loco', 106, 'pve', 'mc-shatoro')",
                         (host, "loco-client : server unreachable at https://loco:8443", stamp(), stamp()))
        self.host = host
        dev_id = add_devices(1, prefix="npm", family="debian", os_name="Debian GNU/Linux 13 (trixie)", last_seen=stamp(3),
                             lxc_host=host, lxc_vmid=113)[0]
        with transaction() as conn:
            conn.execute("UPDATE devices SET hostname='npm' WHERE id=?", (dev_id,))
        self.addCleanup(self.forget)

    def forget(self):
        from loco import features
        with transaction() as conn:
            conn.execute("DELETE FROM proxmox_hosts")
            conn.execute("DELETE FROM settings WHERE key=?", (features.OPTIONAL_SETTING,))

    def fits(self, table):
        self.assertEqual(self.page.evaluate("(w => w.scrollWidth - w.clientWidth)(document.querySelector(%r).closest('.table-wrap'))" % table), 0)
        self.assertLessEqual(self.overflow(), 0)

    def test_only_the_device_changing_state_lights_up(self):
        # Le LXC arrêté partage le lien du nœud et son voyant gris n'a pas de classe de couleur.
        add_devices(1, prefix="portable", last_seen=stamp(3))
        self.page.goto("/fleet")
        rows = self.page.locator("#fleet-table tbody")
        expect(rows.locator(".px-row a.host")).to_have_attribute("href", f"/proxmox/{self.host}")
        expect(rows.locator(f'.lxc-row[data-key="lxc-{self.host}-111"] a.host')).to_have_attribute("href", f"/proxmox/{self.host}")
        for seen, state in ((stamp(), "ok"), (stamp(3), "err")):
            with transaction() as conn:
                conn.execute("UPDATE devices SET last_seen=? WHERE hostname='portable-000'", (seen,))
            light = rows.locator("tr", has_text="portable-000").locator(".device-availability")
            expect(light).to_have_class(re.compile(r"\b" + state + r"\b"), timeout=LONG)
            self.assertEqual(rows.locator("tr.changed a.host").all_text_contents(), ["portable-000"])

    def test_managed_containers_are_in_my_fleet_and_fit(self):
        for width in (1440, 1024, 760, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                self.page.goto("/fleet")
                failed = self.page.locator("#fleet-table tbody tr", has_text="mc-shatoro")
                expect(failed).to_contain_text("Installation de l'agent en échec")
                expect(failed).to_contain_text("Debian 13 (trixie) · LXC 106 · Proxmox (pve)")
                expect(failed.get_by_role("button", name="Réessayer")).to_be_visible()
                stopped = self.page.locator("#fleet-table tbody tr", has_text="seedzone-avec-un-nom-un-peu-long")
                expect(stopped).to_contain_text("Conteneur arrêté : agent posé à son démarrage")
                expect(stopped.get_by_role("button", name="Démarrer")).to_be_visible()
                device = self.page.locator("#fleet-table tbody tr", has_text="LXC 113")
                expect(device.get_by_role("button", name="Démarrer")).to_be_visible()     # poste : démarré par son nœud
                expect(device.locator("svg.device-icon[aria-label='Conteneur LXC']")).to_be_visible()
                expect(self.page.locator("#fleet-table")).not_to_contain_text("ca-non-gere")   # non géré : hors de Mon parc
                self.fits("#fleet-table")

    def test_the_server_page_chooses_the_containers(self):
        for width in (1440, 760, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                self.page.goto(f"/proxmox/{self.host}#conteneurs")
                section = self.page.locator("#conteneurs")
                expect(section).to_contain_text("3 gérés par loco")
                expect(section.get_by_role("switch", name="Installer l'agent automatiquement dans les conteneurs")).to_be_checked()
                expect(section.get_by_role("switch", name="ca-non-gere géré par loco")).not_to_be_checked()
                expect(section.get_by_role("switch", name="npm géré par loco")).to_be_checked()
                expect(section.locator("tr", has_text="npm")).to_contain_text("agent installé")
                expect(section.locator("tr", has_text="mc-shatoro")).to_contain_text("installation de l'agent en échec")
                self.fits(".px-lxc")
        self.page.set_viewport_size(DESKTOP)
        self.page.goto(f"/proxmox/{self.host}#conteneurs")
        switch = self.page.locator("#conteneurs").get_by_role("switch", name="npm géré par loco")
        switch.scroll_into_view_if_needed()
        switch.click()
        expect(self.page.locator("dialog[open]")).to_contain_text("Retirer l’agent de npm ?")
        self.confirm(accept=False)
        expect(self.page.locator("#conteneurs").get_by_role("switch", name="npm géré par loco")).to_be_checked()


class TestUninstallFromTheDevicePage(BrowserTest):
    """Désinstaller n'importe quel logiciel depuis la fiche : corbeille sur chaque programme Windows (et application du
    Store), confirmation, état « en attente » sur la ligne ; sous Linux, la confirmation de ce qui partirait avec — sans
    rien faire déborder, du bureau au téléphone."""
    APPS = [{"name": "7-Zip 24.09 (x64 edition)", "version": "24.09", "publisher": "Igor Pavlov", "key": "m64:{3E4A1F2B-1C2D-4E5F-8A9B-0C1D2E3F4A5B}", "how": "msi"},
            {"name": "Discord avec un nom de programme assez long pour tenir sur deux lignes", "version": "1.0.9200", "publisher": "Discord Inc.",
             "key": "u:S-1-5-21-1111111111-2222222222-3333333333-1001:Discord", "how": "quiet", "user": "ninou"},
            {"name": "Vieux pilote", "version": "1.0", "publisher": "ACME", "key": "m32:Vieux pilote", "how": "none"}]

    def test_windows_programs_and_store_apps(self):
        agent = Agent(WINDOWS, "192.168.47.30")
        agent.enroll()
        agent.checkin({"updates": [], "apps": self.APPS, "store_apps": [{"name": "Microsoft.BingWeather", "version": "4.53", "publisher": "8wekyb3d8bbwe", "signature": "Store"}]})
        dev = device(agent.uid)
        for width in (1440, 760, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                self.page.goto(f"/fleet/{dev['id']}#logiciels")
                row = self.page.locator("#installed tbody tr", has_text="7-Zip")
                expect(row.get_by_role("button", name="Désinstaller 7-Zip 24.09 (x64 edition)")).to_be_visible()
                expect(self.page.locator("#installed tbody tr", has_text="Discord")).to_contain_text("pour ninou")
                expect(self.page.locator("#installed tbody tr", has_text="Vieux pilote")).to_contain_text("à la main")
                expect(self.page.locator("#store-apps").get_by_role("button", name="Désinstaller Microsoft.BingWeather")).to_be_visible()
                self.assertLessEqual(self.overflow(), 0)
        self.page.set_viewport_size(DESKTOP)
        self.page.goto(f"/fleet/{dev['id']}#logiciels")
        self.page.locator("#installed tbody tr", has_text="7-Zip").get_by_role("button", name="Désinstaller 7-Zip 24.09 (x64 edition)").click()
        expect(self.page.locator("dialog[open]")).to_contain_text("Windows Installer le retire sans fenêtre")
        self.confirm()
        expect(self.page.locator("#installed tbody tr", has_text="7-Zip")).to_contain_text("désinstallation en attente", timeout=LONG)
        self.assertEqual(agent.checkin().get_json()["commands"][0]["kind"], "program")

    def test_linux_asks_before_taking_dependants(self):
        agent = Agent(LINUX, "192.168.47.31")
        agent.enroll()
        packages = [{"name": "curl", "version": "8.14", "arch": "amd64", "manual": True, "size": 1},
                    {"name": "libcurl4t64", "version": "8.14", "arch": "amd64", "manual": False, "size": 1}]
        agent.checkin({"updates": [], "packages": packages})
        dev = device(agent.uid)
        self.page.goto(f"/fleet/{dev['id']}#paquets")
        self.page.locator("#packages tbody tr", has_text="libcurl4t64").get_by_role("button", name="Désinstaller libcurl4t64").click()
        self.confirm()
        expect(self.page.locator("#packages tbody tr", has_text="libcurl4t64")).to_contain_text("désinstallation en attente", timeout=LONG)
        cmd = agent.checkin().get_json()["commands"][0]
        agent.result(cmd["id"], "failed", "Rien n'a été désinstallé : confirmation demandée.\n@@also curl")
        for width in (1440, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                self.page.goto(f"/fleet/{dev['id']}#paquets")
                note = self.page.locator(".removal-confirm")
                expect(note).to_contain_text("1 autre paquet en dépend et partirait avec : curl.")
                expect(note.get_by_role("button", name="Désinstaller quand même")).to_be_visible()
                self.assertLessEqual(self.overflow(), 0)
        self.page.set_viewport_size(DESKTOP)
        self.page.goto(f"/fleet/{dev['id']}#historique")
        expect(self.page.locator("[data-panel=historique]")).to_contain_text("à confirmer")
        expect(self.page.locator("[data-panel=historique]")).not_to_contain_text("@@also")


class TestRefreshInPlace(BrowserTest):
    """Mon parc suit le parc sans se recharger : seules les zones marquées [data-refresh] sont remplacées."""

    def test_a_machine_coming_back_only_changes_its_row(self):
        add_devices(3, prefix="pc")
        add_devices(1, prefix="eteint", last_seen=stamp(3))
        self.page.goto("/fleet")
        self.page.evaluate("window.notReloaded = true")
        row = self.page.locator("#fleet-table tbody tr", has_text="eteint-000")
        expect(row.locator(".device-availability")).to_have_class(re.compile(r"\berr\b"))
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE hostname='eteint-000'", (stamp(),))
        expect(row.locator(".device-availability")).to_have_class(re.compile(r"\bok\b"), timeout=LONG)
        self.assertTrue(self.page.evaluate("window.notReloaded || null"), "la liste devait suivre sans se recharger")
        expect(self.page.locator("#fleet-table tbody tr.changed")).to_have_count(1)      # elle seule est éclairée
        row.locator("td").nth(2).click()                                                 # la ligne remplacée reste cliquable
        expect(self.page).to_have_url(re.compile(r"/fleet/\d+$"))

    def test_the_update_all_window_follows_the_button(self):
        add_devices(2, prefix="retard", updates=3)
        add_devices(1, prefix="pc")
        self.page.goto("/fleet")
        self.page.evaluate("window.notReloaded = true")
        button = self.page.locator("[data-open='#update-all']")
        expect(button).to_contain_text("(2)")
        with transaction() as conn:
            conn.execute("UPDATE devices SET updates=3 WHERE hostname='pc-000'")
        expect(button).to_contain_text("(3)", timeout=LONG)
        self.assertTrue(self.page.evaluate("window.notReloaded || null"), "la liste devait suivre sans se recharger")
        button.click()
        dialog = self.page.locator("dialog#update-all")
        expect(dialog.locator("h2")).to_have_text("Mettre à jour 3 postes ?")
        expect(dialog.locator("[name=wave_size]")).to_be_hidden()
        dialog.locator("label", has_text="Par vagues").click()                           # les choix du formulaire remplacé vivent
        expect(dialog.locator("[name=wave_size]")).to_be_visible()

    def test_nothing_is_replaced_under_an_open_menu_but_the_rest_follows(self):
        add_devices(2, prefix="pc")
        add_devices(1, prefix="eteint", last_seen=stamp(3))
        self.page.goto("/fleet")
        self.page.evaluate("""() => { const d = document.createElement('details'); d.id = 'essai'; d.className = 'menu'; d.open = true;
                                      document.querySelector('[data-refresh=actions]').appendChild(d); }""")
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE hostname='eteint-000'", (stamp(),))
        # La liste suit (le serveur prévient), la zone du menu ouvert attend, et la page le dit.
        expect(self.page.locator("tr", has_text="eteint-000").locator(".device-availability")).to_have_class(re.compile(r"\bok\b"), timeout=LONG)
        expect(self.page.locator("#essai")).to_have_count(1)
        expect(self.page.locator(".live-paused")).to_contain_text("Actualisation en pause")
        self.page.evaluate("document.getElementById('essai').remove()")                   # menu refermé : la zone rattrape
        expect(self.page.locator(".live-paused")).to_have_count(0, timeout=LONG)

    def test_a_first_machine_reloads_the_page(self):
        # La liste n'existe pas encore : la structure diffère, la page se recharge comme avant.
        self.page.goto("/fleet")
        self.page.evaluate("window.notReloaded = true")
        expect(self.page.locator("#fleet-table")).to_have_count(0)
        add_devices(1, prefix="premier")
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(1, timeout=LONG)
        self.assertIsNone(self.page.evaluate("window.notReloaded || null"))


class TestLiveRefresh(BrowserTest):
    """Pages suivies en direct : elles s'actualisent en place, jamais sous les doigts, ni sur une page d'erreur."""

    def finish(self, agent, action="scan", output="Inventaire transmis."):
        """Une action demandée au poste, prise à son contact puis rendue réussie."""
        with transaction() as conn:
            conn.execute("INSERT INTO device_commands (device_id, action, created_at, created_by) VALUES (?,?,?,?)",
                         (device(agent.uid)["id"], action, stamp(), "admin"))
        cmd = agent.checkin().get_json()["commands"][0]["id"]
        agent.result(cmd, "success", output)
        return cmd

    def test_device_page_follows_a_finished_action_without_reloading(self):
        agent = Agent(LINUX, "192.168.47.10")
        agent.enroll()
        agent.checkin({"updates": []})
        dev_id = device(agent.uid)["id"]
        self.page.goto(f"/fleet/{dev_id}#historique")
        self.page.evaluate("window.notReloaded = true")
        expect(self.page.locator("[data-panel=historique]")).to_contain_text("Aucune action")
        self.finish(agent)
        expect(self.page.locator("[data-panel=historique] .st.ok")).to_have_count(1, timeout=LONG)
        self.assertTrue(self.page.evaluate("window.notReloaded || null"), "la fiche devait suivre sans se recharger")
        expect(self.page.locator("[data-tab=historique]")).to_have_attribute("aria-selected", "true")   # onglet gardé

    def test_an_open_window_and_an_open_log_survive_the_refresh(self):
        agent = Agent(LINUX, "192.168.47.11")
        agent.enroll()
        agent.checkin({"updates": []})
        dev_id = device(agent.uid)["id"]
        self.finish(agent, output="ligne 1\nligne 2")
        self.page.goto(f"/fleet/{dev_id}#historique")
        self.page.locator("[data-panel=historique] summary", has_text="Journal").click()
        self.page.click("summary[aria-label='Autres actions']")
        self.page.locator("button.menu-item", has_text="Nom personnalisé").click()
        dialog = self.page.locator("dialog#rename")
        expect(dialog).to_be_visible()
        self.page.evaluate("window.notReloaded = true")
        self.finish(agent)
        self.page.wait_for_timeout(13000)                                       # un relevé au moins (toutes les 10 s)
        expect(dialog).to_be_visible()                                           # rien n'a bougé sous les doigts
        expect(self.page.locator("[data-panel=historique] .st.ok")).to_have_count(1)
        dialog.locator("button", has_text="Annuler").click()
        expect(self.page.locator("[data-panel=historique] .st.ok")).to_have_count(2, timeout=LONG)   # puis la fiche suit
        expect(self.page.locator("[data-panel=historique] details[open]", has_text="Journal")).to_have_count(1)   # journal resté ouvert
        self.assertTrue(self.page.evaluate("window.notReloaded || null"))

    def test_ticked_updates_are_never_unticked_by_a_refresh(self):
        agent = Agent(LINUX, "192.168.47.12")
        agent.enroll()
        agent.checkin({"updates": [{"name": "curl", "version": "8.14", "security": False}, {"name": "vim", "version": "9.1", "security": False}]})
        dev_id = device(agent.uid)["id"]
        self.page.goto(f"/fleet/{dev_id}")
        self.page.locator("input[name=only][value=curl]").check()
        self.finish(agent)
        self.page.wait_for_timeout(13000)
        expect(self.page.locator("input[name=only][value=curl]")).to_be_checked()

    def test_fleet_list_does_not_reload_onto_an_error_page(self):
        add_devices(2, prefix="pc")
        add_devices(1, prefix="eteint", last_seen=stamp(3))
        self.page.goto("/fleet")
        self.page.evaluate("window.notReloaded = true")
        # Le portail redémarre (mise à jour) : chaque relecture de la page échoue un moment.
        self.page.route(re.compile(r".*/fleet(\?.*)?$"), lambda route: route.fulfill(status=502, body="Bad Gateway")
                        if route.request.headers.get("x-requested-with") == "refresh" else route.continue_())
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE hostname='eteint-000'", (stamp(),))
        self.page.wait_for_timeout(20000)
        self.assertTrue(self.page.evaluate("window.notReloaded || null"), "une erreur passagère ne doit pas recharger la page")
        expect(self.page.locator("#fleet-table")).to_be_visible()
        self.problems[:] = [p for p in self.problems if "502" not in p]                 # les échecs simulés, voulus
        self.page.unroute(re.compile(r".*/fleet(\?.*)?$"))
        row = self.page.locator("#fleet-table tbody tr", has_text="eteint-000")
        expect(row.locator(".device-availability")).to_have_class(re.compile(r"\bok\b"), timeout=LONG)   # puis elle reprend
        self.assertTrue(self.page.evaluate("window.notReloaded || null"))


class TestFluidPages(BrowserTest):
    """2.222.0 : actions sans rechargement, zones fusionnées en place, changements poussés par le serveur, heures relatives
    qui avancent seules, onglets lourds chargés à leur ouverture."""

    def linux(self, ip, inventory=None):
        agent = Agent(dict(LINUX, hostname="srv-" + ip.rsplit(".", 1)[1]), ip)
        agent.enroll()
        agent.checkin({"updates": []} if inventory is None else inventory)
        return agent, device(agent.uid)["id"]

    def queue(self, dev_id, action="scan"):
        with transaction() as conn:
            return conn.execute("INSERT INTO device_commands (device_id, action, created_at, created_by) VALUES (?,?,?,?)",
                                (dev_id, action, stamp(), "admin")).lastrowid

    def test_an_action_updates_the_page_in_place_and_keeps_the_scroll(self):
        _agent, dev_id = self.linux("192.168.47.20")
        self.queue(dev_id)
        self.page.goto(f"/fleet/{dev_id}")
        self.page.evaluate("""() => { const s = document.createElement('div'); s.style.height = '1600px';
                                      document.querySelector('main').prepend(s); window.notReloaded = true; }""")
        cancel = self.page.locator(".pending-cancel button")
        cancel.scroll_into_view_if_needed()
        before = self.page.evaluate("scrollY")
        self.assertGreater(before, 1000)
        cancel.click()
        expect(self.page.locator(".pending-item")).to_have_count(0, timeout=LONG)
        expect(self.page.locator(".toast")).to_have_count(1)                              # le message de l'action, en notification
        self.assertTrue(self.page.evaluate("window.notReloaded || null"), "l'action devait mettre la fiche à jour sans la recharger")
        self.assertLess(abs(self.page.evaluate("scrollY") - before), 50)

    def test_an_action_from_outside_a_zone_reloads_but_keeps_the_position_and_the_message(self):
        _agent, dev_id = self.linux("192.168.47.21")
        self.page.goto(f"/fleet/{dev_id}")
        self.page.click("summary[aria-label='Autres actions']")
        self.page.locator("button.menu-item", has_text="Nom personnalisé").click()
        dialog = self.page.locator("dialog#rename")
        dialog.locator("[name=label]").fill("Serveur de la compta")
        dialog.locator("button.primary").click()
        expect(self.page.locator(".device-head")).to_contain_text("Serveur de la compta", timeout=LONG)
        expect(self.page.locator(".toast")).to_have_count(1)

    def test_ticked_devices_stay_ticked_while_the_list_follows(self):
        add_devices(2, prefix="pc")
        add_devices(1, prefix="eteint", last_seen=stamp(3))
        self.page.goto("/fleet")
        self.page.evaluate("window.notReloaded = true")
        self.page.locator("tr", has_text="pc-000").locator("[data-select]").check()
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE hostname='eteint-000'", (stamp(),))
        row = self.page.locator("tr", has_text="eteint-000")
        expect(row.locator(".device-availability")).to_have_class(re.compile(r"\bok\b"), timeout=LONG)
        expect(self.page.locator("tr", has_text="pc-000").locator("[data-select]")).to_be_checked()
        expect(self.page.locator("[data-select-bar]")).to_be_visible()
        self.assertTrue(self.page.evaluate("window.notReloaded || null"))
        expect(self.page.locator(".live-paused")).to_have_count(0)                        # rien n'attend : la sélection est gardée

    def test_the_supervision_tab_no_longer_freezes_the_page(self):
        agent, dev_id = self.linux("192.168.47.22")
        self.page.goto(f"/fleet/{dev_id}#supervision")
        expect(self.page.locator("[data-panel=supervision]")).to_be_visible()
        self.page.evaluate("window.notReloaded = true")
        cmd = self.queue(dev_id)
        agent.checkin()
        agent.result(cmd, "success", "fait")
        expect(self.page.locator("[data-tab=historique] .h-count")).to_have_text("1", timeout=LONG)
        expect(self.page.locator("[data-tab=supervision]")).to_have_attribute("aria-selected", "true")
        expect(self.page.locator("[data-panel=supervision]")).to_be_visible()
        self.assertTrue(self.page.evaluate("window.notReloaded || null"))

    def test_changes_are_pushed_within_seconds(self):
        add_devices(1, prefix="pc")
        add_devices(1, prefix="eteint", last_seen=stamp(3))
        self.page.goto("/fleet")
        self.page.wait_for_timeout(2500)                                                  # canal ouvert, premier état reçu
        started = time.monotonic()
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE hostname='eteint-000'", (stamp(),))
        expect(self.page.locator("tr", has_text="eteint-000").locator(".device-availability")).to_have_class(re.compile(r"\bok\b"), timeout=8000)
        self.assertLess(time.monotonic() - started, 8)                                   # le relevé seul en prendrait jusqu'à 60

    def test_seen_moves_with_each_contact_without_refreshing_the_list(self):
        agent, _dev_id = self.linux("192.168.47.23")
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE uid=?",
                         ((datetime.datetime.now() - datetime.timedelta(minutes=4)).strftime("%Y-%m-%d %H:%M:%S"), agent.uid))
        self.page.goto("/fleet")
        seen = self.page.locator("tr", has_text="srv-23").locator("[data-ago]")
        expect(seen).to_have_text("vu il y a 4 min")
        agent.checkin()
        expect(seen).to_have_text("vu à l'instant", timeout=8000)
        expect(self.page.locator("#fleet-table tbody tr.changed")).to_have_count(0)      # rien d'autre n'a bougé

    def test_heavy_tabs_arrive_when_opened_and_their_filters_work(self):
        packages = [{"name": f"paquet-{i:03d}", "version": "1.0", "arch": "amd64", "manual": i % 2 == 0, "size": 1000} for i in range(40)]
        _agent, dev_id = self.linux("192.168.47.24", {"updates": [], "packages": packages})
        self.page.goto(f"/fleet/{dev_id}")
        expect(self.page.locator("#packages")).to_have_count(0)
        self.page.click("[data-tab=paquets]")
        expect(self.page.locator("#packages tbody tr")).to_have_count(40, timeout=LONG)
        self.page.locator("[data-panel=paquets] input[type=search]").fill("paquet-01")
        expect(self.page.locator("#packages tbody tr:not(.hidden)")).to_have_count(10)
        self.page.locator("[data-panel=paquets] input[type=search]").fill("")
        self.page.click("[data-chip=manual]")
        expect(self.page.locator("#packages tbody tr:not(.hidden)")).to_have_count(20)
        self.page.goto(f"/fleet/{dev_id}#paquets")                                       # onglet désigné par l'adresse
        expect(self.page.locator("#packages tbody tr")).to_have_count(40, timeout=LONG)

    def test_a_script_run_follows_without_reloading(self):
        agent, dev_id = self.linux("192.168.47.25")
        admin = fixture.Browser()
        admin.login("admin", fixture.ADMIN_PW)
        r = admin.post("/fleet/scripts/save", {"name": "Essai", "platform": "linux", "description": "", "content": "echo ok"},
                       page="/fleet/scripts")
        sid = int(r.headers["Location"].rstrip("/").split("/")[-1])
        r = admin.post(f"/fleet/scripts/{sid}/run", {"version": "1", "device": str(dev_id)}, page="/fleet/scripts")
        run_path = "/" + r.headers["Location"].split("/", 3)[3] if r.headers["Location"].startswith("http") else r.headers["Location"]
        self.page.goto(run_path)
        self.page.evaluate("window.notReloaded = true")
        command = agent.checkin().get_json()["commands"][0]
        agent.result(command["id"], "success", "ok")
        expect(self.page.locator("[data-refresh=run] .st.ok").first).to_be_visible(timeout=LONG)
        self.assertTrue(self.page.evaluate("window.notReloaded || null"), "le déroulé devait suivre sans recharger la page")

    def test_a_page_shown_again_by_the_back_button_catches_up_at_once(self):
        _agent, dev_id = self.linux("192.168.47.26")
        with transaction() as conn:
            conn.execute("UPDATE devices SET reboot_pending=? WHERE id=?", (stamp() + "|1700000000", dev_id))
        self.page.goto(f"/fleet/{dev_id}")
        expect(self.page.locator(".metrics")).to_contain_text("en cours")
        self.page.wait_for_timeout(1500)                                                  # canal ouvert : relevé espacé
        self.page.evaluate("window.notReloaded = true")
        # Ce que fait le navigateur avec le bouton Précédent : la page part (canal fermé)… le poste redémarre entre-temps…
        self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))")
        with transaction() as conn:
            conn.execute("UPDATE devices SET reboot_pending='' WHERE id=?", (dev_id,))
        # … puis elle est rendue telle qu'elle était, gardée en mémoire : elle se met à jour aussitôt.
        self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
        expect(self.page.locator(".metrics")).not_to_contain_text("en cours", timeout=5000)
        self.assertTrue(self.page.evaluate("window.notReloaded || null"))

    def test_the_fleet_ring_has_clean_separations(self):
        add_devices(9, prefix="ok")
        add_devices(2, prefix="retard", updates=3)
        self.page.goto("/")
        ring = self.page.locator(".status-ring")
        expect(ring.locator(".ring-arc")).to_have_count(2)
        expect(ring.locator(".ring-track")).to_have_count(0)                               # séparations : le fond
        self.assertEqual(ring.locator(".ring-arc").first.get_attribute("stroke-dasharray").split()[1], "100")

    def test_hovering_a_link_prefetches_its_page(self):
        add_devices(1, prefix="pc")
        self.page.goto("/fleet")
        link = self.page.locator("#fleet-table a.host").first
        link.hover()
        self.page.wait_for_timeout(1200)
        link.click()
        self.page.wait_for_url(re.compile(r"/fleet/\d+$"))
        kind = self.page.evaluate("performance.getEntriesByType('navigation')[0].deliveryType")
        self.assertEqual(kind, "navigational-prefetch")


class TestCatalog(BrowserTest):
    def setUp(self):
        super().setUp()
        add_app("7-zip", "7-Zip")
        add_app("vlc", "VLC")
        add_app("gimp", "GIMP", "error")

    def bar(self):
        return self.page.evaluate("(() => { const r = document.querySelector('.selbar').getBoundingClientRect(); return [r.top, r.bottom, innerHeight]; })()")

    def test_selection_bar_stays_on_the_edge_of_the_screen_on_a_photo_background(self):
        self.page.goto("/windows-apps")
        self.assertIsNotNone(self.page.get_attribute("html", "data-bg"), "ce test vise le fond photo, qui est le défaut")
        top, _bottom, height = self.bar()
        self.assertGreaterEqual(top, height - 1, "la barre dépasse alors que rien n'est sélectionné")
        self.page.locator('input[data-ready="1"], input[data-ready]').first.check()
        expect(self.page.locator(".selbar")).to_have_class(re.compile(r"\bon\b"))
        self.page.wait_for_timeout(400)
        _top, bottom, height = self.bar()
        self.assertLessEqual(abs(bottom - height), 1, "la barre n'est pas calée sur le bas de l'écran")

    def test_removing_from_the_selection_asks_first_and_includes_failed_software(self):
        self.page.goto("/windows-apps")
        boxes = self.page.locator("tbody input[type=checkbox]")
        for i in range(boxes.count()):
            boxes.nth(i).check()
        remove = self.page.locator("[data-remove-selected] button")
        remove.click()
        expect(self.page.locator("dialog[open] [data-ok]")).to_have_class(re.compile(r"\bdanger\b"))
        self.confirm(accept=False)
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM win_apps").fetchone()[0], 3)
        remove.click()
        self.confirm()
        expect(self.page.locator("tbody a", has_text="GIMP")).to_have_count(0, timeout=LONG)
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM win_apps").fetchone()[0], 0)


class TestOverview(BrowserTest):
    def test_a_problem_appears_on_its_own_and_leaves_on_its_own(self):
        add_devices(1, prefix="poste")
        firing = []
        with mock.patch.object(alerts, "evaluate", lambda *_a, **_k: list(firing)), mock.patch.object(dashboard, "STATE_TTL", 0):
            self.page.goto("/")
            self.page.evaluate("window.notReloaded = true")
            expect(self.page.locator(".state-ok")).to_contain_text("Aucun point à traiter")
            firing.append({"key": "service_down", "severity": "critical", "subject": "", "body": "Services arrêtés : nginx."})
            expect(self.page.locator(".attention-row .st.err")).to_have_text("Services arrêtés : nginx.", timeout=LONG)
            self.assertTrue(self.page.evaluate("window.notReloaded || null"), "la page devait suivre sans se recharger")
            firing.clear()
            expect(self.page.locator(".state-ok")).to_be_visible(timeout=LONG)

    def test_network_curve_survives_a_reload(self):
        self.page.goto("/")
        curve = self.page.locator("[data-net-dir=rx] .line")
        expect(curve).to_have_attribute("d", re.compile("L"), timeout=LONG)
        self.page.route("**/api/network", lambda route: route.abort())      # plus aucune nouvelle mesure après le rechargement
        self.page.reload()
        expect(curve).to_have_attribute("d", re.compile("L"))
        # La page redemande ses mesures toutes les quelques secondes : la quitter avant de trier les erreurs voulues,
        # sinon une requête coupée juste après le tri faisait échouer le test une fois sur deux.
        self.page.goto("about:blank")
        self.problems[:] = [p for p in self.problems if "api/network" not in p and "ERR_FAILED" not in p]

    def test_fleet_states_lead_to_the_filtered_list(self):
        add_devices(2, prefix="eteint", last_seen=stamp(3))
        with mock.patch.object(alerts, "evaluate", return_value=[]):
            self.page.goto("/")
        self.page.locator(".fleet-facts a", has_text="Hors ligne").click()
        expect(self.page).to_have_url(re.compile(r"voir=hors-ligne"))
        expect(self.page.locator("#fleet-table tbody tr")).to_have_count(2)


class TestUpdatesLive(BrowserTest):
    def progress(self, *items):
        states = [state for _name, state in items]
        return {"step": "updates", "phase": "install", "app": items[-1][0], "percent": 50,
                "items": [{"name": name, "state": state} for name, state in items],
                "counts": {"ok": states.count("ok"), "failed": states.count("failed"), "running": states.count("running"), "total": len(items)}}

    def test_packages_appear_one_by_one_without_reloading_then_the_failure_is_shown(self):
        agent = Agent(LINUX, "192.168.43.60")
        agent.enroll()
        with transaction() as conn:
            cmd = conn.execute("INSERT INTO device_commands (device_id, action, state, created_at, sent_at, created_by) VALUES (?,?,?,?,?,?)",
                               (device(agent.uid)["id"], "update", "running", stamp(), stamp(), "admin")).lastrowid
        send = lambda state, *items: agent.post("/agent/api/result", {"id": cmd, "state": state, "output": "", "exit_code": None if state == "running" else 1,
                                                                       "progress": self.progress(*items)}, agent.token)
        # La page se recharge exprès toutes les 5 min (signature, pour les « il y a… ») : ne pas tomber sur ce créneau.
        left = 300 - time.time() % 300
        if left < 45:
            time.sleep(left + 1)
        self.page.goto("/fleet/updates")
        self.page.evaluate("window.sameDocument = true")
        send("running", ("libc6", "running"))
        expect(self.page.locator("[data-pkg]")).to_contain_text("libc6", timeout=LONG)
        send("running", ("libc6", "ok"), ("nginx", "running"))
        expect(self.page.locator("[data-pkg]")).to_contain_text("nginx", timeout=LONG)
        self.assertTrue(self.page.evaluate("window.sameDocument === true"), "l'avancement devait arriver sans recharger la page")
        send("failed", ("libc6", "ok"), ("nginx", "failed"))
        expect(self.page.locator(".upd-row, [data-updates-feed]").first).to_contain_text("nginx", timeout=LONG)
        expect(self.page.locator("[data-updates-feed]")).to_contain_text(re.compile(r"[ÉE]chec|échou"), timeout=LONG)


class TestPortPanel(BrowserTest):
    JOB = {"id": "20260101-000000-abcdef", "action": "set-https-port", "params": {"port": "9443"}, "user": "admin", "created": "2026-01-01 00:00:00"}

    def test_change_is_followed_until_it_ends_and_never_silently(self):
        jobs, conf = [], {"HTTPS_PORT": "8443", "HTTPS_OLD_PORTS": "", "PORTAL_PORT": "8088"}

        def asked(_action, params, user=""):
            self.assertEqual(params, {"port": "9443"})
            threading.Timer(0.5, lambda: jobs.append(dict(self.JOB, state="running"))).start()
        with mock.patch.object(locoadmin, "jobs", lambda limit=20: list(jobs)), mock.patch.object(locoadmin, "read_conf", lambda path=None: dict(conf)), \
                mock.patch.object(locoadmin, "running_job", lambda: None), mock.patch.object(locoadmin, "agent_running", lambda: True), \
                mock.patch.object(locoadmin, "ha_configured", lambda: False), mock.patch.object(locoadmin, "request", asked), \
                mock.patch.object(config, "HTTPS_URL", BASE):
            self.page.goto("/system#reseau")
            form = self.page.locator(".port-form")
            form.locator("[name=port]").fill("9443")
            form.locator("button").click()
            self.confirm()
            note = self.page.locator("[data-operations]")
            expect(note).to_contain_text("Changement en cours")
            jobs[:] = [dict(self.JOB, state="success")]
            conf.update(HTTPS_OLD_PORTS="8443")
            expect(self.page.locator(".note.warn")).to_contain_text("Le port 8443 reste ouvert", timeout=LONG)
            expect(self.page.locator("[data-operations]")).to_have_count(0)


class TestPortalPanel(BrowserTest):
    def test_change_is_followed_and_the_new_address_is_shown(self):
        name, jobs = "https://loco.lab.local:18083", []
        conf_path = os.path.join(config.ETC, "loco.conf")
        job = dict(TestPortPanel.JOB, action="set-portal-url", params={"url": name, "extend": "1"})

        def asked(_action, params, user=""):
            self.assertEqual(params, {"url": name, "extend": "1"})
            threading.Timer(0.5, lambda: jobs.append(dict(job, state="running"))).start()
        self.addCleanup(lambda: os.path.exists(conf_path) and os.unlink(conf_path))
        with mock.patch.object(locoadmin, "jobs", lambda limit=20: list(jobs)), mock.patch.object(locoadmin, "running_job", lambda: None), \
                mock.patch.object(locoadmin, "agent_running", lambda: True), mock.patch.object(locoadmin, "ha_configured", lambda: False), \
                mock.patch.object(locoadmin, "request", asked), mock.patch.object(config, "HTTPS_URL", BASE):
            self.page.goto("/system#reseau")
            panel = self.page.locator("#adresse-portail")
            expect(panel).to_contain_text(BASE)
            form = panel.locator(".portal-form")
            form.locator("[name=url]").fill(name)
            form.locator("[name=extend]").check()
            form.locator("button").click()
            expect(panel.locator("[data-operations]")).to_contain_text("Changement en cours")
            with open(conf_path, "w", encoding="utf-8") as f:
                f.write(f'PORTAL_URL="{name}"\n')
            jobs[:] = [dict(job, state="success")]
            expect(panel.locator(".aside")).to_have_text(name, timeout=LONG)
            expect(panel.locator("[data-operations]")).to_have_count(0)
            expect(panel.locator("[name=url]")).to_have_value(name)


class TestSsoCheck(BrowserTest):
    IDENT = "0123456789abcdef"
    STEPS = [{"key": "dns", "title": "Résolution du nom", "state": "ok", "detail": "sso.lab.local : 10.0.0.1.", "fix": "", "value": ""},
             {"key": "client", "title": "Identifiant et secret client", "state": "unsure", "detail": "Réponse inattendue : <HTTP 500>.", "fix": "Faites un essai avec Tester.", "value": ""},
             {"key": "authorize", "title": "Demande de connexion", "state": "fail", "detail": "Authentik refuse cette URL de retour.", "fix": "Déclarez cette URL :", "value": "https://loco.lab.local:8443/login/sso/0123456789abcdef/callback"}]

    def setUp(self):
        super().setUp()
        with transaction() as conn:
            conn.execute("DELETE FROM auth_directories")
            conn.execute("INSERT INTO auth_directories (id,kind,label,config,enabled,position,created_at) VALUES (?,?,?,?,1,0,'2026-11-03 10:00')",
                         (self.IDENT, "oidc", "Authentik", json.dumps({"preset": "authentik", "issuer": "https://sso.lab.local:9443/application/o/loco/", "client_id": "c", "client_secret": ""})))
        self.addCleanup(self.forget)

    def forget(self):
        with transaction() as conn:
            conn.execute("DELETE FROM auth_directories")

    def test_the_button_shows_every_step_and_the_url_to_copy_without_widening_the_page(self):
        with mock.patch("loco.sso_check.run", return_value=self.STEPS):
            self.page.goto("/accounts/directories")
            row = self.page.locator(f"#dir-check-{self.IDENT}")
            expect(row).to_be_hidden()
            self.page.locator(f'[data-sso-check="dir-check-{self.IDENT}"]').click()
            expect(row.locator(".check-summary")).to_contain_text("1 problème à corriger")
            expect(row.locator(".check-step")).to_have_count(3)
            expect(row.locator(".check-step").nth(1)).to_contain_text("<HTTP 500>")        # échappé, pas interprété
            expect(row.locator(".check-step .st.err")).to_have_text("Échec")
            expect(row.locator("input[readonly]")).to_have_value(self.STEPS[2]["value"])
            self.assertLessEqual(self.overflow(), 0)

    def test_saving_runs_it_once_without_a_click(self):
        with mock.patch("loco.sso_check.run", return_value=self.STEPS) as run:
            self.page.goto(f"/accounts/directories?verifier={self.IDENT}")
            expect(self.page.locator(f"#dir-check-{self.IDENT} .check-summary")).to_be_visible(timeout=LONG)
            self.assertEqual(run.call_count, 1)
            self.assertNotIn("verifier", self.page.url)
            self.page.reload()
            expect(self.page.locator(f"#dir-check-{self.IDENT}")).to_be_hidden()
            self.assertEqual(run.call_count, 1)


class TestAuthentikSetup(BrowserTest):
    def test_start_page_blueprint_and_plan_render_without_widening_the_page(self):
        from loco import authentik_setup
        self.page.goto("/accounts/directories/authentik")
        self.page.fill("input[name=url]", "https://sso.lab.local:9443")
        self.page.locator("button[value=blueprint]").click()
        expect(self.page.locator("textarea[readonly]")).to_contain_text("grant_types: [authorization_code]")
        self.assertLessEqual(self.overflow(), 0)
        tls = {"status": "confirm", "ca_pem": "-----BEGIN CERTIFICATE-----", "subject": "Racine Lab", "sha": "AA:" * 31 + "AA", "self_signed": False}
        with mock.patch.object(authentik_setup, "inspect", return_value=tls):
            self.page.goto("/accounts/directories/authentik")
            self.page.fill("input[name=url]", "https://sso.lab.local:9443")
            self.page.locator("button[value=inspect]").click()
            expect(self.page.locator(".note.warn")).to_contain_text("Racine Lab")
            self.assertEqual(self.page.locator("input[name=token]").count(), 0)
            self.assertLessEqual(self.overflow(), 0)


class TestWake(BrowserTest):
    CARD = {"name": "eth0", "mac": "bc:24:11:1c:a4:02", "kind": "ethernet", "up": True, "usb": False, "wol": "on", "networks": ["192.168.50.20/24"]}

    def enroll(self, name, cards):
        agent = Agent(dict(LINUX, hostname=name, agent_version="2.134.0", cards=cards, networks=["192.168.50.20/24"]), "192.168.50.20", uid=hashlib.sha256(name.encode()).hexdigest()[:32])
        agent.enroll()
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen=? WHERE uid=?", (stamp(2), agent.uid))
        return device(agent.uid)

    def test_only_the_wired_machine_is_offered_then_it_is_followed(self):
        wired, wifi = self.enroll("poste-filaire", [self.CARD]), self.enroll("portable-wifi", [dict(self.CARD, kind="wifi", wol="", mac="bc:24:11:1c:a4:03")])
        with mock.patch.object(wake, "server_networks", lambda: {"192.168.50.0/24": "192.168.50.1"}), mock.patch.object(wake, "send_packet") as send:
            self.page.goto("/fleet?voir=hors-ligne")
            expect(self.page.locator("#fleet-table tr", has_text="poste-filaire")).to_be_visible()
            expect(self.page.get_by_role("button", name="Réveiller")).to_have_count(0)        # proposé sur la fiche seulement
            self.assertLessEqual(self.overflow(), 0)
            self.page.goto(f"/fleet/{wired['id']}")
            self.page.locator(".head, .device-head").get_by_role("button", name="Réveiller").click()
            expect(self.page.locator("body")).to_contain_text("réveil", timeout=LONG)
            self.page.goto("/fleet?voir=hors-ligne")
            expect(self.page.locator("#fleet-table tr", has_text="poste-filaire")).to_contain_text("réveil en cours", timeout=LONG)
            send.assert_called_once_with("bc:24:11:1c:a4:02", "192.168.50.0/24", "192.168.50.1")
            self.page.goto(f"/fleet/{wifi['id']}#details")
            expect(self.page.locator(".wake-hint")).to_contain_text("Aucune carte Ethernet")
            expect(self.page.locator(".head, .device-head").get_by_role("button", name="Réveiller")).to_have_count(0)
            self.assertLessEqual(self.overflow(), 0)
            self.assertTrue(wired["id"])


class TestRelayChannel(BrowserTest):
    """Session distante par le canal persistant : le serveur pousse, le navigateur n'interroge plus."""

    def polls(self):
        return self.page.evaluate("performance.getEntriesByType('resource').filter(e => e.name.endsWith('/io')).length")

    def tearDown(self):
        # xterm.js mesure ses caractères avec des styles posés en ligne, que la politique de contenu refuse sans gêner
        # l'affichage (rendu DOM de ce navigateur sans carte graphique) : bruit connu de la page du terminal.
        self.problems[:] = [p for p in self.problems if "Applying inline style violates" not in p]
        super().tearDown()

    def test_the_terminal_follows_the_agent_without_polling(self):
        agent = Agent(dict(LINUX, hostname="poste-canal"), "192.168.43.79", uid=hashlib.sha256(b"poste-canal").hexdigest()[:32])
        agent.enroll()
        dev = device(agent.uid)
        self.page.goto(f"/fleet/{dev['id']}")
        self.page.locator(".device-actions form", has=self.page.locator("input[name=kind][value=terminal]")).first.locator("button").first.click()
        self.page.wait_for_url(re.compile(r"/fleet/session/"))
        sid = self.page.url.rsplit("/", 1)[1].split("?")[0]
        expect(self.page.locator("#remote-overlay")).to_be_visible()
        self.page.wait_for_timeout(1500)                                            # le canal s'ouvre, les relevés HTTPS s'arrêtent
        before = self.polls()
        self.page.wait_for_timeout(2000)
        self.assertLessEqual(self.polls() - before, 1, "le navigateur interroge encore alors que le canal est ouvert")
        # L'agent prend la session et écrit : la page l'apprend sans rien demander.
        hello = base64.b64encode(b"bonjour du poste\r\n").decode()
        agent.post("/agent/api/remote", {"sessions": [{"id": sid, "state": "active", "seq": 1, "ack": 0, "data": hello}]}, agent.token)
        expect(self.page.locator("#remote-overlay")).to_be_hidden(timeout=3000)
        expect(self.page.locator("#remote-status")).to_contain_text("Connecté")
        # Une frappe part par le canal et attend l'agent en base.
        self.page.locator("#remote-screen textarea").focus()
        self.page.keyboard.type("ls")
        deadline, typed = time.time() + 5, b""
        while time.time() < deadline and typed != b"ls":
            answer = agent.post("/agent/api/remote", {"sessions": [{"id": sid, "state": "active", "seq": 1, "ack": 0, "data": ""}]}, agent.token).get_json()
            typed = b"".join(base64.b64decode(p["data"]) for p in answer["sessions"][0]["packets"])
            time.sleep(0.1)
        self.assertEqual(typed, b"ls")
        self.assertLessEqual(self.polls() - before, 2)

    def test_without_the_relay_the_session_still_works(self):
        agent = Agent(dict(LINUX, hostname="poste-repli"), "192.168.43.80", uid=hashlib.sha256(b"poste-repli").hexdigest()[:32])
        agent.enroll()
        dev = device(agent.uid)
        self.page.route(re.compile(r"/fleet/session/[0-9a-f]+/ws$"), lambda route: route.abort())
        self.page.add_init_script("window.WebSocket = function () { throw new Error('canal refusé'); };")
        self.page.goto(f"/fleet/{dev['id']}")
        self.page.locator(".device-actions form", has=self.page.locator("input[name=kind][value=terminal]")).first.locator("button").first.click()
        self.page.wait_for_url(re.compile(r"/fleet/session/"))
        sid = self.page.url.rsplit("/", 1)[1].split("?")[0]
        hello = base64.b64encode(b"bonjour\r\n").decode()
        agent.post("/agent/api/remote", {"sessions": [{"id": sid, "state": "active", "seq": 1, "ack": 0, "data": hello}]}, agent.token)
        expect(self.page.locator("#remote-overlay")).to_be_hidden(timeout=5000)
        self.page.wait_for_timeout(1500)
        self.assertGreater(self.polls(), 5)                                         # allers-retours HTTPS, comme avant


class TestAndroidUnlock(BrowserTest):
    """Déverrouiller un appareil Android depuis sa session d'écran : bouton de la barre, pavé de schéma, PIN et mot de
    passe ; rien ne reste dans la fenêtre une fois fermée, et elle tient sur un téléphone."""

    def setUp(self):
        super().setUp()
        from loco import features
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, '["android"]'))
        self.addCleanup(self.restore)

    def restore(self):
        from loco import features
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (features.EXPERIMENTAL_SETTING,))

    def tearDown(self):
        # L'appareil de l'essai ne prend jamais la session : en quittant la page, noVNC journalise l'échec de sa
        # connexion, attendu ici.
        terminal = self.page.locator("#remote-tab-key").count() != 0
        self.page.goto("/")
        self.page.wait_for_timeout(500)
        self.problems[:] = [p for p in self.problems if "Session fermée." not in p]
        if terminal:  # Même bruit CSP de xterm que dans TestRelayChannel.
            self.problems[:] = [p for p in self.problems if "Applying inline style violates" not in p]
        super().tearDown()

    def open_remote(self, kind="desktop"):
        from test_android import ANDROID
        agent = Agent(dict(ANDROID, hostname="tablette-verrou"), "192.168.43.81", uid=hashlib.sha256(b"tablette-verrou").hexdigest()[:32])
        agent.enroll()
        dev = device(agent.uid)
        self.page.goto(f"/fleet/{dev['id']}")
        self.page.locator(".device-actions form", has=self.page.locator(f"input[name=kind][value={kind}]")).first.locator("button").first.click()
        self.page.wait_for_url(re.compile(r"/fleet/session/"))
        return agent

    def test_android_shell_sends_tab_from_the_keyboard_and_button(self):
        agent = self.open_remote("terminal")
        sid = self.page.url.rsplit("/", 1)[-1]

        def exchange():
            data = agent.post("/agent/api/remote", {"sessions": [{"id": sid, "state": "active"}]}, agent.token).get_json()
            return data["sessions"][0]

        exchange()
        expect(self.page.locator("#remote-status")).to_have_attribute("data-state", "ok")
        self.page.locator("#remote-tab-key").click()
        expect(self.page.locator(".xterm-helper-textarea")).to_be_focused()
        self.page.keyboard.press("Tab")
        received = b""
        for _attempt in range(40):
            received = b"".join(base64.b64decode(p["data"]) for p in exchange()["packets"])
            if len(received) >= 2:
                break
            self.page.wait_for_timeout(50)
        self.assertEqual(received, b"\t\t")

    def test_the_pattern_pad_pin_and_password_then_nothing_is_kept(self):
        self.open_remote()
        dialog = self.page.locator("#remote-unlock")
        self.page.locator("#remote-toolbar").get_by_role("button", name="Déverrouiller").click()
        expect(dialog).to_be_visible()
        for dot in ("1", "4", "7", "8", "9"):
            dialog.locator(f'.pattern-dot[data-dot="{dot}"]').click()
        expect(dialog.locator(".pattern-dot.on")).to_have_count(5)
        self.assertEqual(dialog.locator("[data-unlock-trace]").get_attribute("points"), "50,50 50,150 50,250 150,250 250,250")
        box = dialog.bounding_box()
        self.assertLessEqual(box["x"] + box["width"], DESKTOP["width"])
        self.assertLessEqual(box["y"] + box["height"], DESKTOP["height"])
        self.page.screenshot(path=ARTIFACTS / "android-unlock-pattern.png")
        # Session pas encore reliée à l'appareil : rien ne part, la fenêtre le dit.
        dialog.locator(".dlg-f .btn.primary").click()
        expect(dialog.locator("[data-unlock-status]")).to_have_text("La session n’est pas connectée.")
        dialog.locator(".seg label", has_text="Code PIN").click()
        expect(dialog.locator('[data-unlock-pane="pin"]')).to_be_visible()
        expect(dialog.locator('[data-unlock-pane="pattern"]')).to_be_hidden()
        dialog.locator('[data-unlock-code="pin"]').fill("1234")
        self.page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        self.page.locator("#remote-toolbar").get_by_role("button", name="Déverrouiller").click()
        expect(dialog.locator('[data-unlock-code="pin"]')).to_have_value("")      # le code n'est pas gardé
        expect(dialog.locator(".pattern-dot.on")).to_have_count(0)
        expect(dialog.locator('[data-unlock-pane="pin"]')).to_be_visible()          # la méthode, elle, est retenue
        dialog.locator(".seg label", has_text="Mot de passe").click()
        expect(dialog.locator('[data-unlock-code="password"]')).to_be_visible()

    def test_diagonals_are_drawn_like_on_android(self):
        """Un point n'est pris que près de son centre : une diagonale n'accroche pas les voisins ; un point sauté sur une
        ligne droite est pris au passage ; un geste vif ne saute rien."""
        self.open_remote()
        dialog = self.page.locator("#remote-unlock")
        self.page.locator("#remote-toolbar").get_by_role("button", name="Déverrouiller").click()
        box = dialog.locator("[data-unlock-pad]").bounding_box()

        def at(n):
            return box["x"] + ((n - 1) % 3 + 0.5) * box["width"] / 3, box["y"] + ((n - 1) // 3 + 0.5) * box["height"] / 3

        def draw(*seq, steps=12):
            dialog.locator("[data-unlock-clear]").click()
            self.page.mouse.move(*at(seq[0]))
            self.page.mouse.down()
            for n in seq[1:]:
                self.page.mouse.move(*at(n), steps=steps)
            self.page.mouse.up()
            return dialog.locator("[data-unlock-trace]").get_attribute("points")

        def points(*seq):
            return " ".join(f"{50 + (n - 1) % 3 * 100},{50 + (n - 1) // 3 * 100}" for n in seq)

        self.assertEqual(draw(3, 5, 7), points(3, 5, 7))                  # diagonale : ni 2, ni 4, ni 6, ni 8
        self.assertEqual(draw(1, 6), points(1, 6))                        # saut de cavalier : rien entre les deux
        self.assertEqual(draw(7, 3), points(7, 5, 3))                     # grande diagonale : 5 pris au passage
        self.assertEqual(draw(1, 9, steps=1), points(1, 5, 9))            # geste vif : rien de sauté
        self.assertEqual(draw(2, 4, 8, 6, 2), points(2, 4, 8, 6))         # losange ; un point déjà pris n'est pas repris
        dialog.locator("[data-unlock-clear]").click()
        dialog.locator('.pattern-dot[data-dot="1"]').click()
        dialog.locator('.pattern-dot[data-dot="3"]').click()              # points cliqués un à un : 2 ajouté, comme Android
        self.assertEqual(dialog.locator("[data-unlock-trace]").get_attribute("points"), points(1, 2, 3))

    def test_a_remembered_code_is_offered_then_forgotten(self):
        import json as _json
        from loco import unlock_codes
        from test_android import ANDROID
        agent = Agent(dict(ANDROID, hostname="tablette-retenue"), "192.168.43.82", uid=hashlib.sha256(b"tablette-retenue").hexdigest()[:32])
        agent.enroll()
        dev = device(agent.uid)
        with transaction() as conn:
            uid = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            conn.execute("DELETE FROM unlock_codes")
            conn.execute("INSERT INTO unlock_codes (user_id, device_id, method, secret, saved_at) VALUES (?, ?, 'pattern', ?, '2026-11-24 21:40')",
                         (uid, dev["id"], unlock_codes._seal(_json.dumps({"u": uid, "d": dev["id"], "m": "pattern", "c": "14789"}))))
        self.page.goto(f"/fleet/{dev['id']}")
        self.page.locator(".device-actions form", has=self.page.locator("input[name=kind][value=desktop]")).first.locator("button").first.click()
        self.page.wait_for_url(re.compile(r"/fleet/session/"))
        dialog = self.page.locator("#remote-unlock")
        self.page.locator("#remote-toolbar").get_by_role("button", name="Déverrouiller").click()
        expect(dialog.locator("[data-unlock-saved]")).to_contain_text("Schéma retenu pour vous seul, le 24/11 21:40")
        expect(dialog.locator("[data-unlock-entry]")).to_be_hidden()
        self.assertNotIn("14789", self.page.content())                               # jamais dans la page
        self.page.screenshot(path=ARTIFACTS / "android-unlock-saved.png")
        dialog.get_by_role("button", name="Saisir un autre code").click()
        expect(dialog.locator("[data-unlock-entry]")).to_be_visible()
        self.page.keyboard.press("Escape")
        self.page.locator("#remote-toolbar").get_by_role("button", name="Déverrouiller").click()
        expect(dialog.locator("[data-unlock-entry]")).to_be_hidden()                  # rouverte : le code retenu d'abord
        dialog.get_by_role("button", name="Oublier").click()
        expect(dialog.locator("[data-unlock-saved]")).to_be_hidden()
        expect(dialog.locator("[data-unlock-entry]")).to_be_visible()
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM unlock_codes").fetchone()[0], 0)

    def test_it_fits_a_phone(self):
        self.page.set_viewport_size(PHONE)
        self.open_remote()
        self.page.locator("#remote-toolbar").get_by_role("button", name="Déverrouiller").click()
        dialog = self.page.locator("#remote-unlock")
        expect(dialog).to_be_visible()
        box = dialog.bounding_box()
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["width"], PHONE["width"])
        self.assertLessEqual(self.overflow(), 0)
        self.page.screenshot(path=ARTIFACTS / "android-unlock-phone.png")


class TestRemoteConsent(BrowserTest):
    def test_waiting_for_approval_then_a_refusal_is_explained(self):
        agent = Agent(dict(WINDOWS, hostname="poste-accord"), "192.168.43.78", uid=hashlib.sha256(b"poste-accord").hexdigest()[:32])
        agent.enroll()
        dev = device(agent.uid)
        self.page.goto(f"/fleet/{dev['id']}")
        self.page.locator(".device-actions details.menu summary").click()
        self.page.get_by_role("button", name="Bureau distant, avec l'accord de l'utilisateur").click()
        self.page.wait_for_url(re.compile(r"/fleet/session/"))
        sid = self.page.url.rsplit("/", 1)[1].split("?")[0]
        session = agent.post("/agent/api/remote", {"sessions": []}, agent.token).get_json()["sessions"][0]
        self.assertEqual(session["consent"], {"by": "admin", "assistant": False})
        agent.post("/agent/api/remote", {"sessions": [{"id": sid, "state": "active", "seq": 0, "ack": 0, "data": ""}]}, agent.token)
        expect(self.page.locator("#remote-overlay-title")).to_have_text("En attente de l'accord de l'utilisateur…", timeout=LONG)
        expect(self.page.locator("#remote-status")).to_contain_text("En attente de l'accord")
        refusal = "La personne devant le poste a refusé l'ouverture du bureau distant."
        agent.post("/agent/api/remote", {"sessions": [{"id": sid, "state": "closed", "seq": 0, "ack": 0, "data": "", "error": refusal}]}, agent.token)
        expect(self.page.locator("#remote-overlay-title")).to_have_text(refusal, timeout=LONG)
        self.problems[:] = [p for p in self.problems if refusal not in p]    # noVNC journalise cette fermeture attendue


class TestUpdateBlocks(BrowserTest):
    def test_blocking_from_the_device_then_lifting_it(self):
        agent = Agent(dict(LINUX, hostname="poste-bloque"), "192.168.43.77", uid=hashlib.sha256(b"poste-bloque").hexdigest()[:32])
        agent.enroll()
        agent.checkin({"updates": [{"name": "openssl", "version": "3.0.1", "security": True}, {"name": "curl", "version": "8.0"}], "flatpak": 0})
        dev = device(agent.uid)
        self.page.goto(f"/fleet/{dev['id']}")
        row = self.page.locator('[data-update-row="openssl"]')
        row.get_by_role("link", name="Bloquer").click()
        expect(self.page.locator('input[name="pattern"]')).to_have_value("openssl")
        self.assertLessEqual(self.overflow(), 0)
        expect(self.page.locator('[data-show-for="family:windows"]')).to_be_hidden()
        self.page.locator('input[name="reason"]').fill("casse nginx")
        self.page.locator("#bloquer button.primary").click()
        expect(self.page.locator("table")).to_contain_text("openssl")
        expect(self.page.locator("table")).to_contain_text("casse nginx")
        expect(self.page.locator("table")).to_contain_text("1 poste")
        self.page.goto(f"/fleet/{dev['id']}")
        row = self.page.locator('[data-update-row="openssl"]')
        expect(row).to_contain_text("bloquée")
        expect(row.locator("input[type=checkbox]")).to_have_count(0)
        self.assertEqual(agent.checkin().get_json()["update_blocks"], {"patterns": ["openssl"]})
        self.page.goto("/fleet/blocks")
        self.page.get_by_role("button", name="Lever").click()
        self.confirm()
        expect(self.page.locator(".panel", has_text="Blocages en place")).to_contain_text("Aucune mise à jour bloquée")
        self.assertEqual(agent.checkin().get_json()["update_blocks"], {"patterns": []})


class TestWakeSetting(BrowserTest):
    def test_enabling_asks_for_confirmation_then_the_page_says_it_is_waiting(self):
        card = dict(TestWake.CARD, wol="off")
        agent = Agent(dict(LINUX, hostname="poste-reglage", agent_version="2.135.0", cards=[card], networks=["192.168.50.20/24"]), "192.168.50.20",
                      uid=hashlib.sha256(b"poste-reglage").hexdigest()[:32])
        agent.enroll()
        dev = device(agent.uid)
        self.page.goto(f"/fleet/{dev['id']}#details")
        self.page.locator('[data-tab="details"]').click()
        expect(self.page.locator(".wake-hint")).to_contain_text("Activer le réveil")
        self.page.locator(".wake-policy").get_by_role("button", name="Activer le réveil").click()
        self.confirm()
        self.page.locator('[data-tab="details"]').click()
        expect(self.page.locator(".wake-hint")).to_contain_text("appliquée à son prochain contact", timeout=LONG)
        self.assertEqual(agent.checkin().get_json()["wake"], {"enabled": True})
        self.page.goto("/fleet")
        self.page.locator("#fleet-table tr", has_text="poste-reglage").locator("input[type=checkbox]").first.check()
        bar = self.page.locator("[data-select-bar]")
        bar.locator("details.menu summary").click()                         # réglage rangé dans « Plus »
        expect(bar.get_by_role("menuitem", name="Activer le réveil à distance…")).to_be_visible()
        self.assertLessEqual(self.overflow(), 0)


class TestRollouts(BrowserTest):
    def finish_wave(self, number, state):
        with transaction() as conn:
            conn.execute("UPDATE device_commands SET state=?,finished_at=? WHERE id IN (SELECT command_id FROM deployment_targets WHERE wave=?)", (state, stamp(), number))
            deployments.advance_rollouts(conn)

    def test_fleet_update_in_waves_pauses_on_failure_and_waits_for_a_decision(self):
        add_devices(6, prefix="poste", updates=3)
        with transaction() as conn:
            conn.execute("DELETE FROM deployment_targets")
            conn.execute("DELETE FROM deployments")
        self.page.goto("/fleet")
        self.page.locator('[data-open="#update-all"]').click()
        dialog = self.page.locator("#update-all")
        size = dialog.locator("[name=wave_size]")
        expect(size).to_be_hidden()
        dialog.locator("input[name=mode][value=waves]").check(force=True)
        expect(size).to_be_visible()
        size.fill("2")
        dialog.locator("[name=wave_delay]").fill("0")
        self.assertEqual(self.overflow(), 0)
        dialog.locator(".btn.primary").click()
        expect(self.page).to_have_url(re.compile(r"/fleet/deployments/[0-9a-f]+"))
        panel = self.page.locator("section.panel", has=self.page.locator("h2", has_text="Vagues"))
        expect(panel).to_contain_text("Vague 1 sur 3")
        self.assertEqual(commands(), 2)
        self.finish_wave(1, "failed")
        expect(panel.locator(".note.err")).to_contain_text("Vague 1 : 2 échecs", timeout=LONG)
        self.assertEqual(commands(), 2)
        panel.get_by_role("button", name="Lancer la vague suivante").click()
        expect(self.page.locator("dialog[open]")).to_contain_text("risquent le même problème")
        self.confirm()
        expect(panel).to_contain_text("Vague 2 sur 3", timeout=LONG)
        self.assertEqual(commands(), 4)

    def test_a_prepared_deployment_offers_waves_and_starts_only_the_first(self):
        ids = add_devices(5, prefix="lin", family="debian")
        with transaction() as conn:
            devices = conn.execute("SELECT id,uid,hostname,os_family FROM devices").fetchall()
            plan = {"kind": "linux", "bulk": True, "force": False, "groups": {"software": [], "devices": []},
                    "apps": [{"name": "acme", "kind": "deb", "family": "debian", "version": "1", "arch": "all", "repositories": ["debian/trixie"]}],
                    "devices": [{"id": d["id"], "uid": d["uid"], "hostname": d["hostname"], "os_family": d["os_family"], "reason": ""} for d in devices]}
        self.assertEqual(len(ids), 5)
        catalog = {"deb:acme": {"name": "acme", "kind": "deb", "family": "debian", "version": "1", "arch": "all", "archs": ["all"], "repositories": {"debian/trixie"}}}
        self.page.goto("/fleet/deployments")
        with mock.patch.object(deployments, "_package_catalog", return_value=catalog):
            with transaction() as conn:
                user = conn.execute("SELECT id,username,pw_version FROM users WHERE username='admin'").fetchone()
            owner = self.browser_owner()
            with transaction() as conn:
                conn.execute("INSERT INTO deployments(id,title,user_id,created_by,pw_version,owner,created_at,expires,plan) VALUES (?,?,?,?,?,?,?,?,?)",
                             ("c" * 32, "Paquets Linux · acme", user["id"], user["username"], user["pw_version"], owner, stamp(), 9999999999, json.dumps(plan)))
            self.page.goto("/fleet/deployments/" + "c" * 32)
            self.page.locator("input[name=mode][value=waves]").check(force=True)
            self.page.locator("[name=wave_size]").fill("2")
            self.page.get_by_role("button", name="Confirmer le déploiement").click()
            expect(self.page.locator("section.panel", has=self.page.locator("h2", has_text="Vagues"))).to_contain_text("Vague 1 sur 3")
        self.assertEqual(commands("install-package"), 2)
        self.page.set_viewport_size(PHONE)
        self.page.reload()
        self.assertLessEqual(self.overflow(), 1, "ascenseur horizontal sur téléphone")

    def browser_owner(self):
        """Empreinte de la session du navigateur, à laquelle une préparation est liée."""
        token = self.page.locator("input[name=csrf]").first.get_attribute("value")
        return hashlib.sha256(token.encode()).hexdigest()


class TestPageTools(BrowserTest):
    def test_system_tab_opens_from_its_address(self):
        self.page.goto("/system#reseau")
        expect(self.page.locator('[data-panel="reseau"]')).to_be_visible()
        expect(self.page.locator('[data-panel="etat"]')).to_be_hidden()

    def test_palette_finds_a_machine_and_opens_it(self):
        add_devices(1, prefix="zorin-jacques")
        self.page.goto("/")
        self.page.keyboard.press("Control+k")
        box = self.page.locator("#cmdk input")
        expect(box).to_be_focused()
        box.fill("zorin")
        self.page.locator(".cmdk-list a", has_text="zorin-jacques-000").click()
        expect(self.page).to_have_url(re.compile(r"/fleet/\d+"))

    def test_syslog_form_shows_what_the_protocol_needs(self):
        self.page.goto("/admin/syslog")
        warning = self.page.locator('[data-show-for="transport:tcp udp"]')
        self.page.locator("input[name=transport][value=tls]").check(force=True)
        expect(warning).to_be_hidden()
        self.page.locator("input[name=transport][value=udp]").check(force=True)
        expect(warning).to_be_visible()

    def test_theme_choice_survives_a_reload(self):
        self.page.goto("/account#apparence")
        with self.page.expect_response(lambda r: "/account/appearance" in r.url and r.request.method == "POST") as answer:
            self.page.locator('.theme-card[data-set-theme="light"]').click()
        self.assertEqual(answer.value.status, 200)
        expect(self.page.locator("html")).to_have_attribute("data-theme", "light")
        self.page.reload()
        expect(self.page.locator("html")).to_have_attribute("data-theme", "light")

    def test_look_tried_in_the_dialog_is_applied_to_the_login_screen(self):
        self.addCleanup(self.forget_appearance_policy)
        self.page.goto("/fleet")
        self.page.locator("[data-open-appearance]").first.evaluate("el => el.click()")
        button = self.page.locator("[data-apply-login]")
        expect(button).to_be_disabled()                                 # le compte a l'apparence de l'écran de connexion
        expect(self.page.locator('[data-login-state="same"]')).to_be_visible()
        self.page.locator('.ap-preset[data-theme="sapin"]').click()
        expect(button).to_be_enabled()
        with self.page.expect_response(lambda r: "/system/appearance/login" in r.url) as answer:
            button.click()
        self.assertEqual(answer.value.status, 200)
        expect(button).to_be_disabled()
        visitor = self.browser.new_context(viewport=self.viewport, locale="fr-FR", base_url=BASE)
        self.addCleanup(visitor.close)
        page = visitor.new_page()
        page.goto("/login")
        expect(page.locator("html")).to_have_attribute("data-theme", "sapin")
        expect(page.locator("html")).to_have_attribute("data-bg", "w:foret")

    def test_login_screen_fields_appear_only_for_its_own_look(self):
        self.page.goto("/system/appearance")
        fields = self.page.locator('[data-show-for="login_mode:custom"]')
        expect(fields).to_be_hidden()
        self.page.locator("input[name=login_mode][value=custom]").check(force=True)
        expect(fields).to_be_visible()

    def forget_appearance_policy(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='appearance_policy'")


class TestAdministratorAppearance(BrowserTest):
    """Le profil Administrateur règle son apparence hors du cadre de l'entreprise, logo compris (pour lui seul)."""
    COMPANY = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 10"><rect width="40" height="10" fill="#e30613"/></svg>'
    MINE = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><circle cx="5" cy="5" r="5" fill="#0a7"/></svg>'

    def setUp(self):
        super().setUp()
        from loco import appearance
        self.appearance = appearance
        os.makedirs(appearance.BG_DIR, exist_ok=True)
        Path(appearance.BG_DIR, "logo.svg").write_bytes(self.COMPANY)
        framed = {"brand": "#e30613", "themes": ["light", "oled"], "accent_free": False, "background_free": False,
                  "default": {"theme": "light", "accent": "brand", "alpha": 100, "bg": ""}}
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('appearance_policy', ?)", (json.dumps(framed),))
        self.addCleanup(self.restore)

    def restore(self):
        import glob
        for path in glob.glob(os.path.join(self.appearance.BG_DIR, "logo*")):
            os.unlink(path)
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='appearance_policy'")
            conn.execute("UPDATE users SET appearance='' WHERE username='admin'")

    def open_dialog(self):
        self.page.locator("[data-open-appearance]").first.evaluate("el => el.click()")
        expect(self.page.locator("#appearance-dialog")).to_be_visible()

    def test_every_choice_and_a_logo_of_his_own(self):
        self.page.goto("/fleet")
        self.open_dialog()
        dialog = self.page.locator("#appearance-dialog")
        expect(dialog.locator('[data-set-theme="midnight"]')).to_be_visible()          # hors des thèmes proposés
        expect(dialog.locator('[data-set-accent="teal"]')).to_be_visible()             # couleur pourtant imposée
        expect(dialog.locator('[data-set-logo=""]')).to_have_attribute("aria-checked", "true")
        dialog.locator('[data-set-theme="midnight"]').click()
        expect(self.page.locator("html")).to_have_attribute("data-theme", "midnight")
        dialog.locator('[data-set-logo="loco"]').click()                               # la page se recharge…
        expect(self.page.locator("#appearance-dialog")).to_be_visible()                 # …et la fenêtre se rouvre
        expect(self.page.locator('[data-set-logo="loco"]')).to_have_attribute("aria-checked", "true")
        expect(self.page.locator(".top .brand svg.brand-logo")).to_be_visible()
        expect(self.page.locator("html")).to_have_attribute("data-theme", "midnight")    # gardé au rechargement
        self.page.locator("[data-logo-upload]").set_input_files({"name": "moi.svg", "mimeType": "image/svg+xml", "buffer": self.MINE})
        expect(self.page.locator('[data-set-logo="u"]')).to_have_attribute("aria-checked", "true")
        expect(self.page.locator(".top .brand img.brand-logo")).to_have_attribute("src", re.compile(r"/appearance/my-logo\.img"))
        self.page.set_viewport_size(PHONE)
        self.assertLessEqual(self.overflow(), 0)
        self.assertLessEqual(self.page.evaluate("(() => { const d = document.querySelector('#appearance-dialog'); return d.scrollWidth - d.clientWidth })()"), 0)
        self.page.screenshot(path=str(ARTIFACTS / "admin-appearance-phone.png"))
        self.page.locator("[data-logo-remove]").click()
        expect(self.page.locator('[data-set-logo=""]')).to_have_attribute("aria-checked", "true")
        expect(self.page.locator(".top .brand img.brand-logo")).to_have_attribute("src", re.compile(r"/appearance/logo\.img"))


class AndroidAppsPages(BrowserTest):
    """Pages des applications Android (fonctionnalité expérimentale) : barre de navigation avec l'entrée de plus,
    pages sans ascenseur horizontal ni erreur, sur ordinateur et téléphone. Index local fabriqué : pas d'Internet."""

    def setUp(self):
        super().setUp()
        from loco import android_apps, features
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, '["android"]'))
            conn.execute("DELETE FROM android_apps")
            conn.execute("UPDATE android_sources SET enabled=0")
            source = conn.execute("INSERT INTO android_sources (name, url, fingerprint, position, added_at, apps, synced_at, checked_at) "
                                  "VALUES ('Dépôt de démonstration', 'https://demo.test/fdroid/repo', ?, 40, ?, 1, ?, ?)",
                                  ("c" * 64, stamp(), stamp()[:16], stamp()[:16])).lastrowid
            conn.execute("INSERT INTO android_apps (package, store, source_id, name, added_at) VALUES "
                         "('org.example.notes', 'fdroid', ?, 'Carnet de notes très utile au quotidien', ?), "
                         "('com.example.game', 'play', NULL, 'Jeu', ?)", (source, stamp(), stamp()))
        version = {"added": 1, "file": {"name": "/org.example.notes_3.apk", "sha256": "d" * 64, "size": 123456},
                   "manifest": {"versionName": "1.3.0-beta-très-longue-version-123456", "versionCode": 3,
                                "usesSdk": {"minSdkVersion": 26, "targetSdkVersion": 34}, "signer": {"sha256": ["e" * 64]}}}
        row = android_apps.project("org.example.notes", {"metadata": {"name": {"en-US": "Carnet de notes très utile au quotidien"},
                                   "summary": {"en-US": "Prendre des notes"}, "categories": ["Writing"], "description": {"en-US": "Texte. " * 400}},
                                   "versions": {"a": version}})
        with android_apps._index() as idx:
            idx.execute("DELETE FROM apps")
            idx.execute("DELETE FROM sources")
            idx.execute("INSERT INTO apps (source_id, " + ", ".join(android_apps.COLUMNS) + ") VALUES (?" + ", ?" * len(android_apps.COLUMNS) + ")",
                        (source, *(row[c] for c in android_apps.COLUMNS)))
            idx.execute("INSERT INTO sources (source_id, url, fingerprint, timestamp) VALUES (?, 'https://demo.test/fdroid/repo', ?, 1)",
                        (source, "c" * 64))
        self.source = source
        self.addCleanup(self.restore)

    def restore(self):
        from loco import features
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (features.EXPERIMENTAL_SETTING,))
            conn.execute("DELETE FROM android_apps")
            conn.execute("DELETE FROM android_sources WHERE known=''")
            conn.execute("UPDATE android_sources SET enabled=1")

    def check_pages(self):
        for path in ("/android/apps", "/android/store?category=all", f"/android/store/{self.source}/org.example.notes",
                     "/android/sources", "/fleet/deployments/new-android"):
            self.page.goto(path)
            self.assertLessEqual(self.overflow(), 0, path)
            bar = self.page.evaluate("(() => { const b = document.querySelector('.top-in'); return b.scrollWidth - b.clientWidth })()")
            self.assertLessEqual(bar, 0, f"{path} : la barre du haut déborde")


class TestAndroidAppsDesktop(AndroidAppsPages):
    def test_pages_fit_on_a_computer(self):
        self.check_pages()
        self.page.goto("/android/apps")
        expect(self.page.locator('#nav-system a[href="/android/apps"]')).to_have_attribute("aria-current", "page")
        self.page.locator("[data-open='#add-play']").click()
        expect(self.page.locator("#add-play")).to_be_visible()


class TestAndroidAppsPhone(AndroidAppsPages):
    viewport = PHONE

    def test_pages_fit_on_a_phone(self):
        self.check_pages()


class HomeAssistantPages(BrowserTest):
    """Home Assistant (fonctionnalité facultative), face à un faux Home Assistant : faux client ssh et fausse commande
    `ha` (tests/fake_homeassistant.py). Android est activé aussi : c'est la barre de navigation la plus chargée."""

    def setUp(self):
        super().setUp()
        import shutil
        import tempfile
        import fake_homeassistant
        from loco import features, homeassistant
        self.fake, self.hass = fake_homeassistant, homeassistant
        self.folder = tempfile.mkdtemp(prefix="loco-hass-ui-")
        self.addCleanup(shutil.rmtree, self.folder, True)
        ssh = fake_homeassistant.install(self.folder)
        for patch in (mock.patch("loco.homeassistant.ssh_binary", return_value=ssh), mock.patch.object(homeassistant, "STEPS", (0.1, 0.1))):
            patch.start()
            self.addCleanup(patch.stop)
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.OPTIONAL_SETTING, '["homeassistant"]'))
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, '["android"]'))
            conn.execute("DELETE FROM homeassistant_hosts")
            conn.execute("DELETE FROM remote_sessions")
        self.addCleanup(self.restore)

    def restore(self):
        from loco import adb, features
        with transaction() as conn:
            conn.execute("UPDATE remote_sessions SET state='closed' WHERE state!='closed'")
        deadline = time.time() + 20
        while time.time() < deadline and (self.hass._WORKERS or self.hass._REFRESH or adb._WORKERS):
            time.sleep(0.05)
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, ?)", (features.OPTIONAL_SETTING, features.EXPERIMENTAL_SETTING))
            conn.execute("DELETE FROM homeassistant_hosts")
            conn.execute("DELETE FROM remote_sessions")

    def tearDown(self):
        self.problems[:] = [p for p in self.problems if "Applying inline style violates" not in p]      # xterm.js, voir TestRelayChannel
        super().tearDown()

    def linked(self):
        """Instance déjà reliée (clé d'hôte confirmée), avec son premier relevé."""
        with transaction() as conn:
            host_id = conn.execute("INSERT INTO homeassistant_hosts (name, host, port, username, host_key, created_at, created_by) "
                                   "VALUES ('Maison', '192.168.43.80', 22, 'root', ?, ?, 'admin')",
                                   ("ssh-ed25519 " + self.fake.HOST_KEY, stamp())).lastrowid
        self.assertEqual(self.hass.refresh(host_id), "")
        return host_id

    def ran(self):
        try:
            return [line for line in (Path(self.folder) / "state" / "commands.log").read_text().splitlines() if "--raw-json" not in line and "--help" not in line]
        except OSError:
            return []

    def bar(self):
        return self.page.evaluate("(() => { const b = document.querySelector('.top-in'); return b.scrollWidth - b.clientWidth })()")


class TestHomeAssistantDesktop(HomeAssistantPages):
    def test_linking_shows_the_fingerprint_before_anything_else(self):
        self.page.goto("/homeassistant")
        expect(self.page.locator('#nav-system a[href="/homeassistant"]')).to_have_attribute("aria-current", "page")
        self.page.locator('a[href$="/enrollment#homeassistant"]').first.click()
        expect(self.page.locator("#hass-public-key")).to_contain_text("ssh-ed25519 AAAA")
        self.page.fill("[name=host]", "192.168.43.80")
        self.page.fill("[name=name]", "Maison")
        self.page.click("form[action$='/homeassistant/link'] button")
        digest = base64.b64encode(hashlib.sha256(base64.b64decode(self.fake.HOST_KEY)).digest()).decode().rstrip("=")
        expect(self.page.locator(".hass-confirm dd.mono")).to_have_text("SHA256:" + digest)
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM homeassistant_hosts").fetchone()[0], 0)
        self.page.click(".hass-confirm button.primary")
        self.page.goto("/homeassistant")
        self.page.get_by_role("link", name="Maison").click()
        host = self.page.locator(".hass-host")
        expect(host.locator(".metric").nth(0)).to_contain_text("2026.11.2 disponible")
        expect(host.locator(".metric").nth(2)).to_contain_text("à jour")             # le Supervisor n'a rien à proposer
        expect(host.locator(".metric").nth(2)).not_to_contain_text("disponible")
        expect(host.locator(".panel-h .pill.warn")).to_have_text("3 mises à jour")
        self.assertLessEqual(self.overflow(), 0)
        self.assertLessEqual(self.bar(), 0, "la barre du haut déborde")

    def test_an_update_is_confirmed_followed_in_place_and_not_offered_twice(self):
        host_id = self.linked()
        (Path(self.folder) / "state" / "slow").write_text("2")
        self.page.goto(f"/homeassistant/{host_id}")
        host = self.page.locator(".hass-host")
        host.locator("tr", has_text="Home Assistant Core").locator("button").click()
        dialog = self.page.locator("#hass-update")
        expect(dialog).to_be_visible()
        expect(dialog.locator("[data-fill-text=what]")).to_have_text("Maison : Home Assistant Core 2026.11.1 → 2026.11.2")
        expect(dialog.locator("[name=backup]")).to_be_checked()
        dialog.locator("button.primary").click()
        expect(self.page.locator(".flash, .toast").first).to_contain_text("Mise à jour lancée")
        self.page.evaluate("window.kept = true")
        row = host.locator(".hass-table").first.locator("tr", has_text="Home Assistant Core")
        expect(row.locator(".busy-note")).to_be_visible(timeout=LONG)                # en cours : plus de bouton sur cette ligne
        expect(row.locator("button")).to_have_count(0)
        expect(host.locator(".metric").nth(0)).to_contain_text("à jour", timeout=LONG)
        expect(host.locator(".metric").nth(0)).to_contain_text("2026.11.2")
        expect(host.locator("tr", has_text="sauvegarde avant").locator(".st.ok")).to_have_text("Réussie")
        self.assertTrue(self.page.evaluate("window.kept === true"), "la page a été rechargée au lieu d'être actualisée en place")
        self.assertEqual(self.ran(), ["core update --backup --no-progress"])

    def test_the_log_opens_on_demand(self):
        host_id = self.linked()
        self.page.goto(f"/homeassistant/{host_id}")
        self.page.locator(".hass-log > summary").click()
        expect(self.page.locator("[data-hass-log-text]")).to_contain_text("Home Assistant initialized")

    def test_the_terminal_is_a_real_shell_under_its_own_entry(self):
        host_id = self.linked()
        self.page.goto(f"/homeassistant/{host_id}")
        self.page.locator(".hass-actions form[action$='/shell'] button").first.click()
        self.page.wait_for_url(re.compile(r"/fleet/session/"))
        expect(self.page.locator("#remote-status")).to_contain_text("Connecté")
        expect(self.page.locator("#remote-status")).to_contain_text("terminal de Home Assistant")
        expect(self.page.locator('#nav-system a[href="/homeassistant"]')).to_have_attribute("aria-current", "page")
        expect(self.page.locator(".head a").first).to_have_attribute("href", "/homeassistant")
        self.page.locator("#remote-screen textarea").focus()
        self.page.keyboard.type("ha core restart\n")
        deadline = time.time() + 10
        while time.time() < deadline and self.ran() != ["core restart"]:
            time.sleep(0.1)
        self.assertEqual(self.ran(), ["core restart"])                               # tapé dans la page, exécuté par le shell
        self.page.click("#remote-close")
        expect(self.page.locator("#remote-status")).to_contain_text("Session fermée")


class TestHomeAssistantPhone(HomeAssistantPages):
    viewport = PHONE

    def test_the_page_fits_on_a_phone_even_with_every_entry_in_the_bar(self):
        host_id = self.linked()
        for path in ("/homeassistant", f"/homeassistant/{host_id}", "/"):
            self.page.goto(path)
            self.assertLessEqual(self.overflow(), 0, path)
            self.assertLessEqual(self.bar(), 0, f"{path} : la barre du haut déborde")
        self.page.goto(f"/homeassistant/{host_id}")
        self.page.locator(".hass-actions details.menu > summary").first.click()
        expect(self.page.locator(".hass-actions details.menu[open] .menu-list").first).to_be_visible()
        self.assertLessEqual(self.overflow(), 0, "menu ouvert")


class WazuhPages(BrowserTest):
    """Wazuh (fonctionnalité facultative) : réglages, liste des postes avec leur état, installation sur les postes cochés."""

    def setUp(self):
        super().setUp()
        from loco import features, wazuh
        patch = mock.patch.object(wazuh, "versions", return_value=(["4.14.10", "4.14.9"], 0, ""))
        patch.start()
        self.addCleanup(patch.stop)
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.OPTIONAL_SETTING, '["wazuh"]'))
            conn.execute("DELETE FROM settings WHERE key=?", (wazuh.SETTING,))
            conn.execute("DELETE FROM devices")
        self.addCleanup(self.restore)
        states = ({"installed": True, "version": "4.14.9", "active": True, "status": "connected", "manager": "wazuh.exemple.test", "id": "003", "name": "srv-fichiers"},
                  {"installed": False}, {"installed": True, "version": "4.13.1", "active": True, "status": "pending", "manager": "ancien-manager.exemple.test", "id": "", "name": ""},
                  {"installed": False, "role": "manager", "version": "4.14.9", "active": True})
        for index, state in enumerate(states):
            ident = dict(LINUX if index else WINDOWS, hostname=("srv-fichiers", "poste-comptabilite-02", "serveur-de-sauvegarde-du-batiment-b", "wazuh-manager")[index],
                         agent_version="2.167.0")
            agent = Agent(ident, f"192.168.43.{170 + index}", uid=hashlib.sha256(ident["hostname"].encode()).hexdigest()[:32])
            agent.enroll()
            agent.post("/agent/api/checkin", dict(agent.ident, wazuh=state), agent.token)

    def restore(self):
        from loco import features, wazuh
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, ?)", (features.OPTIONAL_SETTING, wazuh.SETTING))
            conn.execute("DELETE FROM devices")

    def configure(self):
        self.page.goto("/fleet/wazuh")
        self.page.fill("[name=manager]", "wazuh.exemple.test")
        self.page.select_option("select[name=version]", "4.14.9")
        self.page.fill("#reglages [name=group]", "servers")
        self.page.fill("[name=password]", "Enrolement-Wazuh-2026")
        self.page.click("#reglages button.primary")
        expect(self.page.locator(".flash, .toast").first).to_contain_text("Réglages Wazuh enregistrés")


class TestWazuhDesktop(WazuhPages):
    def test_settings_then_install_on_ticked_computers(self):
        self.page.goto("/fleet")
        self.page.click(".subnav a:has-text('Wazuh')")
        expect(self.page.locator(".subnav a.on")).to_have_text("Wazuh")
        expect(self.page.locator(".note.warn")).to_contain_text("n'est pas encore réglé")
        self.configure()
        expect(self.page.locator("[name=password]")).not_to_have_value("Enrolement-Wazuh-2026")     # jamais réaffiché
        expect(self.page.locator(".metric").nth(1)).to_contain_text("2")                            # deux postes équipés sur trois
        rows = self.page.locator("[data-pick-form] tbody tr")
        expect(rows).to_have_count(4)
        manager = rows.filter(has_text="wazuh-manager")
        expect(manager.locator(".st.ok")).to_have_text("Manager Wazuh")                 # le manager lui-même : rien à y poser
        expect(manager.locator("[data-pick]")).to_be_disabled()
        expect(manager.locator("button")).to_have_count(0)
        expect(self.page.locator("#acces")).to_contain_text("restrict,command=")      # accès au manager : ligne à autoriser
        expect(rows.filter(has_text="srv-fichiers").locator(".st.ok")).to_have_text("Connecté")
        expect(rows.filter(has_text="poste-comptabilite-02")).to_contain_text("Non installé")
        late = rows.filter(has_text="serveur-de-sauvegarde")
        expect(late).to_contain_text("relié à ancien-manager.exemple.test")
        expect(late.locator("button", has_text="Mettre à jour")).to_be_visible()
        submit = self.page.locator("[data-pick-submit]")
        expect(submit).to_be_disabled()
        expect(self.page.locator(".wazuh-bar [data-pick-all]")).to_be_hidden()     # sur ordinateur, seulement dans l'en-tête
        self.page.check("thead [data-pick-all]")
        expect(self.page.locator("[data-pick-count]")).to_have_text("3")
        rows.filter(has_text="srv-fichiers").locator("[data-pick]").uncheck()
        expect(self.page.locator("[data-pick-count]")).to_have_text("2")
        expect(submit).to_be_enabled()
        self.assertLessEqual(self.overflow(), 0)
        submit.click()
        expect(self.page.locator(".flash, .toast").first).to_contain_text("demandée sur 2 postes")
        expect(self.page.locator("[data-pick-form] .busy-note")).to_have_count(2)
        expect(rows.filter(has_text="poste-comptabilite-02").locator("[data-pick]")).to_be_disabled()
        self.assertLessEqual(self.overflow(), 0)

    def test_the_list_follows_the_agents_without_reloading(self):
        self.configure()
        self.page.goto("/fleet/wazuh")
        self.page.evaluate("window.notReloaded = true")
        row = self.page.locator("[data-pick-form] tbody tr", has_text="poste-comptabilite-02")
        expect(row).to_contain_text("Non installé")
        ident = dict(LINUX, hostname="poste-comptabilite-02", agent_version="2.167.0")
        agent = Agent(ident, "192.168.43.171", uid=hashlib.sha256(b"poste-comptabilite-02").hexdigest()[:32])
        agent.enroll()
        agent.post("/agent/api/checkin", dict(agent.ident, wazuh={"installed": True, "version": "4.14.9", "active": True, "status": "connected",
                                                                 "manager": "wazuh.exemple.test", "id": "007", "name": "poste-comptabilite-02"}), agent.token)
        expect(row.locator(".st.ok")).to_have_text("Connecté", timeout=LONG)
        expect(self.page.locator(".metric").nth(1)).to_contain_text("3")
        self.assertTrue(self.page.evaluate("window.notReloaded || null"), "la page Wazuh devait suivre sans se recharger")

    def test_device_page_offers_the_agent_in_its_menu(self):
        self.configure()
        self.page.click("a:has-text('poste-comptabilite-02')")
        self.page.click("summary[aria-label='Autres actions']")
        self.page.locator("button.menu-item", has_text="Installer l'agent Wazuh").click()
        expect(self.page.locator(".flash, .toast").first).to_contain_text("demandée sur 1 poste")
        expect(self.page.locator(".pending-item")).to_contain_text("Installation de l'agent Wazuh")
        self.assertLessEqual(self.overflow(), 0)


class TestWazuhPhone(WazuhPages):
    viewport = PHONE

    def test_the_page_fits_on_a_phone(self):
        self.configure()
        self.assertLessEqual(self.overflow(), 0)
        expect(self.page.locator("thead [data-pick-all]")).to_be_hidden()            # tableau en cartes : plus d'en-tête
        self.page.check(".wazuh-bar [data-pick-all]")                                  # la barre du bas prend le relais
        expect(self.page.locator("[data-pick-count]")).to_have_text("3")
        expect(self.page.locator("[data-pick-submit]")).to_be_enabled()
        self.assertLessEqual(self.overflow(), 0, "postes cochés")


class TestDesktopScreens(BrowserTest):
    """Bureau distant d'un poste à plusieurs écrans, face au vrai serveur RFB de l'agent Linux (écran simulé de
    tests/fake_agent.py) : la liste arrive par le flux du bureau, le choix change l'image, et il est retenu par poste."""

    def setUp(self):
        super().setUp()
        import shutil
        import tempfile
        import fake_agent
        from test_mcp_remote import AgentLoop
        self.folder = tempfile.mkdtemp(prefix="loco-screens-ui-")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.events = os.path.join(self.folder, "events.jsonl")
        patch = mock.patch.dict(os.environ, {"LOCO_TEST_EVENTS": self.events, "LOCO_TEST_WIDTH": "128", "LOCO_TEST_HEIGHT": "40"})
        patch.start()
        self.addCleanup(patch.stop)
        module = fake_agent.load_agent()
        module.PROGRAM = os.path.join(str(ROOT), "tests", "fake_agent.py")
        with transaction() as conn:
            conn.execute("DELETE FROM remote_sessions")
        agent = Agent(dict(LINUX, hostname="poste-ecrans"), "192.168.43.81", uid=hashlib.sha256(b"poste-ecrans").hexdigest()[:32])
        agent.enroll()
        self.dev = device(agent.uid)
        self.loop = AgentLoop(agent, module)
        self.loop.start()
        self.addCleanup(self.stop_agent)

    def stop_agent(self):
        self.loop.stopping.set()
        self.loop.join(10)
        with transaction() as conn:
            conn.execute("DELETE FROM remote_sessions")

    def open_desktop(self, page):
        page.goto(f"/fleet/{self.dev['id']}")
        page.locator(".device-actions form", has=page.locator("input[name=kind][value=desktop]")).first.locator("button").first.click()
        page.wait_for_url(re.compile(r"/fleet/session/"))
        expect(page.locator("#remote-status")).to_contain_text("Connecté")
        return page.locator("#remote-screen canvas").first

    def chosen(self):
        try:
            with open(self.events) as f:
                return [json.loads(line)[1] for line in f if json.loads(line)[0] == "screen"]
        except OSError:
            return []

    def test_two_screens_can_be_shown_one_at_a_time_and_the_choice_is_kept(self):
        with mock.patch.dict(os.environ, {"LOCO_TEST_SCREENS": "2"}):
            canvas = self.open_desktop(self.page)
            expect(canvas).to_have_attribute("width", "128")                      # d'abord tout le bureau, comme avant
            field, choice = self.page.locator("#remote-screen-field"), self.page.locator("#remote-screen-choice")
            expect(field).to_be_visible()
            expect(choice.locator("option")).to_have_text(["Tous les écrans", "Écran 1 · 64 × 40 · principal", "Écran 2 · 64 × 40"])
            expect(choice).to_have_value("0")
            choice.select_option("2")
            expect(canvas).to_have_attribute("width", "64")
            expect(self.page.locator("#remote-readout")).to_contain_text("64 × 40")
            self.assertEqual(self.chosen(), [2])
            self.assertLessEqual(self.overflow(), 0)
            # Un clic au coin de l'image tombe au coin de l'écran montré, pas du bureau entier.
            box = canvas.bounding_box()
            self.page.mouse.click(box["x"] + box["width"] - 2, box["y"] + box["height"] - 2)
            deadline = time.time() + 5
            moves = []
            while time.time() < deadline and not moves:
                with open(self.events) as f:
                    moves = [json.loads(line) for line in f if json.loads(line)[0] == "motion"]
                time.sleep(0.1)
            self.assertTrue(moves and all(m[1] < 64 for m in moves), moves[-3:])
            self.assertGreaterEqual(moves[-1][1], 60)
            # Session suivante sur ce poste, dans ce navigateur : l'écran choisi revient tout seul.
            self.page.click("#remote-close")
            second = self.watch(self.context.new_page())
            canvas = self.open_desktop(second)
            expect(canvas).to_have_attribute("width", "64")
            expect(second.locator("#remote-screen-choice")).to_have_value("2")
            second.locator("#remote-screen-choice").select_option("0")
            expect(canvas).to_have_attribute("width", "128")
            self.assertEqual(self.chosen(), [2, 2, 0])

    def test_a_single_screen_offers_no_choice(self):
        canvas = self.open_desktop(self.page)
        expect(canvas).to_have_attribute("width", "128")
        self.page.wait_for_timeout(500)
        expect(self.page.locator("#remote-screen-field")).to_be_hidden()
        self.assertEqual(self.chosen(), [])



class McpApps(BrowserTest):
    """Serveur MCP : tuiles Claude et Codex (liens vers les applications), page d'autorisation OAuth."""

    def authorize_url(self):
        r = app.test_client().post("/mcp/oauth/register", json={"redirect_uris": ["http://127.0.0.1:53682/callback"],
                                                                  "client_name": "Claude Code"})
        verifier = base64.urlsafe_b64encode(os.urandom(40)).decode().rstrip("=")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        import urllib.parse
        return "/mcp/oauth/authorize?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": r.get_json()["client_id"], "redirect_uri": "http://127.0.0.1:53682/callback",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "etat", "scope": "mcp"})


class TestMcpAppsDesktop(McpApps):
    def test_a_tile_downloads_the_installer_and_the_consent_returns_to_the_application(self):
        self.page.goto("/accounts/mcp")
        claude = self.page.locator(".app-tile.claude")
        expect(claude.locator(".brand-logo")).to_be_visible()
        self.assertLessEqual(self.overflow(), 0)
        claude.click()
        dialog = self.page.locator("#mcp-install-claude")
        expect(dialog).to_be_visible()
        expect(dialog.locator("input[value=list_devices]")).to_be_checked()               # consultation d'office
        expect(dialog.locator("input[value=read_file]")).not_to_be_checked()             # jamais l'accès distant
        dialog.locator("select[name=system]").select_option("linux")
        with self.page.expect_download() as caught:
            dialog.locator("button.primary").click()
        download = caught.value
        self.assertEqual(download.suggested_filename, "ajouter-loco-a-claude.sh")
        expect(dialog).to_be_hidden(timeout=6000)                                          # fenêtre refermée, page rechargée
        expect(self.page.locator(".mcp-table")).to_contain_text("obtenu par l'installateur Claude")
        captured = []
        self.context.route(re.compile(r"^http://127\.0\.0\.1:53682/"), lambda route: (captured.append(route.request.url), route.abort()))
        self.page.goto(self.authorize_url())
        expect(self.page.locator("h1")).to_have_text("Autoriser Claude Code")
        expect(self.page.locator(".app-ident .brand-logo")).to_be_visible()
        self.page.click("button[name=decision][value=allow]")
        for _ in range(40):
            if captured:
                break
            self.page.wait_for_timeout(100)
        self.assertTrue(captured, "pas de retour vers l'application")
        self.assertRegex(captured[0], r"^http://127\.0\.0\.1:53682/callback\?code=[^&]+&state=etat&iss=")
        self.problems[:] = [p for p in self.problems if "53682" not in p]                # retour coupé exprès


class TestMcpAppsPhone(McpApps):
    viewport = PHONE

    def test_the_tiles_and_the_consent_fit_on_a_phone(self):
        self.page.goto("/accounts/mcp")
        claude = self.page.locator(".app-tile.claude").bounding_box()
        codex = self.page.locator(".app-tile.codex").bounding_box()
        self.assertGreater(codex["y"], claude["y"] + claude["height"] - 1)                 # l'une sous l'autre
        self.assertLessEqual(self.overflow(), 0)
        self.page.locator(".app-tile.codex").click()
        expect(self.page.locator("#mcp-install-codex")).to_be_visible()
        self.assertLessEqual(self.overflow(), 0, "fenêtre de l'installateur")
        self.page.locator("#mcp-install-codex [data-close]").first.click()
        self.page.goto(self.authorize_url())
        expect(self.page.locator("h1")).to_have_text("Autoriser Claude Code")
        self.assertLessEqual(self.overflow(), 0)

class BackupsPages(BrowserTest):
    """Page Sauvegardes, face à un faux Proxmox HTTPS (tests/fake_proxmox.py) et au faux Home Assistant ; destination
    externe : un dossier temporaire."""

    def setUp(self):
        super().setUp()
        import shutil
        import tempfile
        import fake_homeassistant
        import fake_proxmox
        from loco import backups, features, homeassistant, offsite, proxmox
        self.hass, self.pve_module = homeassistant, proxmox
        self.pve = fake_proxmox.FakeProxmox().start()
        self.addCleanup(self.pve.stop)
        self.folder = tempfile.mkdtemp(prefix="loco-backups-ui-")
        self.addCleanup(shutil.rmtree, self.folder, True)
        ssh = fake_homeassistant.install(self.folder)
        for patch in (mock.patch("loco.homeassistant.ssh_binary", return_value=ssh), mock.patch.object(proxmox, "POLL", 0.05)):
            patch.start()
            self.addCleanup(patch.stop)
        state = Path(self.folder) / "state"
        data = json.loads((state / "backups.json").read_text())
        (state / "files").mkdir()
        for b in data["backups"]:
            b["size_bytes"] = 2048
            (state / "files" / (b["slug"] + ".tar")).write_bytes(b"x" * 2048)
        (state / "backups.json").write_text(json.dumps(data))
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.OPTIONAL_SETTING, '["homeassistant", "proxmox"]'))
            for table in ("homeassistant_hosts", "proxmox_hosts", "backup_plans"):
                conn.execute(f"DELETE FROM {table}")
            cfg = offsite.defaults()
            cfg.update(type="folder", folder={"path": str(Path(self.folder) / "nas")})
            offsite.save(cfg, conn)
            hass_id = conn.execute("INSERT INTO homeassistant_hosts (name, host, port, username, host_key, created_at, created_by) "
                                   "VALUES ('Maison', '192.168.43.80', 22, 'root', ?, ?, 'admin')",
                                   ("ssh-ed25519 " + fake_homeassistant.HOST_KEY, stamp())).lastrowid
            with app.app_context():
                secret = proxmox._seal(fake_proxmox.SECRET)
            pve_id = conn.execute("INSERT INTO proxmox_hosts (name, host, port, token_id, secret, fingerprint, created_at, created_by) "
                                  "VALUES ('pve', '127.0.0.1', ?, ?, ?, ?, ?, 'admin')",
                                  (self.pve.port, fake_proxmox.TOKEN_ID, secret, self.pve.fingerprint, stamp())).lastrowid
        self.addCleanup(self.restore)
        self.assertEqual(homeassistant.refresh(hass_id), "")
        self.assertEqual(proxmox.refresh(pve_id), "")
        self.backups = backups
        # Une sauvegarde de loco au nom long : sa ligne et ses boutons doivent tenir sur un téléphone.
        os.makedirs(config.BACKUP_DIR, exist_ok=True)
        archive = Path(config.BACKUP_DIR) / "loco-serveur-de-demonstration-20261118-035657.tar.gz"
        archive.write_bytes(b"\x1f\x8b" + b"0" * 2048)
        self.addCleanup(archive.unlink)

    def restore(self):
        from loco import features, offsite
        deadline = time.time() + 20
        while time.time() < deadline and (self.hass._WORKERS or self.hass._REFRESH or self.pve_module._WORKERS or self.pve_module._REFRESH):
            time.sleep(0.05)
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, ?, ?)", (features.OPTIONAL_SETTING, offsite.CONFIG, offsite.STATE))
            for table in ("homeassistant_hosts", "proxmox_hosts", "backup_plans"):
                conn.execute(f"DELETE FROM {table}")

    def tearDown(self):
        self.problems[:] = [p for p in self.problems if "Applying inline style violates" not in p]
        super().tearDown()


class TestBackupsDesktop(BackupsPages):
    def test_back_up_checked_machines_then_plan_and_copy_home_assistant(self):
        self.page.goto("/backups")
        pve = self.page.locator(".pve-host")
        expect(pve.locator(".pve-guests tbody tr")).to_have_count(3)
        button = pve.locator("[data-pick-submit]")
        expect(button).to_be_disabled()
        pve.locator("input[name=vmid][value='106']").check()
        expect(button).to_be_enabled()
        expect(button).to_have_text(re.compile(r"Sauvegarder maintenant \(1\)"))
        self.assertLessEqual(self.overflow(), 0)
        button.click()
        expect(pve.locator(".pve-jobs")).to_contain_text("Réussie", timeout=LONG)      # suivie en place jusqu'au bout
        expect(pve.locator(".pve-guests tbody tr").nth(2)).to_contain_text("local")
        pve.locator("button[data-open^='#pve-plan-']").click()
        dialog = self.page.locator("dialog[open]")
        dialog.locator("input[name=scope][value=all]").check()
        dialog.locator("input[name=keep]").fill("2")
        dialog.locator("button.primary").click()
        expect(self.page.locator(".backup-plans")).to_contain_text("Chaque jour")
        expect(self.page.locator(".backup-plans")).to_contain_text("toutes les machines")
        self.page.locator("[data-tab=homeassistant]").click()
        copy = self.page.locator("form[action$='/copy'] button.primary")
        copy.click()
        panel = self.page.locator("[data-refresh^='hass-copy-']")
        expect(panel.locator(".pill.ok")).to_have_text("copiée", timeout=LONG)
        expect(self.page.locator(".backup-metrics")).to_contain_text("1 copiée sur la destination", timeout=LONG)   # tuiles suivies aussi
        self.assertEqual(len(list((Path(self.folder) / "nas").iterdir())), 1)
        for tab in ("proxmox", "homeassistant", "loco", "destination"):
            self.page.locator(f"[data-tab={tab}]").click()
            self.assertLessEqual(self.overflow(), 0, tab)


class TestBackupsPhone(BackupsPages):
    viewport = PHONE

    def test_every_tab_fits_on_a_phone(self):
        for width in (360, 320):
            self.page.set_viewport_size({"width": width, "height": 800})
            self.page.goto("/backups")
            for tab in ("proxmox", "homeassistant", "loco", "destination"):
                self.page.locator(f"[data-tab={tab}]").click()
                self.assertLessEqual(self.overflow(), 0, f"{tab} à {width} px")
            self.page.locator("[data-tab=loco]").click()
            row = self.page.locator(".backup-row").first
            self.assertGreater(row.locator(".backup-name").bounding_box()["width"], 150)     # nom lisible, pas une lettre par ligne
            self.page.locator("[data-tab=proxmox]").click()
            self.page.locator("button[data-open^='#pve-plan-']").click()
            self.assertLessEqual(self.page.evaluate("(() => { const d = document.querySelector('dialog[open]'); return d.scrollWidth - d.clientWidth })()"), 0)
            self.page.keyboard.press("Escape")


class TestAndroidAppPanel(BrowserTest):
    """Mon compte › Application Android : l'APK préconfiguré et son QR code, atteints par le menu du compte ; dans
    l'application elle-même, sa mise à jour et le changement de serveur. Tient sur un téléphone."""

    def test_the_account_menu_leads_to_the_apk(self):
        self.page.goto("/fleet")
        self.page.locator(".user-menu > summary").click()
        self.page.locator(".user-menu a[href='/account#application']").click()
        self.page.wait_for_url(BASE + "/account#application")
        expect(self.page.locator("[data-tab=application]")).to_have_attribute("aria-selected", "true")
        panel = self.page.locator("#application-android")
        expect(panel).to_be_visible()
        expect(panel.locator("a.btn.primary[href='/app/android/loco-admin.apk']")).to_be_visible()
        expect(panel.locator(".mfa-qr svg")).to_be_visible()
        self.assertEqual(panel.locator("a[href^='locoadmin://']").count(), 0)
        self.assertLessEqual(self.overflow(), 0)

    def test_it_fits_on_a_phone(self):
        for width in (360, 320):
            self.page.set_viewport_size({"width": width, "height": 800})
            self.page.goto("/account#application")
            expect(self.page.locator("#application-android")).to_be_visible()
            self.assertLessEqual(self.overflow(), 0, f"{width} px")

    def test_inside_the_app_it_offers_the_update_and_the_server(self):
        app = self.browser.new_context(viewport=PHONE, locale="fr-FR", base_url=BASE,
                                       user_agent="Mozilla/5.0 (Linux; Android 14; wv) Chrome/131 Mobile Safari/537.36 LocoAdmin/2.229.1")
        self.addCleanup(app.close)
        page = self.watch(app.new_page())
        self.sign_in(page)
        page.wait_for_url(BASE + "/")
        page.goto("/account#application")
        panel = page.locator("#application-android")
        expect(panel.locator("a.btn.primary[href='locoadmin://update']")).to_have_text("Mettre à jour l'application")
        expect(panel.locator("a[href='locoadmin://servers']")).to_be_visible()
        expect(panel.locator(".note.warn")).to_contain_text("plus récente")
        self.assertEqual(panel.locator("a[href='/app/android/loco-admin.apk']").count(), 0)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)


class TestBiometricSignIn(BrowserTest):
    """Connexion biométrique de l'application Android (2.231.0), vue du portail : un faux pont LocoAdmin (celui de
    l'application) note ce que la page lui dit. Bouton de connexion et demande d'emblée seulement s'il y a un mot de
    passe enregistré, jamais sur la page d'un échec ; envois de formulaires signalés ; panneau de Mon compte."""
    signed_in = False
    APP_UA = "Mozilla/5.0 (Linux; Android 14; wv) AppleWebKit/537.36 Chrome/131 Mobile Safari/537.36 LocoAdmin/2.231.0"

    def app_page(self, state="", vault=None):
        """Page dans un contexte « application » : son User-Agent et le faux pont, dont les appels survivent aux
        navigations (sessionStorage de l'onglet)."""
        vault = vault or {"saved": None, "capable": "biometric", "declined": False, "reason": ""}
        context = self.browser.new_context(viewport=PHONE, locale="fr-FR", base_url=BASE, user_agent=self.APP_UA)
        context.set_default_timeout(10000)
        self.addCleanup(context.close)
        context.add_init_script("""(function (state, vault) {
          var note = function () {
            var calls = JSON.parse(sessionStorage.getItem("appCalls") || "[]");
            calls.push(Array.prototype.slice.call(arguments)); sessionStorage.setItem("appCalls", JSON.stringify(calls));
          };
          window.LocoAdmin = {
            version: function () { return "2.231.0"; },
            unlockState: function () { note("unlockState"); return state; },
            unlock: function (auto) { note("unlock", auto); },
            signIn: function (u, p) { note("signIn", u, p); },
            passwordChanged: function (u, p) { note("passwordChanged", u, p); },
            signedOut: function () { note("signedOut"); },
            vaultState: function () { return JSON.stringify(vault); }
          };
          // Comme l'application : « page prête » une fois la page chargée (onPageFinished).
          window.addEventListener("load", function () { window.dispatchEvent(new Event("locoadmin:ready")); });
        })(%s, %s);""" % (json.dumps(state), json.dumps(vault)))
        return self.watch(context.new_page())

    def calls(self, page):
        return page.evaluate("JSON.parse(sessionStorage.getItem('appCalls') || '[]')")

    def test_a_saved_password_shows_the_button_and_is_asked_at_once(self):
        page = self.app_page(json.dumps({"user": "admin", "kind": "biometric"}))
        page.goto("/login")
        button = page.locator("[data-app-unlock]")
        expect(button).to_be_visible()
        expect(button).to_have_text("Se connecter par biométrie")
        expect(page.locator(".auth-app-user")).to_have_text("Compte admin · mot de passe enregistré dans l’application")
        expect(page.locator(".auth-or")).to_be_visible()
        self.assertEqual(self.calls(page), [["unlockState"], ["unlock", True]])
        button.click()
        self.assertEqual(self.calls(page)[-1], ["unlock", False])
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)

    def test_the_device_lock_has_its_own_words(self):
        page = self.app_page(json.dumps({"user": "admin", "kind": "device"}))
        page.goto("/login")
        expect(page.locator("[data-app-unlock]")).to_have_text("Se connecter avec le verrouillage de l’appareil")

    def test_nothing_saved_no_button(self):
        page = self.app_page("")
        page.goto("/login")
        expect(page.locator("[data-app-unlock]")).to_be_hidden()
        expect(page.locator(".auth-or")).to_be_hidden()
        self.assertEqual(self.calls(page), [["unlockState"]])

    def test_after_a_refused_attempt_nothing_is_asked(self):
        page = self.app_page(json.dumps({"user": "admin", "kind": "biometric"}))
        page.goto("/login")
        page.evaluate("sessionStorage.removeItem('appCalls')")
        page.fill("[name=username]", "admin")
        page.fill("[name=password]", "pas-le-bon")
        page.click(".auth-form button.primary")
        expect(page.locator(".note.err")).to_be_visible()
        self.problems[:] = [p for p in self.problems if "401" not in p]          # refus attendu du serveur
        self.assertEqual(page.evaluate("document.documentElement.dataset.appLogin"), "refused")
        expect(page.locator("[data-app-unlock]")).to_be_hidden()
        self.assertEqual(self.calls(page), [["signIn", "admin", "pas-le-bon"]])   # rien demandé à l'application ensuite

    def test_sign_in_and_sign_out_are_told_to_the_app(self):
        page = self.app_page("")
        page.goto("/login")
        page.fill("[name=username]", "admin")
        page.fill("[name=password]", fixture.ADMIN_PW)
        page.click(".auth-form button.primary")
        page.wait_for_url(BASE + "/")
        self.assertEqual(page.evaluate("document.documentElement.dataset.appPage"), "portal")
        self.assertEqual(page.evaluate("document.documentElement.dataset.appUser"), "admin")
        self.assertIn(["signIn", "admin", fixture.ADMIN_PW], self.calls(page))
        page.locator(".user-menu > summary").click()
        page.locator(".user-menu form[action='/logout'] button").click()
        page.wait_for_url(re.compile(r".*/login"))
        self.assertEqual(self.calls(page)[-2:], [["signedOut"], ["unlockState"]])

    def test_a_new_password_is_told_to_the_app(self):
        from loco import auth
        old, new = "Bio-Ancien-Mdp-2026", "Bio-Nouveau-Mdp-2026!"
        with transaction() as conn:
            auth.create_user(conn, "bio-change", old, "admin", must_change=False)
        self.addCleanup(self.drop_user, "bio-change")
        page = self.app_page("")
        page.goto("/login")
        page.fill("[name=username]", "bio-change")
        page.fill("[name=password]", old)
        page.click(".auth-form button.primary")
        page.wait_for_url(BASE + "/")
        page.goto("/account")
        page.fill("[name=current]", old)
        page.fill("[name=new]", new)
        page.fill("[name=confirm]", new)
        page.locator("form[data-password-form] button.primary").click()
        page.wait_for_url(BASE + "/")
        self.assertIn(["passwordChanged", "bio-change", new], self.calls(page))

    def test_an_older_app_is_offered_its_update_until_closed(self):
        page = self.app_page("")                                  # application 2.231.0, loco plus récent
        page.goto("/login")
        page.fill("[name=username]", "admin")
        page.fill("[name=password]", fixture.ADMIN_PW)
        page.click(".auth-form button.primary")
        page.wait_for_url(BASE + "/")
        note = page.locator(".note.app-update")
        expect(note).to_be_visible()
        expect(note.locator("a.btn")).to_have_attribute("href", "locoadmin://update")
        for width in (360, 320):
            page.set_viewport_size({"width": width, "height": 800})
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, f"{width} px")
        note.locator("[data-dismiss]").click()
        expect(note).to_have_count(0)
        page.goto("/fleet")
        expect(page.locator(".note.app-update")).to_have_count(0)    # fermée pour cette version, sur cet appareil

    def drop_user(self, name):
        with transaction() as conn:
            conn.execute("DELETE FROM web_sessions WHERE user_id IN (SELECT id FROM users WHERE username=?)", (name,))
            conn.execute("DELETE FROM users WHERE username=?", (name,))

    def account_tab(self, vault):
        page = self.app_page("", vault)
        page.goto("/login")
        page.fill("[name=username]", "admin")
        page.fill("[name=password]", fixture.ADMIN_PW)
        page.click(".auth-form button.primary")
        page.wait_for_url(BASE + "/")
        page.goto("/account#application")
        panel = page.locator("[data-app-vault]")
        expect(panel).to_be_visible()
        return page, panel

    def test_my_account_tells_where_the_saved_password_stands(self):
        saved = {"saved": {"user": "admin", "kind": "biometric"}, "capable": "biometric", "declined": False, "reason": ""}
        page, panel = self.account_tab(saved)
        expect(panel.locator(".panel-h .st.ok")).to_have_text("activée")
        expect(panel.locator("[data-vault-user]")).to_have_text("admin")
        expect(panel.locator("[data-vault-kind=biometric]")).to_be_visible()
        expect(panel.locator("[data-vault-kind=device]")).to_be_hidden()
        expect(panel.locator("a[href='locoadmin://forget']")).to_be_visible()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
        for vault, visible in (({"saved": None, "capable": "biometric", "declined": False, "reason": ""}, "none"),
                               ({"saved": None, "capable": "device", "declined": True, "reason": ""}, "declined"),
                               ({"saved": None, "capable": "", "declined": False, "reason": "lock"}, "unavailable"),
                               ({"saved": None, "capable": "", "declined": False, "reason": "android"}, "old")):
            page, panel = self.account_tab(vault)
            shown = panel.locator(".panel-b > [data-vault-state]:visible")
            expect(shown).to_have_count(1)
            self.assertEqual(shown.get_attribute("data-vault-state"), visible)
            expect(panel.locator(".panel-h .st:not(.ok)")).to_have_text("désactivée")
        expect(panel.locator("a[href='locoadmin://forget']")).to_be_hidden()


if __name__ == "__main__":
    unittest.main(verbosity=2)
