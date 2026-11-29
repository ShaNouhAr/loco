"""Caches servis par le serveur : analyse (nginx sliced, apt-cacher-ng), purge au cas par cas ou en entier, routes."""
import importlib.util
import re
import os
import shutil
import tempfile
import unittest
from unittest import mock

import test_portal as fixture
from test_portal import ADMIN_PW, Browser
from loco import appliance

# locoadmin est hors du paquet loco (l'agent tourne en root sans l'app) : importé à part pour ses fonctions pures.
_spec = importlib.util.spec_from_file_location("locoadmin", os.path.join(fixture.ROOT, "portal", "locoadmin.py"))
locoadmin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(locoadmin)


def _nginx_file(root, key, size, sub="ab/cd"):
    d = os.path.join(root, sub)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, os.urandom(8).hex())
    with open(path, "wb") as f:
        f.write(b"binheader\nKEY: " + key + b"\nHTTP/1.1 200 OK\r\n\r\n" + b"x" * size)
    return path


class TestCacheScan(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="lr-cache-")
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def test_nginx_merges_slices_into_one_object(self):
        wu = os.path.join(self.root, "wucache")
        os.makedirs(wu)
        _nginx_file(wu, b"dl.ms.com/a/big.cab bytes=0-1048575", 1000)
        _nginx_file(wu, b"dl.ms.com/a/big.cab bytes=1048576-2097151", 1000, "zz/zz")
        _nginx_file(wu, b"dl.ms.com/a/small.psf bytes=0-10", 10, "11/22")
        total, count, objs = locoadmin._scan_nginx(wu)
        self.assertEqual(count, 3)                       # trois fichiers sur le disque
        self.assertEqual(len(objs), 2)                   # deux objets logiques
        big = next(o for o in objs.values() if o["name"] == "big.cab")
        self.assertEqual(big["parts"], 2)
        self.assertEqual(big["context"], "dl.ms.com/a")
        self.assertGreater(total, 2000)

    def test_purge_object_then_everything(self):
        wu = os.path.join(self.root, "wucache")
        os.makedirs(wu)
        _nginx_file(wu, b"h/a.bin bytes=0-1", 50)
        _nginx_file(wu, b"h/a.bin bytes=2-3", 50, "zz/zz")
        _nginx_file(wu, b"h/b.bin bytes=0-1", 50, "11/22")
        a = next(o for o in locoadmin._scan_nginx(wu)[2].values() if o["name"] == "a.bin")
        with mock.patch.object(locoadmin, "read_conf", return_value={"DATA": self.root}):
            self.assertGreater(locoadmin.purge_cache("wu", entry_id=a["id"]), 0)
            self.assertEqual(locoadmin._scan_nginx(wu)[1], 1)   # seul b.bin reste
            self.assertEqual(locoadmin.purge_cache("wu", entry_id="bad"), 0)
            locoadmin.purge_cache("wu", everything=True)
            self.assertEqual(locoadmin._scan_nginx(wu)[1], 0)

    def test_acng_ignores_head_and_internal_files(self):
        acng = os.path.join(self.root, "apt")
        pkg = os.path.join(acng, "debrep/pool/curl.deb")
        os.makedirs(os.path.dirname(pkg))
        os.makedirs(os.path.join(acng, "_xstore"))
        for path, blob in ((pkg, b"d" * 100), (pkg + ".head", b"HTTP/1.1 200\n"), (os.path.join(acng, "_xstore", "x"), b"z")):
            with open(path, "wb") as f:
                f.write(blob)
        total, count, objs = locoadmin._scan_acng(acng)
        self.assertEqual(count, 1)                        # .head et _xstore ignorés
        obj = next(iter(objs.values()))
        self.assertEqual(obj["name"], "curl.deb")
        with mock.patch.object(locoadmin, "_cache_dir", return_value=acng), \
             mock.patch.object(locoadmin, "_cache_kind", return_value="acng"):
            locoadmin.purge_cache("apt", entry_id=obj["id"])
        self.assertFalse(os.path.exists(pkg))
        self.assertFalse(os.path.exists(pkg + ".head"))    # en-têtes associés retirés aussi

    def test_entry_kind_classification(self):
        k = locoadmin._entry_kind
        self.assertEqual(k("wu", "46180721_x.cab", "windowsupdate/c/msdownload/update/others"), "win-update")
        self.assertEqual(k("wu", "mpam-fe.exe", "download.windowsupdate.com"), "win-defender")
        self.assertEqual(k("wu", "msedge.cab", "msedge.sf.dl.delivery.mp.microsoft.com"), "win-edge")
        self.assertEqual(k("apt", "InRelease", "debrep/dists/trixie"), "repo")
        self.assertEqual(k("apt", "firefox_1_amd64.deb", "deb.debian.org"), "package")
        self.assertEqual(k("rpm", "a-primary.xml.gz", "rocky/9/AppStream/x86_64/os/repodata"), "repo")
        self.assertEqual(k("rpm", "kernel-5.14.0-503.el9.x86_64.rpm", "rocky/9"), "package")
        self.assertEqual(k("flatpak", "x", ""), "flatpak")

    def test_cache_state_adds_kind(self):
        wu = os.path.join(self.root, "wucache")
        os.makedirs(wu)
        _nginx_file(wu, b"dl.ms.com/a/update.cab bytes=0-10", 20)
        with mock.patch.object(locoadmin, "_cache_dir", return_value=wu), \
             mock.patch.object(locoadmin, "_cache_kind", return_value="nginx"):
            state = locoadmin._cache_state("wu")
        self.assertTrue(state["present"])
        self.assertEqual(state["entries"][0]["kind"], "win-update")

    def test_cache_request_validates(self):
        with self.assertRaises(ValueError):
            locoadmin.cache_request("purge", "nope", everything=True)
        with self.assertRaises(ValueError):
            locoadmin.cache_request("purge", "wu", entry_id="not-hex")

    def test_an_object_missing_slices_is_seen_and_can_be_thrown_away(self):
        # Cause réelle des téléchargements cassés : le cache n'a que certaines tranches d'un gros fichier (le poste
        # n'en demande qu'une partie), et il repart chez Microsoft pour les autres avec une adresse signée périmée.
        wu = os.path.join(self.root, "wucache")
        os.makedirs(wu)
        _nginx_file(wu, b"wu/files/holes.cab bytes=0-1048575", 10)
        _nginx_file(wu, b"wu/files/holes.cab bytes=3145728-4194303", 10, "zz/zz")   # tranches 1 et 2 absentes
        _nginx_file(wu, b"wu/files/whole.cab bytes=0-1048575", 10, "11/22")
        _nginx_file(wu, b"wu/files/whole.cab bytes=1048576-2097151", 10, "33/44")
        objs = locoadmin._scan_nginx(wu)[2]
        holes = {o["name"]: o["holes"] for o in objs.values()}
        self.assertEqual(holes, {"holes.cab": 2, "whole.cab": 0})
        with mock.patch.object(locoadmin, "_cache_dir", return_value=wu), \
             mock.patch.object(locoadmin, "_cache_kind", return_value="nginx"):
            self.assertEqual(locoadmin._cache_state("wu")["incomplete"], 1)
            self.assertGreater(locoadmin.purge_cache("wu", incomplete=True), 0)
            after = locoadmin._scan_nginx(wu)[2]
        self.assertEqual([o["name"] for o in after.values()], ["whole.cab"])        # l'objet entier est gardé


