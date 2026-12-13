"""Application Android d'administration (le portail en application, android/client/admin) : APK servi préconfiguré
pour ce serveur (adresses et autorité gravées dans le bloc de signature, rien de secret), version annoncée pour sa mise
à jour, panneau de Mon compte (téléchargement, QR code ; réglages et mise à jour quand la page est ouverte dedans)."""
import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_portal as fixture
from test_apksign import synthetic_apk
from test_fleet import FleetTest
from loco import admin_app, apksign, auth, config, fleet
from loco.addresses import enroll_servers
from loco.db import transaction

CERT = "-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----\n"      # « ABC » : seul le DER compte ici
CERT2 = "-----BEGIN CERTIFICATE-----\nREVG\n-----END CERTIFICATE-----\n"     # autorité d'entreprise, en second


class AdminAppTest(FleetTest):
    def setUp(self):
        super().setUp()
        os.makedirs(config.TLS_DIR, exist_ok=True)
        self.trust = os.path.join(config.TLS_DIR, "trust.pem")
        with open(self.trust, "w") as f:
            f.write("# faisceau des agents\n" + CERT + CERT2)
        self.addCleanup(lambda: os.path.exists(self.trust) and os.unlink(self.trust))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.apk = Path(folder.name) / "loco-admin.apk"
        self.apk.write_bytes(synthetic_apk())

    def anonymous(self):
        return fixture.loco.app.test_client()

    def served(self, path=None):
        with mock.patch("loco.fleet.release_apk", return_value=(str(path or self.apk), "a" * 64)):
            return self.anonymous().get("/app/android/loco-admin.apk")


class TestPreconfiguredApk(AdminAppTest):
    def test_the_apk_is_served_preconfigured_without_an_account(self):
        r = self.served()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "application/vnd.android.package-archive")
        self.assertIn("filename=loco-admin.apk", r.headers["Content-Disposition"])
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        cfg = json.loads(apksign.read_loco(r.data))
        self.assertEqual(cfg["app"], "admin")
        self.assertEqual(cfg["servers"], enroll_servers()[:4])
        self.assertTrue(all(s.startswith("https://") for s in cfg["servers"]))
        # Le faisceau entier (autorité loco en tête, puis celle d'entreprise), sans le texte autour, et son empreinte.
        self.assertEqual(cfg["pem"], CERT + CERT2.rstrip("\n") + "\n")
        self.assertEqual(cfg["ca"], hashlib.sha256(b"ABC").hexdigest())
        self.assertNotIn("key", cfg)                          # rien de secret : pas de clé d'inscription

    def test_a_publicly_trusted_certificate_needs_no_authority(self):
        os.unlink(self.trust)
        cfg = json.loads(apksign.read_loco(self.served().data))
        self.assertEqual((cfg["ca"], cfg["pem"]), ("", ""))

    def test_unavailable_apk_answers_503(self):
        with mock.patch("loco.fleet.release_apk", return_value=(None, "absent de la version publiée")):
            r = self.anonymous().get("/app/android/loco-admin.apk")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.headers["Retry-After"], "30")
        self.assertIn("indisponible", r.get_data(as_text=True))

    def test_an_unsigned_apk_is_not_served(self):
        bad = self.apk.with_name("pas-signe.apk")
        bad.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        self.assertEqual(self.served(bad).status_code, 503)

    def test_version_is_public_and_not_cached(self):
        r = self.anonymous().get("/app/android/version")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {"version": config.VERSION})
        self.assertEqual(r.headers["Cache-Control"], "no-store")


class TestReleaseApk(AdminAppTest):
    """L'APK de la release GitHub de cette version, vérifié par SHA256SUMS, gardé en cache."""

    def setUp(self):
        super().setUp()
        self.cache = fleet._apk_cache("loco-admin")
        self.addCleanup(lambda: os.path.exists(self.cache) and os.unlink(self.cache))

    def fetch(self, data, listed_sha):
        asset = f"loco-admin-{config.VERSION}.apk"

        def get(url, limit):
            if url.endswith("/SHA256SUMS"):
                return f"{'0' * 64}  loco-agent-{config.VERSION}.apk\n{listed_sha}  {asset}\n".encode()
            self.assertTrue(url.endswith(f"/v{config.VERSION}/{asset}"))
            return data
        with mock.patch("loco.fleet._get_url", side_effect=get):
            return fleet.release_apk("loco-admin", fetch=True)

    def test_the_admin_apk_comes_from_the_release(self):
        data = synthetic_apk()
        path, sha = self.fetch(data, hashlib.sha256(data).hexdigest())
        self.assertEqual(path, self.cache)
        self.assertTrue(path.endswith(f"loco-admin-{config.VERSION}.apk"))
        self.assertEqual(sha, hashlib.sha256(data).hexdigest())
        self.assertEqual(fleet.release_apk("loco-admin"), (self.cache, sha))          # ensuite, depuis le cache

    def test_a_wrong_checksum_is_refused(self):
        path, reason = self.fetch(synthetic_apk(), "f" * 64)
        self.assertIsNone(path)
        self.assertIn("SHA-256", reason)
        self.assertFalse(os.path.exists(self.cache))

    def test_only_loco_apks(self):
        with self.assertRaises(ValueError):
            fleet.release_apk("../../etc/passwd")


