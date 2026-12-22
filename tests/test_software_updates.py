"""Logiciels hors catalogue des postes Windows : relevés par winget sur le poste (identifiant, version), comparés par loco
à son index winget, montrés et cochables avec les mises à jour Windows, mis à jour par l'agent, blocables, et sans jamais
rejoindre le catalogue de loco."""
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import test_portal as fixture
from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from loco import fleet, winget
from loco.db import transaction

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Index winget : (identifiant, nom, versions publiées).
PACKAGES = [("7zip.7zip", "7-Zip", ("24.09", "26.06")), ("Notepad++.Notepad++", "Notepad++", ("8.9", "8.9.9.1")),
            ("VideoLAN.VLC", "VLC media player", ("3.0.21", "3.0.24")), ("Example.Tool", "Example Tool", ("1.0", "2.0")),
            ("Vendor.UpToDate", "À jour", ("5.0",)), ("Microsoft.AppInstaller", "App Installer", ("1.24", "1.28")),
            ("Microsoft.EdgeWebView2Runtime", "Microsoft Edge WebView2 Runtime", ("140.0", "157.0")),
            ("Devolutions.RemoteDesktopManager", "Remote Desktop Manager", ("2026.3.15.0", "2026.3.18.0")),
            # Le catalogue winget porte le numéro de l'installeur de Google, pas celui de l'application (26.x).
            ("Google.PlayGames", "Google Play Games", ("157.0.8089.0", "159.0.8140.0"))]
INSTALLED = [{"id": "7zip.7zip", "version": "25.01"}, {"id": "Notepad++.Notepad++", "version": "8.9"},
             {"id": "VideoLAN.VLC", "version": "3.0.21"}, {"id": "Example.Tool", "version": "1.0"},
             {"id": "Vendor.UpToDate", "version": "5.0"}, {"id": "Absent.FromIndex", "version": "1.0"},
             {"id": "Vendor.Unknown", "version": "Unknown"}, {"id": "bad id; rm", "version": "1.0"},
             {"id": "Microsoft.AppInstaller", "version": "1.24"}, {"id": "Microsoft.EdgeWebView2Runtime", "version": "140.0"},
             {"id": "Devolutions.RemoteDesktopManager", "version": "2026.3.15.0"}]


class SoftwareTest(FleetTest):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = os.path.join(tmp.name, "index.db")
        with sqlite3.connect(self.index) as conn:
            conn.executescript("CREATE TABLE ids (id TEXT); CREATE TABLE names (name TEXT); CREATE TABLE versions (version TEXT); "
                               "CREATE TABLE manifest (id INTEGER, name INTEGER, version INTEGER, moniker INTEGER, pathpart INTEGER, hash BLOB);")
            for i, (package, name, versions) in enumerate(PACKAGES, 1):
                conn.execute("INSERT INTO ids VALUES (?)", (package,))
                for version in versions:
                    n = conn.execute("INSERT INTO names VALUES (?)", (name,)).lastrowid
                    v = conn.execute("INSERT INTO versions VALUES (?)", (version,)).lastrowid
                    conn.execute("INSERT INTO manifest VALUES (?,?,?,0,0,NULL)", (i, n, v))
        for patch in (mock.patch.object(winget, "INDEX", self.index), mock.patch.object(winget, "refresh_later")):
            self.refresh = patch.start()
            self.addCleanup(patch.stop)
        with transaction() as conn:
            conn.execute("DELETE FROM update_blocks")
        self.addCleanup(self.forget_blocks)

    def forget_blocks(self):
        with transaction() as conn:
            conn.execute("DELETE FROM update_blocks")

    def machine(self, software=INSTALLED, note=None, updates=(), aside=None):
        agent = Agent(WINDOWS, "192.168.43.50")
        agent.enroll()
        inv = {"updates": list(updates), "apps": [], "reboot_required": False, "error": ""}
        if software is not None:
            inv["software"] = software
        if note:
            inv["software_note"] = note
        if aside is not None:
            inv["software_aside"] = aside
        agent.checkin(inv)
        return agent

    def commands(self, agent):
        return agent.checkin().get_json().get("commands") or []

    def page(self, agent):
        return self.admin.c.get(f"/fleet/{device(agent.uid)['id']}").get_data(as_text=True)

    def queue(self, uid, action, **form):
        dev = device(uid)
        return self.admin.post(f"/fleet/{dev['id']}/action", dict(form, action=action), page=f"/fleet/{dev['id']}")


class TestDetection(SoftwareTest):
    def test_only_newer_versions_of_the_index_are_kept(self):
        agent = self.machine()
        inv = fleet.inventory(device(agent.uid))
        # Remote Desktop Manager compris ; ni App Installer ni WebView2, que Windows et Edge tiennent à jour eux-mêmes.
        self.assertEqual([(s["id"], s["version"], s["latest"]) for s in inv["software"]],
                         [("7zip.7zip", "25.01", "26.06"), ("Example.Tool", "1.0", "2.0"),
                          ("Notepad++.Notepad++", "8.9", "8.9.9.1"),
                          ("Devolutions.RemoteDesktopManager", "2026.3.15.0", "2026.3.18.0"), ("VideoLAN.VLC", "3.0.21", "3.0.24")])
        self.assertEqual(inv["software"][0]["name"], "7-Zip")
        dev = device(agent.uid)
        self.assertEqual(dev["software_updates"], 5)
        self.assertEqual(dev["updates"], 0)                                    # le système, lui, est à jour
        with fixture.loco.app.test_request_context():
            color, reason = fleet.status(dev)
            self.assertTrue(fleet.needs_update(dev))
        self.assertEqual(color, "orange")
        self.assertIn("5 logiciels à mettre à jour", reason)

    def test_software_of_the_loco_catalog_keeps_its_own_way_and_nothing_joins_the_catalog(self):
        with transaction() as conn:
            conn.execute("INSERT INTO win_apps (slug, name, version, winget_id, status) VALUES ('example-tool', 'Example Tool', '2.0', 'Example.Tool', 'ready')")
        agent = self.machine()
        ids = [s["id"] for s in fleet.inventory(device(agent.uid))["software"]]
        self.assertNotIn("Example.Tool", ids)
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM win_apps").fetchone()[0], 1)

    def test_an_older_agent_or_no_winget_says_why(self):
        agent = self.machine(software=[], note="winget absent du poste (paquet App Installer de Microsoft)")
        self.assertEqual(device(agent.uid)["software_updates"], 0)
        self.assertIn("Logiciels hors catalogue : winget absent du poste", self.page(agent))
        old = self.machine(software=None)                                     # agent d'avant : rien à comparer
        self.assertEqual(device(old.uid)["software_updates"], 0)

    def test_without_an_index_nothing_is_guessed_and_it_is_fetched_in_the_background(self):
        os.unlink(self.index)
        agent = self.machine()
        self.assertEqual(device(agent.uid)["software_updates"], 0)
        self.refresh.assert_called()
        old = time.time() - winget.MAX_AGE - 10
        open(self.index, "wb").close()
        os.utime(self.index, (old, old))
        self.refresh.reset_mock()
        winget.upgrades(INSTALLED)
        self.refresh.assert_called_once()                                     # index trop ancien : renouvelé à part