class TestWuWorker(unittest.TestCase):
    """Fil « cache Windows Update » de l'agent root : objets complétés avant l'expiration de leur adresse signée,
    et refus du proxy publiés pour la page Windows Update."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="lr-wu-")
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))

    def write(self, name, text):
        path = os.path.join(self.root, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_new_lines_only_are_read_and_rotation_is_followed(self):
        path = self.write("log", "un\ndeux\n")
        lines, mark = locoadmin._tail_lines(path, {})
        self.assertEqual(lines, ["un", "deux"])
        with open(path, "a") as f:
            f.write("trois\n")
        lines, mark = locoadmin._tail_lines(path, mark)
        self.assertEqual(lines, ["trois"])                      # pas de relecture du début
        self.assertEqual(locoadmin._tail_lines(path, mark)[0], [])
        os.rename(path, path + ".1")                            # rotation : nouveau fichier, on repart du début
        self.write("log", "apres-rotation\n")
        lines, mark = locoadmin._tail_lines(path, mark)
        self.assertEqual(lines, ["apres-rotation"])
        open(path, "w").close()                                 # rotation « copytruncate » : vidé sur place
        with open(path, "a") as f:
            f.write("apres-troncature\n")
        self.assertEqual(locoadmin._tail_lines(path, mark)[0], ["apres-troncature"])

    def test_only_a_still_valid_signed_url_is_completed(self):
        now = 1800000000
        url = "/filestreamingservice/files/" + "a" * 8 + "-aaaa-aaaa-aaaa-" + "a" * 12
        self.assertEqual(locoadmin._wu_expiry("P1=%d&P2=x&P4=sig" % (now + 3600)), now + 3600)
        self.assertIsNone(locoadmin._wu_expiry("P2=x"))
        self.assertTrue(locoadmin.WU_SIGNED_RE.match(url))
        self.assertFalse(locoadmin.WU_SIGNED_RE.match("/windowsupdate/c/msdownload/x.cab"))

        def line(target, cache="MISS", status="206", host="tlu.dl.delivery.mp.microsoft.com"):
            return f'10.208.0.20 [29/Nov/2026:01:02:03 +0100] "GET {target} HTTP/1.1" {status} 1048576 {cache} "{host}"'

        valid, expired = "?P1=%d&P4=sig" % (now + 7200), "?P1=%d&P4=sig" % (now - 100)
        lines = [
            line(url + valid),                                   # à compléter : signature encore bonne
            line(url + valid, host="1d.tlu.dl.delivery.mp.microsoft.com"),   # même objet, dernière adresse vue
            line(url + expired),                                 # trop tard : Microsoft répondrait 403
            line(url + "2" + valid, cache="HIT"),                # déjà servi du cache : rien à aller chercher
            line("/c/msdownload/update/others/2026/x.cab"),      # pas une adresse signée
            line(url + "3" + valid, status="403"),
        ]
        wanted = locoadmin._wu_to_warm(lines, {}, now)
        self.assertEqual(list(wanted), [url])
        self.assertEqual(wanted[url][0], "1d.tlu.dl.delivery.mp.microsoft.com")
        self.assertEqual(wanted[url][1], url + valid)
        self.assertEqual(locoadmin._wu_to_warm(lines, {url: now - 60}, now), {})   # déjà complété tout à l'heure

    def test_the_whole_object_is_asked_to_the_local_cache(self):
        import http.server
        import threading
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen["path"], seen["host"] = self.path, self.headers.get("Host")
                body = b"x" * 4096
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        done = {}
        with mock.patch.object(locoadmin, "WU_LOCAL", "http://127.0.0.1:%d" % server.server_port):
            self.assertEqual(locoadmin._wu_warm("tlu.dl.delivery.mp.microsoft.com", "/files/a?P1=1", done), 4096)
        self.assertEqual(seen["path"], "/files/a?P1=1")
        self.assertEqual(seen["host"], "tlu.dl.delivery.mp.microsoft.com")   # le cache choisit sa destination là-dessus
        self.assertEqual(done["bytes"], 4096)

    def test_a_truncated_prefetch_is_an_error_not_a_success(self):
        """Lire jusqu'au bout ne prouve pas que l'objet est entier : annoncer plus que ce qu'on reçoit laisse un
        objet à trous, qui doit être repris plus tard au lieu d'être compté comme complété pendant sept jours."""
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "100000")      # annoncé
                self.end_headers()
                self.wfile.write(b"x" * 4096)                     # reçu

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.object(locoadmin, "WU_LOCAL", "http://127.0.0.1:%d" % server.server_port):
            with self.assertRaises(Exception):
                locoadmin._wu_warm("tlu.dl.delivery.mp.microsoft.com", "/files/a?P1=1", {})

    def test_a_purge_lets_the_thrown_away_objects_be_fetched_again(self):
        """Jeter les objets incomplets ne doit pas les laisser marqués « déjà complétés » pendant sept jours :
        sans ça, le fil de fond ne les reprendrait jamais en entier."""
        marker = os.path.join(self.root, "wu-reset")
        with mock.patch.object(locoadmin, "WU_RESET", marker):
            self.assertTrue(locoadmin.forget_warmed("wu", {"incomplete": True}))
            self.assertTrue(os.path.exists(marker))
            os.unlink(marker)
            self.assertTrue(locoadmin.forget_warmed("wu", {"all": True}))
            os.unlink(marker)
            # Un seul objet retiré, ou un autre cache : rien à oublier.
            self.assertFalse(locoadmin.forget_warmed("wu", {"id": "a" * 16}))
            self.assertFalse(locoadmin.forget_warmed("apt", {"all": True}))
            self.assertFalse(os.path.exists(marker))

    def test_proxy_refusals_are_grouped_by_device_and_domain(self):
        lines = [
            "1800000000.123      0 10.208.0.20 TCP_DENIED/403 3936 GET http://www.teamviewer.com/x - HIER_NONE/- text/html",
            "1800000001.456      0 10.208.0.20 TCP_DENIED/403 3936 CONNECT www.teamviewer.com:443 - HIER_NONE/- text/html",
            "1800000002.789      0 10.208.0.21 TCP_DENIED/403 3936 GET http://stats.google.com/y - HIER_NONE/- text/html",
            "1800000003.000    120 10.208.0.20 TCP_MISS/200 90210 GET http://download.windowsupdate.com/a.cab - FIRSTUP_PARENT/127.0.0.1 -",
        ]
        denied = {}
        locoadmin._wu_denials(lines, denied)
        self.assertEqual({(r["client"], r["host"], r["count"]) for r in denied.values()},
                         {("10.208.0.20", "www.teamviewer.com", 2), ("10.208.0.21", "stats.google.com", 1)})
        self.assertEqual(denied["10.208.0.20 www.teamviewer.com"]["at"], 1800000001)