class TestAccountPanel(AdminAppTest):
    def page(self, agent=None):
        headers = {"User-Agent": agent} if agent else {}
        with mock.patch("loco.fleet.release_apk", return_value=(None, "absent")), \
                mock.patch("loco.fleet.prefetch_apk") as prefetch:
            html = self.admin.c.get("/account", headers=headers).get_data(as_text=True)
        return html, prefetch

    def test_the_account_page_offers_the_preconfigured_apk(self):
        html, prefetch = self.page()
        self.assertIn('data-tab="application"', html)
        self.assertIn('href="/app/android/loco-admin.apk"', html)
        self.assertIn("<svg", html)                                                   # QR code
        url = config.portal_url().rstrip("/") + "/app/android/loco-admin.apk"
        self.assertIn(url, html)
        grouped = ":".join(re.findall("..", hashlib.sha256(b"ABC").hexdigest())).upper()
        self.assertIn(grouped, html)                                                   # empreinte, pour l'APK générique
        self.assertIn("pas encore présent sur ce serveur", html)
        prefetch.assert_called_once_with("loco-admin")                                 # récupéré en arrière-plan
        self.assertNotIn("locoadmin://", html)

    def test_inside_an_older_app_the_page_offers_its_update_and_settings(self):
        html, prefetch = self.page("Mozilla/5.0 (Linux; Android 14) Chrome/120 Mobile Safari/537.36 LocoAdmin/2.229.1")
        self.assertIn('href="locoadmin://update"', html)
        self.assertIn('href="locoadmin://servers"', html)
        self.assertIn("Une version plus récente de l'application est disponible", html)
        self.assertNotIn('href="/app/android/loco-admin.apk"', html)
        prefetch.assert_not_called()

    def test_inside_an_up_to_date_app_no_update_is_announced(self):
        html, _prefetch = self.page(f"Mozilla/5.0 LocoAdmin/{config.VERSION}")
        self.assertIn('href="locoadmin://settings"', html)       # 2.232 et après : la recherche est dans les paramètres
        self.assertNotIn("Une version plus récente de l'application est disponible", html)
        self.assertNotIn('href="locoadmin://install"', html)

    def test_the_user_menu_leads_to_the_app_tab(self):
        html, _prefetch = self.page()
        self.assertIn('href="/account#application"', html)

    def test_version_of_the_app_is_read_from_its_user_agent_only(self):
        with fixture.loco.app.test_request_context(headers={"User-Agent": "x LocoAdmin/2.230.0 y"}):
            self.assertEqual(admin_app.app_version(), "2.230.0")
        with fixture.loco.app.test_request_context(headers={"User-Agent": "NotLocoAdmin/2.230.0x"}):
            self.assertIsNone(admin_app.app_version())


