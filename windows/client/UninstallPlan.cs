// Agent Windows de loco : choix de la façon de désinstaller un programme, d'après son entrée « Applications
// installées » (clé Uninstall du registre). Tout se décide ici, sans registre ni processus : vérifié sous Mono par
// tests/test_windows_uninstall.py ; la lecture du registre et le lancement sont dans AgentUninstall.cs.
using System;
using System.Text;
using System.Text.RegularExpressions;

namespace Loco
{
    static class UninstallPlan
    {
        // Méthodes, de la plus sûre à la moins sûre. « none » : aucune façon silencieuse connue, loco ne lance rien.
        internal const string Msi = "msi", Quiet = "quiet", Inno = "inno", Nsis = "nsis", Winget = "winget", None = "none";

        static readonly Regex ProductGuid = new Regex(@"^\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}$");
        static readonly Regex MsiCommand = new Regex(@"^\s*""?(?:[^""]*\\)?msiexec(?:\.exe)?""?\s.*?/[IiXx]\s*(\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\})",
                                                      RegexOptions.IgnoreCase);
        static readonly Regex InnoUninstaller = new Regex(@"\\unins\d{3}\.exe""?(\s|$)", RegexOptions.IgnoreCase);
        static readonly byte[] NsisMark = Encoding.ASCII.GetBytes("NullsoftInst");

        // Code produit Windows Installer : la clé elle-même ({GUID}) quand l'entrée vient de Windows Installer, sinon
        // celui de la commande « MsiExec.exe /X{…} » (ou /I{…}, qui ouvre la maintenance : on désinstalle avec /x).
        internal static string ProductCode(string keyName, bool windowsInstaller, string uninstall)
        {
            if (windowsInstaller && keyName != null && ProductGuid.IsMatch(keyName)) return keyName.ToUpperInvariant();
            var m = MsiCommand.Match(uninstall ?? "");
            return m.Success ? m.Groups[1].Value.ToUpperInvariant() : null;
        }

        internal static string Method(string keyName, bool windowsInstaller, string uninstall, string quiet, bool innoKey, bool nsis,
                                      bool winget, bool perUser)
        {
            if (ProductCode(keyName, windowsInstaller, uninstall) != null) return Msi;
            if (!string.IsNullOrWhiteSpace(quiet)) return Quiet;
            if (string.IsNullOrWhiteSpace(uninstall)) return None;
            if (innoKey || InnoUninstaller.IsMatch(uninstall)) return Inno;
            if (nsis) return Nsis;
            // winget tourne en SYSTEM : il ne voit que les programmes installés pour toute la machine.
            if (winget && !perUser) return Winget;
            return None;
        }

        // Ligne de commande d'une entrée : { programme, arguments }. Programme entre guillemets ; sinon le chemin
        // s'arrête après « .exe » (chemins non cités avec des espaces : C:\Program Files\X\uninst.exe /x) ; sinon au
        // premier blanc. null si la ligne est vide.
        internal static string[] Split(string commandLine)
        {
            string line = (commandLine ?? "").Trim();
            if (line.Length == 0) return null;
            if (line[0] == '"')
            {
                int end = line.IndexOf('"', 1);
                if (end < 0) return new[] { line.Substring(1), "" };
                return new[] { line.Substring(1, end - 1), line.Substring(end + 1).Trim() };
            }
            int exe = line.IndexOf(".exe", StringComparison.OrdinalIgnoreCase);
            if (exe > 0 && (exe + 4 == line.Length || char.IsWhiteSpace(line[exe + 4])))
                return new[] { line.Substring(0, exe + 4), line.Substring(exe + 4).Trim() };
            int space = line.IndexOfAny(new[] { ' ', '\t' });
            return space < 0 ? new[] { line, "" } : new[] { line.Substring(0, space), line.Substring(space + 1).Trim() };
        }

        // Commande silencieuse { programme, arguments } pour la méthode choisie (winget à part : il lui faut son chemin).
        internal static string[] Silent(string method, string keyName, bool windowsInstaller, string uninstall, string quiet)
        {
            switch (method)
            {
                case Msi:
                    return new[] { "msiexec.exe", "/x " + ProductCode(keyName, windowsInstaller, uninstall) + " /qn /norestart" };
                case Quiet:
                    return Split(quiet);
                case Inno:
                {
                    var parts = Split(uninstall);
                    return new[] { parts[0], (parts[1] + " /VERYSILENT /SUPPRESSMSGBOXES /NORESTART").Trim() };
                }
                case Nsis:
                {
                    // « _?= » : le désinstalleur NSIS travaille sur place au lieu de se recopier et de rendre la main
                    // tout de suite ; toujours en dernier, sans guillemets, même avec des espaces.
                    var parts = Split(uninstall);
                    int slash = parts[0].LastIndexOf('\\');
                    string folder = slash > 0 ? parts[0].Substring(0, slash) : "";
                    return new[] { parts[0], (parts[1] + " /S" + (folder.Length > 0 ? " _?=" + folder : "")).Trim() };
                }
                default:
                    return null;
            }
        }

        // Désinstalleur NSIS : sa signature « NullsoftInst » figure dans ses premiers mégaoctets.
        internal static bool IsNsis(byte[] data, int length)
        {
            if (data == null) return false;
            int last = Math.Min(length, data.Length) - NsisMark.Length;
            for (int i = 0; i <= last; i++)
            {
                int j = 0;
                while (j < NsisMark.Length && data[i + j] == NsisMark[j]) j++;
                if (j == NsisMark.Length) return true;
            }
            return false;
        }

        // Codes de fin : réussite (avec ou sans redémarrage), déjà retiré, ou échec.
        internal static string Outcome(string method, int code)
        {
            if (code == 0) return "ok";
            if (method == Msi && (code == 3010 || code == 1641)) return "reboot";
            if (method == Msi && code == 1605) return "absent";
            return "failed";
        }
    }
}