FAKE = {"caches": {"wu": {"present": True, "bytes": 2048, "count": 3, "shown": 2, "scanned": "2026-10-28 20:00",
                          "entries": [{"id": "a" * 16, "name": "big.cab", "context": "dl.ms.com/a", "bytes": 2000, "parts": 2, "at": "2026-10-28 19:59"},
                                      {"id": "b" * 16, "name": "small.psf", "context": "dl.ms.com/a", "bytes": 48, "parts": 1, "at": "2026-10-28 19:58"}]}}}


@unittest.skipUnless(hasattr(appliance, "locoadmin"), "agent d'administration absent")
class TestCacheRoutes(unittest.TestCase):
    def setUp(self):
        self.b = Browser()
        self.b.login("admin", ADMIN_PW)

    def test_state_lists_entries_and_requests_scan(self):
        with mock.patch.object(appliance.locoadmin, "cache_index", return_value=FAKE), \
             mock.patch.object(appliance.locoadmin, "cache_request") as req:
            data = self.b.c.get("/cache/state?areas=wu&scan=1").get_json()
        self.assertIn("wu", data)
        self.assertTrue(data["wu"]["can_purge"])
        self.assertEqual(len(data["wu"]["entries"]), 2)
        self.assertEqual(data["wu"]["count"], 3)
        req.assert_called_with("scan", "wu", user="admin")

    def test_purge_one_and_all(self):
        with mock.patch.object(appliance.locoadmin, "cache_request") as req:
            r = self.b.post("/cache/purge", {"area": "wu", "id": "a" * 16}, page="/windows-update")
            self.assertEqual(r.status_code, 200)
            req.assert_called_with("purge", "wu", entry_id="a" * 16, everything=False, incomplete=False, user="admin")
            self.b.post("/cache/purge", {"area": "wu", "all": "1"}, page="/windows-update")
            self.assertTrue(req.call_args.kwargs["everything"])
            self.b.post("/cache/purge", {"area": "wu", "incomplete": "1"}, page="/windows-update")
            self.assertTrue(req.call_args.kwargs["incomplete"])

    def test_the_panel_carries_the_token_the_purge_needs(self):
        # La purge part de app.js avec le jeton écrit dans le panneau. Importée sans « with context », la macro
        # l'écrivait vide et le serveur refusait chaque purge (400) : voir tests/test_templates.py.
        page = "/windows-update"
        html = self.b.c.get(page).get_data(as_text=True)
        tokens = re.findall(r'data-cache="\w+" data-csrf="([^"]*)"', html)
        self.assertEqual(tokens, [self.b.token(page)])
        self.assertTrue(tokens[0])

    def test_a_purge_without_a_token_says_why(self):
        r = self.b.c.post("/cache/purge", data={"area": "wu", "all": "1"},
                          headers={"X-Requested-With": "fetch"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("CSRF", r.get_json()["error"])            # la page peut montrer la raison

    def test_unknown_area_rejected(self):
        r = self.b.post("/cache/purge", {"area": "nope", "all": "1"}, page="/windows-update")
        self.assertEqual(r.status_code, 400)