class TestBiometricSignInMarks(unittest.TestCase):
    """Connexion biométrique de l'application (2.231.0) : le portail marque ses pages pour elle (connexion, double
    authentification, mot de passe temporaire, session ouverte, échec d'une connexion) et lui donne le bouton de la page
    de connexion et le panneau de Mon compte ; un navigateur n'en voit rien. Le mot de passe ne passe jamais par là."""
    UA = "Mozilla/5.0 (Linux; Android 14; wv) Chrome/131 Mobile Safari/537.36 LocoAdmin/2.231.0"

    def setUp(self):
        fixture.reset_failures()
        self.addCleanup(fixture.reset_failures)

    def app(self):
        b = fixture.Browser()
        b.c.environ_base["HTTP_USER_AGENT"] = self.UA
        return b

    def html_tag(self, html):
        return re.search(r"<html[^>]*>", html).group(0)

    def account(self, name, password="Bio-Password-2026", must_change=False, mfa=False):
        with transaction() as conn:
            auth.create_user(conn, name, password, "admin", must_change=must_change)
            if mfa:
                conn.execute("UPDATE users SET mfa_enabled=1, totp_secret='x' WHERE username=?", (name,))
        self.addCleanup(self.drop, name)
        return password

    def drop(self, name):
        with transaction() as conn:
            conn.execute("DELETE FROM web_sessions WHERE user_id IN (SELECT id FROM users WHERE username=?)", (name,))
            conn.execute("DELETE FROM users WHERE username=?", (name,))

    def test_the_login_page_offers_the_button_to_the_app_only(self):
        html = self.app().c.get("/login").get_data(as_text=True)
        tag = self.html_tag(html)
        self.assertIn('data-app-page="login"', tag)
        self.assertNotIn("data-app-user", tag)
        self.assertNotIn("data-app-login", tag)
        button = re.search(r"<button[^>]*data-app-unlock[^>]*>", html).group(0)
        self.assertIn("hidden", button)                          # montré par app.js s'il y a un mot de passe enregistré
        self.assertIn('data-biometric="Se connecter par biométrie"', button)
        self.assertIn("data-device=", button)
        self.assertIn("data-app-unlock-user", html)
        browser = fixture.Browser().c.get("/login").get_data(as_text=True)
        self.assertNotIn("data-app-", browser)

    def test_a_refused_or_blocked_sign_in_is_marked(self):
        b = self.app()
        r = b.login("admin", "pas-le-bon-mot-de-passe")
        self.assertEqual(r.status_code, 401)
        self.assertIn('data-app-login="refused"', self.html_tag(r.get_data(as_text=True)))
        with transaction() as conn:
            for _ in range(config.LOGIN_MAX_PER_USER):
                conn.execute("INSERT INTO login_failures (at, ip, username) VALUES (strftime('%s','now'), '10.9.9.9', 'admin')")
        r = b.login("admin", fixture.ADMIN_PW)
        self.assertEqual(r.status_code, 429)
        self.assertIn('data-app-login="blocked"', self.html_tag(r.get_data(as_text=True)))

    def test_signed_in_pages_carry_the_account(self):
        b = self.app()
        self.assertEqual(b.login("admin", fixture.ADMIN_PW).status_code, 302)
        tag = self.html_tag(b.c.get("/fleet").get_data(as_text=True))
        self.assertIn('data-app-page="portal"', tag)
        self.assertIn('data-app-user="admin"', tag)
        browser = fixture.Browser()
        browser.login("admin", fixture.ADMIN_PW)
        self.assertNotIn("data-app-", self.html_tag(browser.c.get("/fleet").get_data(as_text=True)))

    def test_temporary_password_and_second_factor_pages_are_told_apart(self):
        b = self.app()
        b.login("bio-temp", self.account("bio-temp", must_change=True))
        tag = self.html_tag(b.c.get("/account").get_data(as_text=True))
        self.assertIn('data-app-page="setup"', tag)
        self.assertIn('data-app-user="bio-temp"', tag)
        b = self.app()
        r = b.login("bio-mfa", self.account("bio-mfa", mfa=True))
        self.assertTrue(r.headers["Location"].endswith("/login/mfa"))
        self.assertIn('data-app-page="mfa"', self.html_tag(b.c.get("/login/mfa").get_data(as_text=True)))

    def test_my_account_shows_the_biometric_panel_in_the_app(self):
        b = self.app()
        b.login("admin", fixture.ADMIN_PW)
        html = b.c.get("/account").get_data(as_text=True)
        panel = re.search(r'<section[^>]*data-app-vault[^>]*>', html).group(0)
        self.assertIn("hidden", panel)                           # rempli par app.js d'après l'application
        for href in ("locoadmin://forget", "locoadmin://offer", "locoadmin://update", "locoadmin://servers"):
            self.assertIn(f'href="{href}"', html)
        for state in ("saved", "none", "declined", "unavailable", "old"):
            self.assertRegex(html, rf'data-vault-state="[^"]*\b{state}\b')
        self.assertNotIn("Application web", html)
        browser = fixture.Browser()
        browser.login("admin", fixture.ADMIN_PW)
        html = browser.c.get("/account").get_data(as_text=True)
        self.assertNotIn("data-app-vault", html)
        self.assertIn("Application web", html)