class TestGoogleUpdater(SoftwareTest):
    """Google Play Games : winget-pkgs#418257 — le catalogue porte la version de l'installeur (159.x), l'application est
    en 26.x ; winget la croirait toujours en retard. L'agent (2.218.0 et plus) demande à Google Updater du poste, qui
    connaît son canal et sa cohorte : seule sa réponse compte (vu en vrai : « Public_Beta » sans mise à jour quand une
    autre cohorte avait déjà la suivante)."""

    def software(self, available):
        agent = self.machine(software=[{"id": "Google.PlayGames", "version": "26.11.281.2", "updater": "google", "available": available},
                                       {"id": "7zip.7zip", "version": "25.01"}])
        return fleet.inventory(device(agent.uid))["software"]

    def test_up_to_date_for_google_updater_means_up_to_date_whatever_the_index_says(self):
        self.assertEqual([s["id"] for s in self.software("")], ["7zip.7zip"])

    def test_an_update_offered_by_google_updater_is_shown_with_its_real_version(self):
        found = {s["id"]: s for s in self.software("26.11.949.1")}
        self.assertEqual((found["Google.PlayGames"]["version"], found["Google.PlayGames"]["latest"]), ("26.11.281.2", "26.11.949.1"))
        self.assertEqual(found["Google.PlayGames"]["name"], "Google Play Games")
        self.assertEqual(found["Google.PlayGames"]["via"], "google")

    def test_an_older_or_garbled_answer_is_not_an_update(self):
        self.assertEqual([s["id"] for s in self.software("26.10.1176.0")], ["7zip.7zip"])
        self.assertEqual([s["id"] for s in self.software("n/a")], ["7zip.7zip"])


class TestUpdating(SoftwareTest):
    def test_shown_and_checkable_with_the_windows_updates(self):
        agent = self.machine(updates=[{"id": "a1b2c3d4-0000-1111-2222-333344445555", "name": "Mise à jour cumulative",
                                       "version": "KB5032190", "security": True}])
        html = self.page(agent)
        self.assertIn("Système et logiciels", html)
        self.assertIn('name="only_software" value="7zip.7zip"', html)
        self.assertIn("25.01 → 26.06", html)
        self.assertIn('data-update-row="7zip.7zip"', html)
        dev_id = device(agent.uid)["id"]
        r = self.admin.post(f"/fleet/{dev_id}/action", {"action": "update", "scope": "selection", "only_software": "7zip.7zip"},
                            page=f"/fleet/{dev_id}")
        self.assertEqual(r.status_code, 302)
        cmd, = self.commands(agent)
        self.assertEqual(cmd["software"], ["7zip.7zip"])
        self.assertEqual(cmd["only"]["updates"], [])                          # seulement le logiciel coché
        self.assertNotIn("apps", cmd)

    def test_a_full_update_takes_every_software_but_the_blocked_ones(self):
        agent = self.machine()
        dev_id = device(agent.uid)["id"]
        self.admin.post("/fleet/blocks", {"family": "windows", "pattern": "VLC*", "reason": "version figée"}, page="/fleet/blocks")
        dev = device(agent.uid)
        self.assertEqual((dev["software_updates"], dev["blocked_updates"]), (4, 1))
        html = self.page(agent)
        self.assertNotIn('value="VideoLAN.VLC"', html)
        self.assertIn("version figée", html)
        self.admin.post(f"/fleet/{dev_id}/action", {"action": "update"}, page=f"/fleet/{dev_id}")
        cmd, = self.commands(agent)
        self.assertEqual(sorted(cmd["software"]), ["7zip.7zip", "Devolutions.RemoteDesktopManager", "Example.Tool", "Notepad++.Notepad++"])
        # Un blocage par identifiant winget vaut aussi.
        self.admin.post("/fleet/blocks", {"family": "windows", "pattern": "7zip.*"}, page="/fleet/blocks")
        self.assertEqual(device(agent.uid)["software_updates"], 3)

    def test_a_selection_is_limited_to_what_the_machine_announces(self):
        agent = self.machine()
        dev_id = device(agent.uid)["id"]
        r = self.admin.post(f"/fleet/{dev_id}/action", {"action": "update", "scope": "selection",
                                                        "only_software": ["Inconnu.Logiciel", "bad id; rm"]}, page=f"/fleet/{dev_id}")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.commands(agent), [])

    def test_the_result_refreshes_the_list(self):
        agent = self.machine()
        dev_id = device(agent.uid)["id"]
        self.admin.post(f"/fleet/{dev_id}/action", {"action": "update", "scope": "selection", "only_software": "7zip.7zip"},
                        page=f"/fleet/{dev_id}")
        cmd, = self.commands(agent)
        after = [dict(s, version="26.06") if s["id"] == "7zip.7zip" else s for s in INSTALLED]
        agent.result(cmd["id"], "success", "OK : 7zip.7zip",
                     inventory={"updates": [], "apps": [], "reboot_required": False, "error": "", "software": after})
        self.assertNotIn("7zip.7zip", [s["id"] for s in fleet.inventory(device(agent.uid))["software"]])
        self.assertEqual(device(agent.uid)["software_updates"], 4)

    def test_a_fallback_installer_is_attached_when_winget_cannot(self):
        # Repli à winget : pour un logiciel dont l'installeur du manifeste a été retiré (HWiNFO), loco joint au poste
        # l'adresse de l'installeur officiel courant et l'éditeur attendu ; l'agent le vérifie par signature avant de poser.
        agent = self.machine()
        dev_id = device(agent.uid)["id"]
        desc = {"REALiX.HWiNFO": {"url": "https://www.sac.sk/download/utildiag/hwi_860x.exe", "type": "inno",
                                  "args": "/SP- /VERYSILENT /SUPPRESSMSGBOXES /NORESTART", "signer": "REALiX", "version": "8.60"}}
        with mock.patch("loco.winget_fallback.descriptors", return_value=desc):
            self.admin.post(f"/fleet/{dev_id}/action", {"action": "update"}, page=f"/fleet/{dev_id}")
            cmd, = self.commands(agent)       # le repli est joint quand l'agent récupère la commande (_payload)
        self.assertEqual(cmd["software_fallback"]["REALiX.HWiNFO"]["signer"], "REALiX")
        self.assertTrue(cmd["software_fallback"]["REALiX.HWiNFO"]["url"].endswith("hwi_860x.exe"))


class WingetFallbackTest(unittest.TestCase):
    """Repli à winget : l'installeur officiel de l'éditeur, résolu depuis une source ouverte (sans navigateur ni service
    tiers), confié au poste pour les logiciels que winget ne sait pas (ou plus) mettre à jour."""

    def test_resolves_hwinfo_from_the_official_feed_and_mirror(self):
        from loco import winget_fallback
        feed = ("<rss><channel>"
                "<item><title>HWiNFO v8.60 released</title></item>"
                "<item><title>HWiNFO v8.61-6125 Beta released</title></item>"
                "<item><title>HWiNFO for DOS v6.2.7 released</title></item>"
                "</channel></rss>")
        with mock.patch("loco.winget_fallback._get", return_value=feed), \
             mock.patch("loco.winget_fallback._head_ok", return_value=True):
            winget_fallback._CACHE.clear()
            d = winget_fallback.descriptor("REALiX.HWiNFO")
        self.assertEqual(d["version"], "8.60")                        # la bêta 8.61 est ignorée
        self.assertEqual(d["url"], "https://www.sac.sk/download/utildiag/hwi_860x.exe")
        self.assertEqual((d["signer"], d["type"]), ("REALiX", "inno"))

    def test_no_descriptor_when_the_official_mirror_lacks_the_file(self):
        from loco import winget_fallback
        with mock.patch("loco.winget_fallback._get", return_value="<item><title>HWiNFO v8.60 released</title></item>"), \
             mock.patch("loco.winget_fallback._head_ok", return_value=False):
            winget_fallback._CACHE.clear()
            self.assertIsNone(winget_fallback.descriptor("REALiX.HWiNFO"))

    def test_software_without_a_known_fallback_has_none(self):
        from loco import winget_fallback
        self.assertIsNone(winget_fallback.descriptor("7zip.7zip"))


