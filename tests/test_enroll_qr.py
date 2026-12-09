"""Enrôlement Android sans rien saisir (QR code vers l'APK préconfiguré) et clé d'inscription choisie, limitée en essais."""
import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_android
import test_portal as fixture
from test_fleet import Agent, FleetTest, LINUX, device
from loco import config, features, fleet
from loco.db import transaction

ANDROID = test_android.ANDROID


def fake_stamp(data, cfg):
    """apksign.stamp simulé : l'APK suivi de la configuration gravée, pour la relire dans le test."""
    return data + b"|" + cfg


class QrTest(FleetTest):
    def setUp(self):
        super().setUp()
        self.enable_android()
        self.addCleanup(self.reset_experimental)
        self.addCleanup(self.forget)
        self.apk_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.apk_dir.cleanup)
        self.apk = Path(self.apk_dir.name) / "loco-agent.apk"
        self.apk.write_bytes(b"PK\x03\x04 faux apk")

    def enable_android(self):
        with transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (features.EXPERIMENTAL_SETTING, json.dumps(["android"])))

    def reset_experimental(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (features.EXPERIMENTAL_SETTING,))

    def forget(self):
        with transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key IN (?, 'enroll_key')", (fleet.QR_SETTING,))
            conn.execute("DELETE FROM login_failures")

    def page_link(self, path="/enrollment"):
        page = self.admin.c.get(path).get_data(as_text=True)
        m = re.search(r'(https?://[^"<\s]+/agent/android/([A-Za-z0-9_-]{24,64})\.apk)', page)
        self.assertIsNotNone(m, "lien du QR code absent de la page")
        return page, m.group(1), m.group(2)

    def download(self, token, ip="192.168.43.80"):
        with mock.patch("loco.fleet.agent_apk", return_value=(str(self.apk), "a" * 64)), \
                mock.patch("loco.apksign.stamp", side_effect=fake_stamp):
            return fixture.loco.app.test_client().get(f"/agent/android/{token}.apk", headers={"X-Forwarded-For": ip})


class TestQrCode(QrTest):
    def test_the_page_shows_a_qr_code_to_the_preconfigured_apk(self):
        page, url, token = self.page_link()
        self.assertIn("<svg", page)
        self.assertIn("scannez ce QR code", page)
        self.assertTrue(url.startswith((config.HTTP_URL or config.HTTPS_URL) + "/agent/android/"))
        # La même page rechargée garde le même lien (pas un nouveau à chaque affichage).
        self.assertEqual(self.page_link()[2], token)

    def test_the_link_serves_the_apk_with_the_key_without_an_account(self):
        _page, _url, token = self.page_link()
        r = self.download(token)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "application/vnd.android.package-archive")
        cfg = json.loads(r.data.split(b"|", 1)[1])
        self.assertEqual(cfg["key"], Agent.key())
        self.assertTrue(cfg["server"].startswith("https://"))
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit WHERE action='parc.android.qr'").fetchone()[0] >= 1, True)

    def test_unknown_expired_or_disabled_links_are_refused(self):
        _page, _url, token = self.page_link()
        self.assertEqual(self.download("x" * 32).status_code, 404)
        self.assertEqual(self.download("court").status_code, 404)
        with transaction() as conn:
            links = json.loads(conn.execute("SELECT value FROM settings WHERE key=?", (fleet.QR_SETTING,)).fetchone()[0])
            for link in links:
                link["exp"] = time.time() - 1
            conn.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(links), fleet.QR_SETTING))
        self.assertEqual(self.download(token).status_code, 404)
        _page, _url, token = self.page_link()              # un nouveau lien remplace l'expiré
        self.reset_experimental()
        self.assertEqual(self.download(token).status_code, 404)

    def test_a_group_link_carries_the_group_key(self):
        with transaction() as conn:
            gid = conn.execute("INSERT INTO device_groups (name, updated_at) VALUES ('Téléphones', '')").lastrowid
        _page, _url, token = self.page_link(f"/enrollment?groupe={gid}")
        cfg = json.loads(self.download(token).data.split(b"|", 1)[1])
        with fixture.loco.app.test_request_context():
            self.assertEqual(cfg["key"], fleet.group_key(gid))
        with transaction() as conn:
            conn.execute("DELETE FROM device_groups WHERE id=?", (gid,))
        self.assertEqual(self.download(token).status_code, 404)     # groupe supprimé : le lien ne sert plus

    def test_nginx_serves_the_link_over_plain_http(self):
        conf = (Path(__file__).resolve().parents[1] / "conf" / "nginx-portal-http.conf").read_text(encoding="utf-8")
        self.assertIn(r"android/[A-Za-z0-9_-]+\.apk", conf)


class TestChosenKey(QrTest):
    def choose(self, key):
        return self.admin.post("/fleet/key/choose", {"key": key}, page="/fleet/settings")

    def test_a_chosen_key_enrolls_devices(self):
        self.assertEqual(self.choose("thomas-telephones-2026").status_code, 302)
        with fixture.loco.app.test_request_context():
            self.assertEqual(fleet.enroll_key(), "thomas-telephones-2026")
        phone = Agent(ANDROID, "192.168.43.71")
        self.assertEqual(phone.enroll(key="thomas-telephones-2026").status_code, 200)
        self.assertIsNotNone(device(phone.uid))
        with transaction() as conn:
            detail = conn.execute("SELECT detail FROM audit WHERE action='parc.cle' ORDER BY id DESC").fetchone()[0]
        self.assertNotIn("thomas-telephones-2026", detail)            # jamais la clé dans le journal

    def test_weak_or_odd_keys_are_refused(self):
        for key in ("court", "avec espace dedans", "accentuée-clé-12", "g12-abcdefghijklmnop", "x" * 65):
            with self.subTest(key=key):
                self.choose(key)
                with fixture.loco.app.test_request_context():
                    self.assertNotEqual(fleet.enroll_key(), key)

    def test_too_many_wrong_keys_make_the_address_wait(self):
        self.choose("thomas-telephones-2026")
        guesser = Agent(LINUX, "192.168.43.99")
        for n in range(fleet.KEY_FAILURES):
            self.assertEqual(guesser.enroll(key=f"essai-{n:04d}-mauvais").status_code, 403)
        self.assertEqual(guesser.enroll(key="thomas-telephones-2026").status_code, 429)   # même la bonne, un temps
        other = Agent(dict(LINUX, hostname="autre"), "192.168.43.98")
        self.assertEqual(other.enroll(key="thomas-telephones-2026").status_code, 200)     # une autre adresse, non

    def test_the_settings_page_offers_to_choose_the_key(self):
        page = self.admin.c.get("/fleet/settings").get_data(as_text=True)
        self.assertIn("/fleet/key/choose", page)
        self.assertIn("Choisir cette clé", page)


if __name__ == "__main__":
    unittest.main()