class TestUpdateNote(unittest.TestCase):
    """Application plus ancienne que loco : une note en haut des pages du portail propose sa mise à jour, jusqu'à ce
    qu'on la ferme pour cette version ; « locoadmin://install » pour les applications qui savent l'installer d'un coup,
    « locoadmin://update » pour les plus anciennes. Rien dans un navigateur, ni pour une application à jour."""

    def setUp(self):
        fixture.reset_failures()
        self.addCleanup(fixture.reset_failures)

    def page(self, agent, path="/fleet"):
        b = fixture.Browser()
        if agent:
            b.c.environ_base["HTTP_USER_AGENT"] = agent
        b.login("admin", fixture.ADMIN_PW)
        return b.c.get(path).get_data(as_text=True)

    def note(self, html):
        m = re.search(r'<div class="note row-between app-update"[^>]*>.*?</div>', html, re.S)
        return m.group(0) if m else None

    def test_an_older_app_is_offered_its_update(self):
        note = self.note(self.page("Mozilla/5.0 (Linux; Android 14; wv) LocoAdmin/2.231.0"))
        self.assertIsNotNone(note)
        self.assertIn('data-dismissible="app-update"', note)
        self.assertIn(f'data-token="{config.VERSION}"', note)
        self.assertIn(f"Nouvelle version de l'application loco : {config.VERSION}.", note)
        self.assertIn('href="locoadmin://update"', note)          # 2.231 : chercher puis proposer
        self.assertIn("data-dismiss", note)

    def test_a_recent_app_installs_in_one_go(self):
        with mock.patch.object(config, "VERSION", "2.233.0"):
            note = self.note(self.page("Mozilla/5.0 LocoAdmin/2.232.0"))
        self.assertIn('href="locoadmin://install"', note)
        self.assertIn('data-token="2.233.0"', note)

    def test_nothing_for_an_app_up_to_date_nor_for_a_browser(self):
        self.assertIsNone(self.note(self.page(f"Mozilla/5.0 LocoAdmin/{config.VERSION}")))
        self.assertIsNone(self.note(self.page(None)))

    def test_my_account_keeps_its_own_offer(self):
        html = self.page("Mozilla/5.0 LocoAdmin/2.231.0", "/account")
        self.assertIsNone(self.note(html))
        self.assertIn('href="locoadmin://update"', html)            # onglet Application Android


class TestAppSettingsEntry(unittest.TestCase):
    """Application qui a son écran de paramètres (2.232.0 et après) : le menu du compte et Mon compte y mènent
    (« locoadmin://settings ») ; une application plus ancienne et un navigateur gardent l'onglet Application Android."""

    def setUp(self):
        fixture.reset_failures()
        self.addCleanup(fixture.reset_failures)

    def page(self, agent, path="/fleet"):
        b = fixture.Browser()
        if agent:
            b.c.environ_base["HTTP_USER_AGENT"] = agent
        b.login("admin", fixture.ADMIN_PW)
        return b.c.get(path).get_data(as_text=True)

    def menu(self, html):
        return re.search(r'<div class="menu-list" role="menu">.*?</div>\s*</details>', html, re.S).group(0)

    def test_a_recent_app_opens_its_settings(self):
        agent = f"Mozilla/5.0 LocoAdmin/{config.VERSION}"
        menu = self.menu(self.page(agent))
        self.assertIn('href="locoadmin://settings"', menu)
        self.assertIn("Paramètres de l'application", menu)
        self.assertNotIn("#application", menu)
        account = self.page(agent, "/account")
        self.assertRegex(account, r'<a class="btn primary" href="locoadmin://settings">')
        self.assertNotIn('href="locoadmin://servers"', account)

    def test_an_older_app_and_a_browser_keep_the_tab(self):
        for agent in ("Mozilla/5.0 LocoAdmin/2.231.0", None):
            menu = self.menu(self.page(agent))
            self.assertIn('href="/account#application"', menu)
            self.assertNotIn("locoadmin://settings", menu)

    def test_an_outdated_recent_app_installs_from_my_account(self):
        with mock.patch.object(config, "VERSION", "2.233.0"):
            account = self.page("Mozilla/5.0 LocoAdmin/2.232.0", "/account")
        self.assertIn('href="locoadmin://install"', account)
        self.assertIn('href="locoadmin://settings"', account)


class TestFileManagerBridge(unittest.TestCase):
    """Gestionnaire de fichiers : dans l'application, les fichiers assemblés par la page et les archives ZIP des partages
    passent par le pont de l'application (le WebView ne les enregistre pas seul)."""

    def test_files_js_hands_blobs_and_zips_to_the_app(self):
        source = (Path(__file__).resolve().parent.parent / "portal" / "static" / "files.js").read_text(encoding="utf-8")
        self.assertIn("window.LocoAdmin && window.LocoAdmin.begin", source)
        self.assertIn("if (inApp()) return sendToApp(blob, name);", source)
        self.assertIn("await saveBlob(new Blob(parts), entry.name);", source)
        self.assertRegex(source, r"zip\(dir, names\) \{\n(?:.*\n){0,4}\s+if \(inApp\(\)\) \{")


if __name__ == "__main__":
    unittest.main()