class TestWindowsAgentSource(unittest.TestCase):
    """L'agent Windows : winget pris dans App Installer avec ses bibliothèques VCLibs (compte SYSTEM), relevé par
    « winget export » (JSON, non localisé, identifiants entiers), mise à jour une à une, identifiants vérifiés."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "windows", "client", "LocoClient.cs"), encoding="utf-8") as f:
            cls.src = f.read()

    def test_winget_runs_under_system_with_its_libraries(self):
        self.assertIn('"Microsoft.DesktopAppInstaller_*_" + arch + "__8wekyb3d8bbwe"', self.src)
        self.assertIn('"Microsoft.VCLibs.140.00.UWPDesktop_*_" + arch + "__8wekyb3d8bbwe"', self.src)
        self.assertIn('psi.EnvironmentVariables["PATH"] = pathPrefix', self.src)

    def test_inventory_and_upgrade_commands(self):
        self.assertIn('"export -o \\"" + file + "\\" --include-versions --source winget', self.src)
        self.assertIn('"upgrade --id \\"" + pid + "\\" --exact --source winget --silent --accept-package-agreements', self.src)
        self.assertIn('new Regex(@"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}$")', self.src)
        self.assertIn("result == 0x8A15002B", self.src)
        self.assertIn("if (!selection && !yielded && !InstallCatalogApps(", self.src)

    def test_what_winget_cannot_update_is_set_aside_until_its_version_changes(self):
        self.assertIn("result == 0x8A150014 || result == 0x8A15002B", self.src)
        self.assertIn('RunWingetUpgrade(winget, arguments + " --locale en-US"', self.src)     # installeur anglais sur un Windows français
        self.assertIn('Path.Combine(Root, "winget-skip.json")', self.src)
        self.assertIn("if (!lastExport.TryGetValue(pid, out now) || now != skip[pid].Version) skip.Remove(pid);", self.src)
        # La raison part au serveur avec la version : la fiche du poste le dit au lieu de le faire disparaître.
        self.assertIn('{ "version", kv.Value.Version }, { "reason", kv.Value.Reason }', self.src)
        self.assertIn('inv["software_aside"] = aside;', self.src)

    def test_a_software_failure_is_reported_and_remains_eligible_for_retry(self):
        self.assertIn('if (action == "update" && !yielded && !UpgradeSoftware(software, softwareFallback as Dictionary<string, object>, lines, progress, markPkg)) ok = false;', self.src)
        self.assertIn('if (!DirectInstall(pid, (Dictionary<string, object>)descObj, lines, markPkg)) ok = false;', self.src)
        self.assertIn('string reason = WingetMessage(output, code) + DownloadHint(code, output) + LockedFileHint(code);', self.src)
        self.assertIn('lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : " + reason', self.src)
        self.assertIn("static string InstallDir(string wingetId, string winget, string libraries)", self.src)
        self.assertIn("static int CloseApp(string dir)", self.src)
        self.assertIn("QueryFullProcessImageName", self.src)
        self.assertIn("int closed = CloseApp(InstallDir(pid, winget, libraries));", self.src)
        # Installé « pour tout le monde » (ALLUSERS) : winget refuse (1603) ; réessai en passant ALLUSERS=1 à l'installeur.
        self.assertIn('arguments + " --custom ALLUSERS=1"', self.src)

    def test_a_software_that_fails_the_same_way_three_times_is_set_aside(self):
        # Rester éligible, oui ; repasser une demi-heure dessus à chaque mise à jour du poste, non.
        self.assertIn('Path.Combine(Root, "winget-fails.json")', self.src)
        self.assertIn("if (!Elsewhere(code) && RememberFailure(pid, code) >= 3)", self.src)
        self.assertIn("return DownloadRefused(code) || FileLocked(code);", self.src)
        self.assertIn("ForgetFailure(pid);", self.src)                       # réussite : le compteur repart de zéro
        # Windows Installer occupé : ce n'est pas la faute du logiciel, cet échec-là ne compte pas.
        self.assertIn('string key = (seen ?? "") + "|" + unchecked((uint)code).ToString("X8");', self.src)

    def test_the_msi_lock_stops_the_series_instead_of_a_cascade_of_1618(self):
        """Relevé sur un vrai parc : un msiexec étranger gardait le verrou et les douze logiciels suivants
        échouaient l'un après l'autre en « MSI 1618 ». La série s'arrête maintenant une seule fois, en nommant
        ce qui tient le verrou, et les logiciels non essayés ne sont pas comptés en échec."""
        self.assertIn("static void MsiStopsSeries(int done, List<string> lines)", self.src)
        self.assertIn("else if (MsiBusy(code, output))", self.src)
        self.assertIn("MsiStopsSeries(rank - 1, lines);", self.src)
        self.assertIn("string holders = MsiHolders();", self.src)

    def test_a_recent_installation_is_waited_for_and_only_a_stuck_one_is_stopped(self):
        """L'arrêt immédiat (2.214.1) a cassé Windows Installer chez un collègue : juste après la mise à jour de RealVNC
        Server, loco a tué « msiexec /qb /x … depuis 0 min » (la désinstallation de l'ancienne version, lancée par
        l'installeur lui-même), et toute installation MSI a ensuite échoué en 1601 jusqu'au redémarrage. Comme Intune,
        ConfigMgr ou Winget-AutoUpdate, une installation récente est attendue ; seule une installation figée depuis
        MsiStaleMinutes (pc-shanouhar : 19 h) est arrêtée, avec son arbre — jamais la mise à jour de l'agent loco."""
        self.assertIn("static bool ReleaseInstaller(List<string> lines, int waitSeconds = MsiWaitSeconds, Action waiting = null)", self.src)
        self.assertIn("const int MsiStaleMinutes = 30;", self.src)
        self.assertIn("if (open.Any(p => p.Ours || p.Minutes < MsiStaleMinutes)) return true;", self.src)
        self.assertIn("if (InstallerWorking(open)) return false;   // une installation récente travaille encore : jamais arrêtée", self.src)
        self.assertIn("if (!InstallerWorking(open)) break;", self.src)        # ce qui reste figé est traité sans attendre
        # Verrou pris sans msiexec visible : son âge est observé, pas deviné.
        self.assertIn("static DateTime lockWithoutProcessSince = DateTime.MinValue;", self.src)
        self.assertIn("foreach (var one in open.Where(p => !p.Ours))", self.src)
        self.assertIn("KillProcessTree(one.Pid);", self.src)
        self.assertIn('"/PID " + pid + " /T /F"', self.src)
        self.assertIn('one.Ours = line.IndexOf("loco-client", StringComparison.OrdinalIgnoreCase) >= 0', self.src)
        self.assertIn('new ServiceController("msiserver")', self.src)
        self.assertIn("if (serviceSide) StopInstallerService(lines);", self.src)
        self.assertNotIn("installation en cours, arrêtée pour laisser passer loco", self.src)
        # Une action personnalisée lancée par le service lui-même (cmd.exe d'une action figée, vu en essai réel) tient
        # l'installation ouverte même client arrêté et verrou libre : elle compte, et suit la même règle d'âge.
        self.assertIn("static List<int> InstallerServicePids()", self.src)
        self.assertIn('"SELECT ProcessId, Name, CommandLine, CreationDate FROM Win32_Process WHERE ParentProcessId = " + service', self.src)
        self.assertIn("var one = new MsiProcess { Name = name, Server = true };", self.src)

    def test_a_dead_windows_installer_service_is_told_and_retried_after_a_reboot(self):
        """1601 (service Windows Installer inaccessible) : le rapport dit de redémarrer, et l'agent réessaie sa mise à
        jour après un redémarrage au lieu d'attendre une nouvelle version de loco (ses trois essais étaient épuisés)."""
        self.assertIn("result == 1601 ?", self.src)
        self.assertIn("redémarrez le poste, l'agent réessaie ensuite tout seul", self.src)
        self.assertIn("if (tries > 0 && lastTry > 0 && BootTime() > lastTry) tries = 0;", self.src)

    def test_a_windows_update_breakdown_is_readable_and_retried(self):
        """« Exception de HRESULT : 0x80072EFE » ne dit rien à personne : code lisible, cause et remède, et deux
        reprises quand la liaison casse (proxy qui vient d'être posé, cache qui redémarre)."""
        self.assertIn("static bool UpdateLinkDown(int hresult)", self.src)
        self.assertIn("static readonly int[] UpdateRetryWaits = { 3000, 15000 };", self.src)
        self.assertIn("if (attempt >= UpdateRetryWaits.Length || !UpdateLinkDown(e.HResult)) throw;", self.src)
        self.assertIn("static string UpdateFailure(Exception e)", self.src)
        self.assertIn("static string LinkHint()", self.src)
        self.assertEqual(self.src.count("lines.Add(UpdateFailure(e));"), 2)   # mise à jour ET passage de version
        self.assertNotIn('"Windows Update: ") + e.Message', self.src)

    def test_a_software_whose_installer_technology_changed_is_really_reinstalled(self):
        """0x8A15008E (Audacity) : winget refuse la mise à niveau. loco désinstalle puis réinstalle — l'installeur
        est téléchargé AVANT, pour ne jamais désinstaller un logiciel qu'on ne saurait pas reposer."""
        self.assertIn("static bool Reinstall(string pid, string winget, string libraries, List<string> lines,", self.src)
        self.assertIn('"download --id ', self.src)
        self.assertIn("rien n'a été désinstallé", self.src)
        self.assertIn('"uninstall --id ', self.src)
        self.assertIn("install --manifest", self.src)                         # posé depuis ce qui est déjà téléchargé
        self.assertIn("if (!RepairAlreadyTried(pid))", self.src)              # une fois par version, pas en boucle
        self.assertIn('Path.Combine(Root, "winget-repair.json")', self.src)
        self.assertIn("try { File.Delete(WingetRepairPath); } catch (Exception) { }", self.src)

    def test_nothing_stays_uninstalled_after_an_interrupted_repair(self):
        """Le poste peut s'arrêter entre la désinstallation et l'installation (déjà vu sur un vrai poste avec le MSI
        de l'agent) : le logiciel est alors reposé à la mise à jour suivante, trois fois au plus."""
        self.assertIn('Path.Combine(Root, "winget-missing.json")', self.src)
        self.assertIn('SetMissing(pid, "0");', self.src)
        self.assertIn("ClearMissing(pid);", self.src)
        self.assertIn("static void RestoreMissing(string winget, string libraries, List<string> lines,", self.src)
        self.assertIn("RestoreMissing(winget, libraries, lines, markPkg);", self.src)
        self.assertIn("if (!int.TryParse(missing[pid], out tries) || tries >= 3) continue;", self.src)

    def test_an_installer_that_asks_for_a_confirmation_is_retried_in_the_open_session(self):
        """1602/1601 (Microsoft VSTOR) : « annulé » parce qu'aucune fenêtre ne peut s'afficher en session 0. Rejoué
        dans la session console active ; sans personne de connecté, repris plus tard sans être mis de côté."""
        self.assertIn('|| InteractiveInstaller.IsMatch(output ?? "")', self.src)
        self.assertIn("if (!retriedInSession)", self.src)
        self.assertIn("son installeur demande une confirmation : repris quand un utilisateur sera connecté", self.src)
        self.assertIn("l'installeur demande une confirmation, même dans la session ouverte", self.src)

    def test_a_file_still_in_use_does_not_set_the_software_aside(self):
        """0x80070020 (TeraTerm) : un fichier du logiciel est tenu par un autre processus. Ce n'est pas le logiciel
        qui est en faute : il reste proposé, avec le remède."""
        self.assertIn("static bool FileLocked(int code)", self.src)
        self.assertIn("return r == 0x80070020 || r == 0x80070021;", self.src)
        self.assertIn("static string LockedFileHint(int code)", self.src)

    def test_an_installation_left_open_in_windows_installer_is_closed(self):
        """Vu en vrai sur pc-shanouhar : loco arrête winget au bout de 30 min, mais l'installation d'Epic Online
        Services reste ouverte DANS le service Windows Installer (serveur d'actions « msiexec -Embedding » figé) ;
        toutes les installations suivantes, mise à jour de l'agent comprise, échouent en 1618 pendant 19 h alors que
        le verrou « _MSIExecute » paraît libre."""
        self.assertIn('one.Server = line.IndexOf("-Embedding", StringComparison.OrdinalIgnoreCase) >= 0;', self.src)
        # 1) Après l'arrêt d'un installeur : ce qu'il a laissé ouvert dans le service est refermé.
        self.assertIn("bool orphan = stallSeconds > 0 && EndOrphanInstallation(started, closed);", self.src)
        self.assertIn("p.Started >= started.AddSeconds(-5)", self.src)
        self.assertIn("return stalled || orphan ? InstallerStalled : -1;", self.src)   # rejoué dans la session ouverte
        # 2) Verrou libre mais installation restée ouverte : elle compte comme « occupé ».
        self.assertIn("return MsiLockHeld() || open.Any(p => p.Server && !p.Ours);", self.src)
        self.assertIn("if (!ReleaseInstaller(lines)) break;", self.src)

    def test_the_agent_update_is_not_beaten_by_a_busy_windows_installer(self):
        """Le MSI de l'agent refusé en 1618 comptait un essai, faisait attendre une heure, et l'agent abandonnait
        au troisième ; le rapport disait « msiexec n'a rien écrit »."""
        self.assertIn("bool lastWasBusy = tries > 0 && LastAgentMsiResult() == 1618;", self.src)
        self.assertIn("if (lastWasBusy) tries--;", self.src)
        self.assertIn("const int SelfUpdateBusyMinutes = 2;", self.src)
        self.assertIn("bool free = ReleaseInstaller(released, 0);", self.src)    # pas d'attente pendant le contact
        self.assertIn("MainEngineThread is returning", self.src)
        self.assertIn('"Windows Installer est occupé par une autre installation (1618)"', self.src)

    def test_the_agent_update_comes_before_the_rest_of_a_series(self):
        """Comme Winget-AutoUpdate (qui se met à jour avant toute application) et Tactical RMM (qui traite sa propre
        mise à jour à part) : une nouvelle version de loco vue pendant une série d'installations passe avant la suite.
        Cas remonté (2026-12-01) : un agent 2.214.0 restait sur « installation de Microsoft.VSTOR · logiciel 4/7 »
        avec « Mise à jour de l'agent · au prochain contact » à côté."""
        self.assertIn("NoteOffer(Post(Str(conf, \"server\"), \"/agent/api/result\", report, Str(conf, \"token\")));", self.src)
        self.assertIn("NoteOffer(answer);", self.src)
        # Un point d'arrêt avant chaque mise à jour Windows, chaque logiciel du catalogue et chaque logiciel winget.
        self.assertEqual(self.src.count("if (YieldToAgentUpdate(lines)) return ok;"), 2)
        self.assertIn("if (YieldToAgentUpdate(lines)) break;", self.src)
        self.assertIn("if (YieldToAgentUpdate(lines)) { YieldReport(conf, id, lines);", self.src)      # avant une nouvelle version de Windows
        self.assertIn('Report(conf, id, "deferred", string.Join("\\n", lines), null, null);', self.src)
        self.assertIn("RemoteControl.Checkin.Set();", self.src)           # contact tout de suite : il apporte le MSI
        # Jamais en boucle : une action ne cède sa place qu'une fois, et seulement si l'essai peut partir maintenant.
        self.assertIn("yieldedCommands.Contains(yieldingCommand)", self.src)
        self.assertIn("|| !SelfUpdateReady(wanted, out tries))", self.src)

    def test_a_running_agent_msi_is_not_reported_as_a_failure(self):
        """« msiexec n'a rien écrit » partait au serveur pendant que le MSI de l'agent tournait encore (journal sans
        résultat, ou tenu ouvert par msiexec) : le serveur cessait alors d'attendre le nouvel agent."""
        self.assertIn("if (SelfUpdateRunning(wanted)) return \"\";", self.src)
        self.assertIn('string name = "loco-client-" + wanted + ".msi";', self.src)
        self.assertIn("FileShare.ReadWrite | FileShare.Delete", self.src)
        self.assertNotIn('File.ReadAllLines(Path.Combine(Root, "update.log"))', self.src)

    def test_a_dropped_windows_update_link_is_diagnosed(self):
        """0x80072EFE « malgré Internet » : un navigateur sort quand Windows Update (SYSTEM, proxy WinHTTP, certificats
        épinglés) ne le peut pas. Comme les outils de dépannage de Microsoft, l'agent teste le chemin et nomme la panne."""
        for probe in ('"fe2cr.update.microsoft.com", "fe3cr.delivery.mp.microsoft.com", "slscr.update.microsoft.com"',
                      '"HEAD / HTTP/1.1\\r\\nHost: "',                 # une vraie requête après la négociation TLS
                      "coupée juste après la négociation TLS, sans réponse",
                      'GetValue("WinHttpSettings")',                       # proxy lu sans dépendre de la langue de netsh
                      '"CONNECT " + host + ":443 HTTP/1.1',
                      'issuer.IndexOf("Microsoft", StringComparison.OrdinalIgnoreCase) < 0',   # inspection TLS
                      "un équipement du réseau inspecte le HTTPS",
                      "le DNS du poste envoie ",
                      "return found != \"\" && redirect != \"\" ? redirect : found;",   # loco relaie par SNI : DNS en cause seulement si ça échoue
                      'if (cmd == "wu-diagnose")',                     # diagnostic à la demande, sans rien changer
                      "if (direct == \"\" && locoProxy && !heal)",
                      "un pare-feu bloque la sortie HTTPS du poste",
                      "string found = WuDiagnose();"):
            self.assertIn(probe, self.src)
        self.assertIn("TotalMinutes < 10) return wuDiagnosis;", self.src)    # un diagnostic au plus toutes les 10 min
        # Codes relevés en vrai derrière un proxy qui refuse (0x80244017), ou attendus d'un filtre, d'une inspection TLS.
        for code in ("0x80244017", "0x80244018", "0x8024401B", "0x80072EFD", "0x80072F8F", "0x80072F7D"):
            self.assertIn("case " + code + ":", self.src)
        # Inspection TLS : Windows Update rend 0x800B0109 (racine non approuvée, mesuré), diagnostiqué sans reprise.
        self.assertIn("case 0x800B0109:", self.src)
        self.assertIn("if (!UpdateLinkDown(e.HResult) && !UpdateTrustBroken(e.HResult)) throw;", self.src)
        self.assertIn('"certificat de la source des mises à jour refusé"', self.src)

    def test_loco_proxy_breaking_windows_update_is_set_aside(self):
        """Le proxy de loco qui coupe Windows Update alors que le direct passe (mode « Windows Update seulement » de la
        2.212.0) : Windows Update passe en direct 24 h, la recherche est relancée ; un proxy d'entreprise n'est jamais
        touché, mais celui de loco est reconnu même sans son marqueur."""
        self.assertIn("if (direct == \"\" && locoProxy)", self.src)
        self.assertIn("const int WuProxyBypassHours = 24;", self.src)
        self.assertIn("if (v is Dictionary<string, object> && WuProxyBypassed())", self.src)
        self.assertIn("if (!wuWentDirect) throw;", self.src)
        self.assertIn("if (!File.Exists(WuProxyMarker) && !IsLocoProxy(WinHttpProxy())) return;", self.src)
        self.assertIn('if (bypass != "") inv["warning"] = bypass;', self.src)      # dit sur la fiche, jamais en silence

    def test_restart_from_loco_is_immediate(self):
        """« Redémarrer » dans loco : tout de suite, plus d'une minute d'attente (Windows /t 0, Linux « now »).
        /f garde ce que faisait déjà le délai d'une minute : les applications ouvertes ne bloquent pas."""
        self.assertIn('"/r /f /t 0 /d p:4:1 /c', self.src)
        self.assertIn('RestartNow(Lang.T("redémarrage demandé"', self.src)
        with open(os.path.join(ROOT, "portal", "agents", "loco-client.py"), encoding="utf-8") as f:
            linux = f.read()
        self.assertIn('["shutdown", "-r", "now", t("loco : redémarrage demandé"', linux)

    def test_an_installer_that_needs_someone_stays_aside_across_agent_versions(self):
        """La 2.213.0 oubliait toutes les mises de côté : Epic, qui exige quelqu'un devant l'écran, a été relancé
        et a rebloqué Windows Installer. Les mises de côté qui tiennent à l'installeur survivent maintenant."""
        self.assertIn("internal bool Keep;", self.src)
        self.assertIn("var kept = skip.Where(kv => kv.Value.Keep)", self.src)
        self.assertEqual(self.src.count("lines, markPkg, true);"), 2)

    def test_the_windows_agent_tells_loco_when_the_machine_is_back(self):
        """Comme l'agent Linux : l'instant de démarrage part à chaque contact, et le premier contact suit de près le
        démarrage du service (essais toutes les 5 s tant que le réseau n'est pas prêt)."""
        self.assertIn('{ "boot", BootTime() } };', self.src)
        self.assertIn("- GetTickCount64() / 1000.0);", self.src)
        self.assertIn("int delay = 3000;", self.src)
        self.assertIn("delay = !reached && (DateTime.UtcNow - started).TotalMinutes < 3 ? 5000 : Agent.Interval * 1000;", self.src)

    def test_a_download_the_proxy_refused_does_not_set_the_software_aside(self):
        """Mesuré en labo : derrière un proxy limité à Windows Update, winget ne télécharge plus rien
        (0x80072F19, 0x80190193). Trois refus de suite retiraient alors le logiciel de la liste jusqu'au
        changement de sa version — un réglage de proxy faisait disparaître des logiciels pour de bon."""
        for code in ("0x80190193", "0x80072EFF", "0x80072F19", "0x80072EFE", "0x80072EE2", "0x80072EE7"):
            self.assertIn("case " + code + ":", self.src)
        self.assertIn("static bool DownloadRefused(int code)", self.src)
        self.assertIn("WingetMessage(output, code) + DownloadHint(code, output)", self.src)     # dire quoi vérifier
        self.assertIn("if (!DownloadRefused(code)) return \"\";", self.src)
        self.assertIn("bool locoProxy = File.Exists(WuProxyMarker);", self.src)        # proxy posé par loco : le nommer
        # Et ce qui a été mis de côté par une panne corrigée depuis retrouve sa chance.
        self.assertIn("internal static void ForgetWingetMemory()", self.src)
        self.assertIn("Agent.ForgetWingetMemory();", self.src)
        self.assertIn('Path.Combine(Root, "winget-memory")', self.src)

    def test_a_download_failure_names_the_server_and_blames_the_proxy_only_when_it_is_at_fault(self):
        """Vu chez un collègue (2026-12-02) : le DNS de son réseau ne répondait pas pour le site d'un VPN, winget rendait
        0x80072EE7 (nom introuvable) et loco disait de régler le proxy sur « Tout le trafic »… déjà en place ; le journal
        du proxy n'avait même pas vu passer la demande. Le message nomme désormais le serveur, vérifie le nom depuis le
        poste, et n'accuse le proxy que s'il ne relaie que Windows Update."""
        self.assertIn("static string DownloadHost(string output)", self.src)
        self.assertIn("var pending = Dns.BeginGetHostAddresses(host, null, null);", self.src)
        self.assertIn("if (!pending.AsyncWaitHandle.WaitOne(15000)) return false;", self.src)   # borné
        self.assertIn("if (unchecked((uint)code) == 0x80072EE7)", self.src)
        self.assertIn("son DNS ne résout pas ce nom (site filtré par le réseau, ou DNS en panne)", self.src)
        self.assertIn('if (locoProxy && (wuProxyMode == "wu" || wuProxyMode == ""))', self.src)
        # Le mode vient du serveur, lu avant les actions du contact.
        self.assertIn('wuProxyMode = d == null ? "off" : Str(d, "mode");', self.src)
        self.assertIn("RememberProxyMode(answer);       // avant les actions", self.src)

    def test_a_failed_download_does_not_close_the_software(self):
        """Même cas : le téléchargement échouait, et loco fermait quand même le logiciel ouvert pour réessayer —
        le VPN de l'utilisateur, coupé à chaque mise à jour pour un fichier que le réseau bloquait de toute façon."""
        self.assertIn("bool notDownloaded = DownloadRefused(code);", self.src)
        self.assertEqual(self.src.count("if (!notDownloaded && !MsiBusy(code, output)"), 2)      # ni ALLUSERS=1, ni fermeture
        close = self.src.index("int closed = CloseApp(InstallDir(pid, winget, libraries));")
        self.assertGreater(close, self.src.index("bool notDownloaded = DownloadRefused(code);"))

    def test_the_winhttp_proxy_is_read_from_the_registry_at_each_contact(self):
        """netsh lancé à chaque contact remplissait le journal Système de Windows 11 (Configuration-Change-Monitor)."""
        self.assertNotIn('RunCapture("netsh", "winhttp show proxy"', self.src)
        self.assertIn("if (!(marker == desired && string.Equals(WinHttpProxy(), target, StringComparison.OrdinalIgnoreCase)))", self.src)

    def test_windows_update_follows_loco_through_the_machine_pac(self):
        """Vu chez un collègue (Windows 11 25H2) : Windows Update cherchait ses services (SLS) en direct, sans le proxy
        WinHTTP, et le pare-feu le coupait (0x80072EFE). Seul le réglage « machine » du proxy automatique est lu par ce
        chemin (celui du compte SYSTEM ne suffit pas : essayé) ; l'agent y pose le PAC de loco."""
        self.assertIn('ApplyWuPac(Str(d, "pac"));', self.src)
        self.assertIn('"winhttp set advproxy setting-scope=machine settings-file=', self.src)
        self.assertIn('new Regex(@"^http://[A-Za-z0-9.\\-\\[\\]:]{1,255}/agent/wu\\.pac$")', self.src)   # rien d'autre dans le JSON
        self.assertIn("if (mine == url && MachinePac() == url && machineWide) { wuPacNote = \"\"; return; }", self.src)   # lu dans le registre
        # Réglage déjà posé par quelqu'un d'autre, ou compte avec son propre proxy : loco n'y touche pas, et le dit.
        self.assertIn('if (mine == "" && (MachineValue(InetConnections, "DefaultConnectionSettings") != null || policy != null))', self.src)
        self.assertIn("string owner = UserWithOwnProxy();", self.src)
        self.assertIn("string pac = wuPacNote;", self.src)
        # Retrait : seulement ce que loco a posé (marqueur), et avec le proxy WinHTTP.
        self.assertIn("if (!File.Exists(WuPacMarker)) return;", self.src)
        self.assertIn('k.DeleteValue("ProxySettingsPerUser", false);', self.src)
        clear = self.src.index("static void ClearWuProxy(string reason)")
        self.assertIn("ClearWuPac(reason);", self.src[clear:clear + 200])

    def test_a_laptop_away_from_loco_updates_from_microsoft_at_once(self):
        """Poste en déplacement : dès le premier contact manqué, si le proxy de loco ne répond pas, proxy et PAC sont
        retirés et Windows Update repart en direct (vérifié en labo : retrait au premier contact, recherche directe OK,
        tout reposé au retour). Un changement de réseau provoque un contact tout de suite."""
        self.assertIn("else if (unreachable == 1 && !WuProxyReachable())", self.src)
        self.assertIn("return connect.Wait(3000) && client.Connected;", self.src)
        self.assertIn("NetworkChange.NetworkAddressChanged += (sender, e) => RemoteControl.Checkin.Set();", self.src)

    def test_hopeless_winget_codes_are_not_retried_for_ever(self):
        self.assertIn("if (result == 0x8A15008E)", self.src)                  # technologie d'installation différente
        self.assertIn('new Regex(@"exit code:?\\s*(?:1602|1601)\\b"', self.src)   # installeur qui attend quelqu'un
        self.assertIn("if (InteractiveInstaller.IsMatch(output ?? \"\"))", self.src)
        # Source winget abîmée (0x8A15000F) : réinitialisée puis relevé refait, sinon loco croit le poste sans logiciel.
        self.assertIn("if (unchecked((uint)code) == 0x8A15000F)", self.src)
        self.assertIn('RunCapture(winget, "source reset --force --disable-interactivity", 180, out reset, libraries);', self.src)

    def test_an_installer_is_killed_with_its_children_and_waits_for_windows_installer(self):
        # Cause des cascades « MSI 1618 » : Process.Kill() laissait un msiexec vivant, qui gardait le verrou.
        self.assertIn("static extern IntPtr CreateJobObject(IntPtr attributes, string name);", self.src)
        self.assertIn("AssignProcessToJobObject(job, p.Handle)", self.src)
        self.assertIn("TerminateJobObject(job, 1)", self.src)
        self.assertIn('"/PID " + p.Id + " /T /F"', self.src)                 # repli si le job est refusé
        self.assertIn("group.KillTree(p);", self.src)
        self.assertIn(r'const string MsiMutex = @"Global\_MSIExecute";', self.src)
        # Le test du verrou se fait sur un fil à part : s'il n'arrivait pas à le rendre, sa fin le libère.
        self.assertIn("return probe.Join(5000) && busy;", self.src)
        self.assertIn("static bool ReleaseInstaller(List<string> lines, int waitSeconds = MsiWaitSeconds, Action waiting = null)", self.src)   # avant chaque logiciel
        self.assertIn("if (!ReleaseInstaller(lines))", self.src)
        self.assertIn("string holders = MsiHolders();", self.src)            # qui tient le verrou, dans le rapport
        self.assertIn("MsiBusyOutput", self.src)                             # 1618 rendu par l'installeur, non par winget
        # Garde-fous : on ne ferme que sous un dossier d'application précis (jamais une racine partagée), ni soi-même.
        self.assertIn("static bool SafeAppDir(string d)", self.src)
        self.assertIn("if (proc.Id == self) continue;", self.src)

    def test_an_installer_waiting_for_a_window_is_stopped_then_retried_in_the_session(self):
        """Vécu sur un vrai poste : la désinstallation d'Epic Online Services ouvre une page d'interface que
        personne ne peut fermer en session 0. Elle reste plantée, tient le verrou de Windows Installer et bloque
        tout le reste du poste, y compris la mise à jour de l'agent."""
        self.assertIn("const int InstallerStalled = -2;", self.src)
        self.assertIn("const int InstallerStallSeconds = 600;", self.src)
        # Deux conditions, pas une : une grosse installation silencieuse travaille toujours et ne doit pas être tuée.
        self.assertIn("long now = group.Activity();", self.src)
        self.assertIn("if (now < 0) continue;", self.src)
        self.assertIn("if (now != activity || Interlocked.Read(ref lastLine[0]) > quietSince.Ticks)", self.src)
        self.assertIn("QueryInformationJobObject", self.src)
        self.assertIn("const int JobObjectBasicAndIoAccountingInformation = 8;", self.src)
        # Puis rejoué là où la fenêtre existe vraiment, et mis de côté s'il reste bloqué même là.
        self.assertIn("bool needsDesktop = code == InstallerStalled, retriedInSession = false;", self.src)
        self.assertIn("else if (code == InstallerStalled && retriedInSession)", self.src)
        self.assertIn("RunCapture(winget, arguments, InstallerTimeout, out output, libraries, InstallerStallSeconds)", self.src)

    def test_the_agent_does_not_reinstall_itself_in_a_loop_when_the_binary_is_blocked(self):
        """Vécu : un antivirus a pris le binaire 2.212.0 pour un virus, le service refusait de démarrer et le MSI
        se réinstallait toutes les trente secondes. Le compte des essais était en mémoire, et l'installation
        redémarre le service : il repartait de zéro à chaque fois."""
        self.assertIn("const int SelfUpdateTriesMax = 3;", self.src)
        self.assertIn("const int SelfUpdateRetryMinutes = 60;", self.src)
        self.assertIn("var marker = ReadJson(SelfUpdateMarker);", self.src)
        self.assertIn('if (marker.TryGetValue("tries", out v)) int.TryParse(Convert.ToString(v), out tries);', self.src)
        self.assertIn("if (tries >= SelfUpdateTriesMax) return false;", self.src)
        # Une heure entre deux essais qui ont vraiment échoué ; seul un refus « Windows Installer occupé » (1618),
        # qui n'est pas la faute de notre MSI, réessaie plus tôt sans consommer d'essai.
        self.assertIn("now - lastTry < (lastWasBusy ? SelfUpdateBusyMinutes : SelfUpdateRetryMinutes) * 60", self.src)
        self.assertIn("&& (tries > 0 || lastWasBusy))", self.src)
        self.assertNotIn("static int selfUpdateTries;", self.src)          # plus de compteur en mémoire
        # Et la raison est dite au lieu d'un « l'agent est resté en 2.211.4 » sans explication.
        self.assertIn("BlockedByAntivirus", self.src)

    def test_winget_fallback_mechanisms(self):
        # (a) Descripteur de repli fourni par le serveur : installeur officiel téléchargé et vérifié par signature
        #     Authenticode (l'éditeur attendu) avant d'être posé — utilisé quand le fichier du manifeste a été retiré.
        self.assertIn("cmd.TryGetValue(\"software_fallback\", out softwareFallback);", self.src)
        self.assertIn("static bool DirectInstall(string pid, Dictionary<string, object> desc", self.src)
        self.assertIn("uint WinVerifyTrust(IntPtr hwnd, ref Guid action, IntPtr data)", self.src)
        self.assertIn("PublisherTrusted(file, signer)", self.src)
        # (b) Installeur qui se termine brutalement en session 0 (0xC0000409, « exit code: 3221226505 ») : rejoué en
        #     SYSTEM dans la session console active, où il aboutit (iCUE). Sans personne de connecté, reporté.
        self.assertIn("static int? RunInActiveSession(", self.src)
        self.assertIn("uint WTSGetActiveConsoleSessionId()", self.src)
        self.assertIn("bool CreateProcessAsUser(", self.src)
        self.assertIn("output.IndexOf(\"exit code: 3221\", StringComparison.OrdinalIgnoreCase) >= 0", self.src)
        # Le code de winget est repris tel quel (ses échecs sont de grands uint, négatifs en int) : pas de test « >= 0 ».
        self.assertIn("if (sc.HasValue)", self.src)
        self.assertNotIn("sc.Value >= 0", self.src)
        # (c) Faux positif : winget signale « OK » mais la version installée ne bouge pas (l'éditeur gère ses versions)
        #     → mis de côté comme déjà à jour, plus reproposé sans fin.
        self.assertIn("before == InstalledWingetVersion(pid, winget, libraries)", self.src)

    def test_after_an_action_the_inventory_is_quick_and_searches_offline(self):
        """Après une mise à jour, l'agent annonce « finish » puis cherche hors ligne, sur le catalogue que Windows Update
        vient de relire (quelques secondes au lieu de minutes), avec la recherche en ligne en secours."""
        self.assertIn("static Dictionary<string, object> Inventory(bool quick = false)", self.src)
        self.assertIn("try { searcher.Online = false; result = SearchOnce(searcher); }", self.src)
        self.assertIn("result = SearchUpdates(searcher);            // reprises des coupures de liaison comprises", self.src)
        self.assertIn('progress("finish", "", 0, 0, -1);\n                        var inv = Inventory(true);', self.src)
        self.assertEqual(self.src.count("Inventory(true)"), 3)                # mise à jour, retrait de paquet, réparation
        scan = self.src.index('if (action == "scan")')
        self.assertIn("var inv = Inventory();", self.src[scan:scan + 120])  # « Rechercher les mises à jour » : en ligne

    def test_google_play_games_is_left_to_google_updater(self):
        """winget ne sait ni juger ni mettre à jour Google Play Games (version du catalogue = celle de l'installeur ;
        son installeur demande une installation et reçoit la version de base). L'agent passe par Google Updater, par
        l'interface COM de la page « À propos » de Chrome — vérifié en labo : « 26.10.1176.0 → 26.11.281.2 »."""
        self.assertIn('{ "Google.PlayGames", "{47B07D71-505D-4665-AFD4-4972A30C6530}" },', self.src)
        self.assertIn('const string GoogleUpdaterProgId = "GoogleUpdate.Update3WebMachine";', self.src)
        for call in ('GuCall(server, "createAppBundleWeb")', 'GuCall(bundle, "createInstalledApp", appid)',
                     'GuCall(bundle, "checkForUpdate")', 'GuCall(bundle, "install")'):
            self.assertIn(call, self.src)
        # Inventaire : la réponse de Google Updater part au serveur ; plus jamais « mis de côté ».
        self.assertIn('item["updater"] = "google";', self.src)
        self.assertIn("if (GoogleUpdaterApps.ContainsKey(pid)) skip.Remove(pid);", self.src)
        # Mise à jour : Google Updater avant winget et avant le repli de l'éditeur.
        upgrade = self.src.index("if (!GoogleUpdaterUpgrade(pid, googleApp, lines, markPkg,")
        self.assertLess(upgrade, self.src.index("if (fallback != null && fallback.TryGetValue(pid, out descObj)"))
        # Installeur retiré par l'éditeur (404) sans repli : mis de côté avec sa raison, pas d'échec perpétuel.
        self.assertIn("result == 0x8A150014 || result == 0x8A15002B || result == 0x80190194", self.src)


class TestWindowsTraySource(unittest.TestCase):
    """Compagnon de la zone de notification : il dit l'état du poste, et quelle version de l'agent le dit."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "windows", "client", "LocoTray.cs"), encoding="utf-8") as f:
            cls.src = f.read()

    def test_the_tray_shows_the_agent_version(self):
        # Celle du service, pris à côté : pendant une mise à jour, c'est lui qui est remplacé en premier.
        self.assertIn('Path.Combine(Path.GetDirectoryName(Application.ExecutablePath) ?? "", "loco-client.exe")', self.src)
        self.assertIn("FileVersionInfo.GetVersionInfo(exe).FileVersion", self.src)
        self.assertIn("typeof(TrayContext).Assembly.GetName().Version.ToString()", self.src)    # repli
        self.assertIn('parts.Length == 4 && parts[3] == "0" ? string.Join(".", parts, 0, 3) : version', self.src)
        # Les trois endroits où elle se lit : infobulle, en-tête du menu, fenêtre de détails.
        self.assertIn('string text = (version == "" ? "loco" : "loco " + version) + " · " + status.Reason;', self.src)
        self.assertIn('menu.Items.Add(new ToolStripMenuItem((version == "" ? "loco" : "loco " + version)', self.src)
        self.assertIn('Lang.T("\\r\\nVersion de l\'agent : ", "\\r\\nAgent version: ", "\\r\\nVersión del agente: ") + version', self.src)


ASIDE = [{"id": "Audacity.Audacity", "version": "3.7.1",
          "reason": "l'installeur a changé de technologie et la réinstallation n'a pas abouti"},
         {"id": "Example.Tool", "version": "1.0", "reason": "déjà à jour (l'éditeur gère lui-même ses versions)"},
         {"id": "bad id; rm", "version": "1.0", "reason": "jeté"}]


class TestSetAside(SoftwareTest):
    """Logiciels que l'agent a mis de côté (agents 2.214.0 et plus) : ils quittent les mises à jour en attente, mais la
    fiche du poste les montre avec leur raison et propose de les réparer."""

    def test_kept_with_their_reason_and_not_counted_as_updates(self):
        agent = self.machine(aside=ASIDE)
        inv = fleet.inventory(device(agent.uid))
        self.assertEqual([(a["id"], a["version"]) for a in inv["software_aside"]],
                         [("Audacity.Audacity", "3.7.1"), ("Example.Tool", "1.0")])        # identifiant invalide écarté
        self.assertIn("changé de technologie", inv["software_aside"][0]["reason"])
        self.assertEqual(device(agent.uid)["software_updates"], 5)                         # inchangé : ils ne comptent pas

    def test_the_device_page_says_it_and_offers_to_repair(self):
        agent = self.machine(aside=ASIDE)
        html = self.page(agent)
        self.assertIn("Logiciels mis de côté", html)
        self.assertIn("Audacity", html)                                                    # nom lisible pris dans l'index
        self.assertIn("changé de technologie", html)
        self.assertIn('name="software" value="Audacity.Audacity"', html)
        self.assertIn('value="reinstall"', html)
        self.assertIn('value="retry"', html)

    def test_reinstall_and_retry_reach_the_agent(self):
        agent = self.machine(aside=ASIDE)
        self.assertEqual(self.queue(agent.uid, "software-repair", software="Audacity.Audacity").status_code, 302)
        cmd, = self.commands(agent)
        self.assertEqual((cmd["action"], cmd["software"], cmd["mode"]), ("software-repair", ["Audacity.Audacity"], "reinstall"))
        agent.result(cmd["id"], "success", "OK : Audacity.Audacity réinstallé")
        self.assertEqual(self.queue(agent.uid, "software-repair", software="Example.Tool", mode="retry").status_code, 302)
        cmd, = self.commands(agent)
        self.assertEqual((cmd["software"], cmd["mode"]), (["Example.Tool"], "retry"))

    def test_only_software_the_agent_set_aside_may_be_repaired(self):
        agent = self.machine(aside=ASIDE)
        for bad in ("7zip.7zip", "bad id; rm", "", "Absent.FromIndex"):
            self.assertEqual(self.queue(agent.uid, "software-repair", software=bad).status_code, 400, bad)
        linux = Agent(LINUX, "192.168.43.51")
        linux.enroll()
        linux.checkin({"updates": [], "apps": [], "reboot_required": False, "error": ""})
        self.assertEqual(self.queue(linux.uid, "software-repair", software="Audacity.Audacity").status_code, 400)

    def test_the_mcp_view_of_a_device_lists_them_too(self):
        agent = self.machine(aside=ASIDE)
        from loco import mcp
        with fixture.loco.app.test_request_context():
            view = mcp._get_device({"device": device(agent.uid)["id"]})
        self.assertEqual([(a["id"], a["installed_version"]) for a in view["software_set_aside"]],
                         [("Audacity.Audacity", "3.7.1"), ("Example.Tool", "1.0")])
        self.assertIn("changé de technologie", view["software_set_aside"][0]["reason"])

    def test_names_come_from_the_index_and_never_download_it(self):
        self.assertEqual(winget.names(["7zip.7zip", "bad id; rm", "Absent.FromIndex"]), {"7zip.7zip": "7-Zip"})
        self.refresh.assert_not_called()
        os.unlink(self.index)
        self.assertEqual(winget.names(["7zip.7zip"]), {})


class TestUpdateButtons(SoftwareTest):
    """Mon parc : tout, système ou logiciels, sur chaque ligne et pour les postes cochés."""
    KB = {"name": "2026-12 Correctif cumulatif", "id": "e2af09f9-0dae-448b-ae45-21b4f718487a"}
    LABELS = ("Tout mettre à jour", "Mettre à jour système", "Mettre à jour logiciels")

    def setUp(self):
        super().setUp()
        self.addCleanup(self.forget_catalog)

    def forget_catalog(self):
        with transaction() as conn:
            conn.execute("DELETE FROM win_apps")

    def both(self):
        """Poste avec une mise à jour Windows, un logiciel du catalogue et un logiciel winget en retard."""
        with transaction() as conn:
            conn.execute("INSERT INTO win_apps (slug, name, version, kind, args, filename, sha256, status, detect) "
                         "VALUES ('notepad','Notepad++','8.9.8','exe','/S','npp.exe',?,'ready','Notepad++')", ("b" * 64,))
        agent = self.machine(software=[{"id": "Example.Tool", "version": "1.0"}], updates=[self.KB])
        agent.checkin({"updates": [self.KB], "software": [{"id": "Example.Tool", "version": "1.0"}],
                       "apps": [{"name": "Notepad++ (64-bit x64)", "version": "8.6"}]})
        return agent

    def row(self, agent):
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        body = page[page.index('id="fleet-table"'):]
        start = body.index(f'data-id="{device(agent.uid)["id"]}"')
        return body[start:body.index("</tr>", start)]

    def shown(self, agent):
        row = self.row(agent)
        return [label for label in self.LABELS if f"</svg>{label}</button>" in row]

    def test_each_row_offers_only_the_useful_buttons(self):
        agent = self.both()
        self.assertEqual(self.shown(agent), list(self.LABELS))
        agent.checkin({"updates": [self.KB], "apps": [], "software": []})
        self.assertEqual(self.shown(agent), ["Mettre à jour système"])
        agent.checkin({"updates": [], "apps": [], "software": [{"id": "Example.Tool", "version": "1.0"}]})
        self.assertEqual(self.shown(agent), ["Mettre à jour logiciels"])

    def test_system_leaves_the_software_alone(self):
        agent = self.both()
        self.queue(agent.uid, "update", scope="system")
        command, = self.commands(agent)
        self.assertEqual((command["action"], command["apps"], command["software"]), ("update", [], []))
        self.assertNotIn("only", command)

    def test_software_never_asks_windows_update(self):
        agent = self.both()
        self.queue(agent.uid, "update", scope="software")
        self.assertEqual(self.shown(agent), [])                             # en cours : plus rien à relancer
        self.queue(agent.uid, "update", scope="software")                   # pas de doublon
        self.assertIn("Mise à jour : logiciels du catalogue", self.page(agent))
        catalog, winget_only = self.commands(agent)
        self.assertEqual((catalog["action"], [a["name"] for a in catalog["apps"]]), ("install-app", ["Notepad++"]))
        self.assertEqual((winget_only["action"], winget_only["only"], winget_only["software"]), ("update", {"updates": []}, ["Example.Tool"]))
        self.assertNotIn("apps", winget_only)

    def test_the_buttons_of_a_row_come_back_to_the_list(self):
        agent = self.both()
        self.assertEqual(self.row(agent).count('name="return" value="/fleet?"'), 3)
        r = self.queue(agent.uid, "update", scope="software", **{"return": "/fleet?voir=logiciels"})
        self.assertTrue(r.headers["Location"].endswith("/fleet?voir=logiciels"))

    def test_software_on_a_device_without_any_queues_nothing(self):
        agent = self.machine(software=[], updates=[self.KB])
        self.queue(agent.uid, "update", scope="software")
        self.assertEqual(self.commands(agent), [])

    def test_the_selection_follows_the_same_choice(self):
        agent = self.both()
        linux = Agent(LINUX, "192.168.43.60")
        linux.enroll()
        linux.checkin({"updates": [{"name": "curl", "version": "8.14"}]})
        ids = [str(device(a.uid)["id"]) for a in (agent, linux)]
        r = self.admin.post("/fleet/update-selected", {"ids": ids, "scope": "software"}, page="/fleet")
        self.assertEqual(r.get_json()["count"], 1)                          # le poste Linux n'est pas concerné
        self.assertEqual(self.commands(linux), [])
        self.assertEqual(len(self.commands(agent)), 2)
        r = self.admin.post("/fleet/update-selected", {"ids": ids, "scope": "system"}, page="/fleet")
        self.assertEqual(r.get_json()["count"], 1)                          # l'autre est déjà en cours
        self.assertEqual([c["action"] for c in self.commands(linux)], ["update"])
        self.assertEqual(self.admin.post("/fleet/update-selected", {"ids": ids, "scope": "x"}, page="/fleet").status_code, 400)

    def test_the_list_no_longer_wakes_devices(self):
        agent = self.both()
        with transaction() as conn:
            conn.execute("UPDATE devices SET last_seen='2020-01-01 00:00:00' WHERE uid=?", (agent.uid,))
        page = self.admin.c.get("/fleet").get_data(as_text=True)
        self.assertNotIn("Réveiller</button>", page)
        self.assertNotIn("/fleet/wake-selected", page)


if __name__ == "__main__":
    unittest.main()
