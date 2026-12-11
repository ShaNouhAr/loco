"""Agent Windows : choix de la façon de désinstaller un programme (windows/client/UninstallPlan.cs), d'après son entrée
« Applications installées ». Compilé et exécuté sous Mono (job MSI) ; la lecture du registre et le lancement réels
(AgentUninstall.cs) ont été essayés sur un vrai Windows."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUID = "{3E4A1F2B-1C2D-4E5F-8A9B-0C1D2E3F4A5B}"

HARNESS = r'''using System;
using System.Text;
namespace Loco {
    static class Probe {
        static string J(string[] parts) { return parts == null ? "null" : parts[0] + "»" + parts[1]; }
        static void Main() {
            string g = "GUID";
            Console.WriteLine(UninstallPlan.ProductCode(g.ToLowerInvariant(), true, "") + "|" + UninstallPlan.ProductCode("Foo", false, "MsiExec.exe /X" + g)
                + "|" + UninstallPlan.ProductCode("Foo", false, "\"C:\\Windows\\System32\\msiexec.exe\" /I " + g.ToLowerInvariant())
                + "|" + (UninstallPlan.ProductCode(g, false, "C:\\X\\uninst.exe") ?? "null") + "|" + (UninstallPlan.ProductCode("Foo", true, "") ?? "null"));
            Console.WriteLine(UninstallPlan.Method(g, true, "MsiExec.exe /X" + g, "", false, false, true, false)
                + "|" + UninstallPlan.Method("Discord", false, "\"C:\\Users\\a\\AppData\\Local\\Discord\\Update.exe\" --uninstall", "\"C:\\Users\\a\\AppData\\Local\\Discord\\Update.exe\" --uninstall -s", false, false, true, true)
                + "|" + UninstallPlan.Method("Code", false, "\"C:\\Program Files\\Microsoft VS Code\\unins000.exe\"", "", false, false, true, false)
                + "|" + UninstallPlan.Method("Tool", false, "\"C:\\Program Files\\Tool\\uninstall.exe\"", "", true, false, true, false)
                + "|" + UninstallPlan.Method("Tool", false, "\"C:\\Program Files\\Tool\\uninstall.exe\"", "", false, true, true, false)
                + "|" + UninstallPlan.Method("Tool", false, "\"C:\\Program Files\\Tool\\setup.exe\" -remove", "", false, false, true, false)
                + "|" + UninstallPlan.Method("Tool", false, "\"C:\\Users\\a\\Tool\\setup.exe\" -remove", "", false, false, true, true)
                + "|" + UninstallPlan.Method("Tool", false, "", "", false, false, true, false));
            Console.WriteLine(J(UninstallPlan.Split("\"C:\\Program Files\\X\\un ins.exe\" /x /y")) + "|" + J(UninstallPlan.Split("C:\\Program Files\\X\\uninst.exe /S"))
                + "|" + J(UninstallPlan.Split("C:\\Tools\\remove.bat now")) + "|" + J(UninstallPlan.Split("   ")) + "|" + J(UninstallPlan.Split("\"C:\\no end")));
            Console.WriteLine(J(UninstallPlan.Silent("msi", g, true, "", "")) + "|" + J(UninstallPlan.Silent("inno", "Code", false, "\"C:\\Program Files\\Code\\unins000.exe\"", ""))
                + "|" + J(UninstallPlan.Silent("nsis", "Tool", false, "\"C:\\Program Files\\Tool\\uninstall.exe\"", ""))
                + "|" + J(UninstallPlan.Silent("quiet", "D", false, "", "\"C:\\D\\Update.exe\" --uninstall -s")) + "|" + J(UninstallPlan.Silent("none", "x", false, "", "")));
            byte[] data = Encoding.ASCII.GetBytes("MZ....padding....NullsoftInst....");
            Console.WriteLine(UninstallPlan.IsNsis(data, data.Length) + "|" + UninstallPlan.IsNsis(data, 20) + "|" + UninstallPlan.IsNsis(Encoding.ASCII.GetBytes("MZ Inno Setup"), 13)
                + "|" + UninstallPlan.IsNsis(null, 0));
            Console.WriteLine(UninstallPlan.Outcome("msi", 0) + "|" + UninstallPlan.Outcome("msi", 3010) + "|" + UninstallPlan.Outcome("msi", 1605) + "|" + UninstallPlan.Outcome("msi", 1603)
                + "|" + UninstallPlan.Outcome("inno", 0) + "|" + UninstallPlan.Outcome("nsis", 3010));
        }
    }
}'''.replace("GUID", GUID)


@unittest.skipUnless(shutil.which("mcs") and shutil.which("mono"), "Compilateur .NET/Mono (job MSI)")
class TestUninstallPlan(unittest.TestCase):
    def test_the_silent_command_follows_the_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "Probe.cs").write_text(HARNESS)
            subprocess.run(["mcs", "-warnaserror+", "-sdk:4.6.2", "-r:System.Core.dll", "-out:" + str(path / "Probe.exe"),
                            str(ROOT / "windows/client/UninstallPlan.cs"), str(path / "Probe.cs")], check=True, capture_output=True)
            out = subprocess.run(["mono", str(path / "Probe.exe")], check=True, capture_output=True, text=True,
                                 env=dict(os.environ, LANG="C.UTF-8")).stdout
        self.assertEqual(out.splitlines(), [
            f"{GUID}|{GUID}|{GUID}|null|null",        # clé {GUID} de Windows Installer, ou code tiré de MsiExec /X ou /I
            # MSI, commande silencieuse du programme, Inno (nom du désinstalleur ou valeur du registre), NSIS, winget pour
            # un programme de la machine, rien pour un programme d'un compte (winget tourne en SYSTEM), rien sans commande.
            "msi|quiet|inno|inno|nsis|winget|none|none",
            "C:\\Program Files\\X\\un ins.exe»/x /y|C:\\Program Files\\X\\uninst.exe»/S|C:\\Tools\\remove.bat»now|null|C:\\no end»",
            f"msiexec.exe»/x {GUID} /qn /norestart|C:\\Program Files\\Code\\unins000.exe»/VERYSILENT /SUPPRESSMSGBOXES /NORESTART"
            "|C:\\Program Files\\Tool\\uninstall.exe»/S _?=C:\\Program Files\\Tool|C:\\D\\Update.exe»--uninstall -s|null",
            "True|False|False|False",                      # signature NSIS cherchée dans ce qui a été lu, rien de plus
            "ok|reboot|absent|failed|ok|failed",
        ])


class TestSources(unittest.TestCase):
    """Garde-fous lisibles dans les sources : ce que l'agent lance, et ce qu'il refuse de lancer."""
    def test_the_agent_never_runs_an_unknown_uninstaller_and_builds_the_new_files(self):
        source = (ROOT / "windows/client/AgentUninstall.cs").read_text(encoding="utf-8")
        self.assertIn("if (method == UninstallPlan.None)", source)               # pas de méthode silencieuse : rien
        self.assertIn("UninstallStallSeconds", source)                          # désinstalleur bloqué : arrêté
        self.assertIn("Remove-AppxPackage -AllUsers", source)
        self.assertIn("Remove-AppxProvisionedPackage -Online -AllUsers", source)
        self.assertIn("WTSQueryUserToken", source)                              # programme d'un compte : dans sa session
        build = (ROOT / "windows/client/build.sh").read_text()
        self.assertIn('"$HERE/UninstallPlan.cs" "$HERE/AgentUninstall.cs"', build)


if __name__ == "__main__":
    unittest.main()
