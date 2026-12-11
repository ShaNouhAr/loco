// Agent Windows de loco : programmes installés (pour toute la machine et pour les comptes connectés), applications
// du Microsoft Store, et leur désinstallation depuis loco. Le choix de la méthode est dans UninstallPlan.cs.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32;

namespace Loco
{
    public static partial class Agent
    {
        const string UninstallKey = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall";
        // Désinstalleur qui n'écrit ni ne fait plus rien pendant cinq minutes : il attend une fenêtre que personne ne
        // verra (service, session 0). Arrêté avec ses enfants, sans bloquer Windows Installer.
        const int UninstallStallSeconds = 300;
        static readonly Regex UserSid = new Regex(@"^S-1-(5-21|12-1)-[0-9-]{1,180}$");
        static readonly Regex StoreName = new Regex(@"^[A-Za-z0-9][A-Za-z0-9.-]{1,99}$");
        static readonly Dictionary<string, Tuple<long, DateTime, bool>> nsisSeen = new Dictionary<string, Tuple<long, DateTime, bool>>(StringComparer.OrdinalIgnoreCase);
        static List<Dictionary<string, object>> storeAppsCache;

        // Programmes installés : pour toute la machine (registre 64 et 32 bits) et pour chaque compte dont la session est
        // ouverte (sa ruche est alors chargée) ; chacun avec sa référence (key) et la façon de le désinstaller (how).
        static List<Dictionary<string, object>> InstalledApps()
        {
            var apps = new List<Dictionary<string, object>>();
            var seen = new HashSet<string>();
            string libraries;
            bool winget = WingetPath(out libraries) != null;
            foreach (var view in new[] { RegistryView.Registry64, RegistryView.Registry32 })
                using (var hive = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, view))
                using (var root = hive.OpenSubKey(UninstallKey))
                    if (root != null) ReadPrograms(root, view == RegistryView.Registry64 ? "m64:" : "m32:", null, null, winget, apps, seen);
            foreach (string sid in Registry.Users.GetSubKeyNames().Where(s => UserSid.IsMatch(s)))
            {
                try
                {
                    using (var root = Registry.Users.OpenSubKey(sid + "\\" + UninstallKey))
                        if (root != null) ReadPrograms(root, "u:" + sid + ":", sid, AccountName(sid), winget, apps, seen);
                }
                catch (Exception) { }
            }
            return apps;
        }

        static void ReadPrograms(RegistryKey root, string prefix, string sid, string account, bool winget,
                                 List<Dictionary<string, object>> apps, HashSet<string> seen)
        {
            foreach (string name in root.GetSubKeyNames())
            {
                try
                {
                    using (var k = root.OpenSubKey(name))
                    {
                        var display = k == null ? null : k.GetValue("DisplayName") as string;
                        if (string.IsNullOrEmpty(display) || Convert.ToString(k.GetValue("SystemComponent")) == "1" || k.GetValue("ParentKeyName") != null) continue;
                        string version = Convert.ToString(k.GetValue("DisplayVersion") ?? "");
                        if (!seen.Add((sid ?? "") + "|" + display + "|" + version)) continue;
                        var entry = new Dictionary<string, object> { { "name", display }, { "version", version },
                            { "publisher", Convert.ToString(k.GetValue("Publisher") ?? "") }, { "key", prefix + name },
                            { "how", ProgramMethod(k, name, winget, sid != null) } };
                        if (account != null) entry["user"] = account;
                        apps.Add(entry);
                    }
                }
                catch (Exception) { }
            }
        }

        static string ProgramMethod(RegistryKey k, string name, bool winget, bool perUser)
        {
            string uninstall = Convert.ToString(k.GetValue("UninstallString") ?? ""), quiet = Convert.ToString(k.GetValue("QuietUninstallString") ?? "");
            bool msi = Convert.ToString(k.GetValue("WindowsInstaller")) == "1";
            bool inno = k.GetValue("Inno Setup: App Path") != null;
            bool nsis = false;
            if (UninstallPlan.ProductCode(name, msi, uninstall) == null && string.IsNullOrWhiteSpace(quiet) && !inno && uninstall.Trim().Length > 0)
                nsis = LooksLikeNsis(uninstall);
            return UninstallPlan.Method(name, msi, uninstall, quiet, inno, nsis, winget, perUser);
        }

        // Désinstalleur NSIS ? Lu une fois par fichier (taille et date gardées), sur ses deux premiers mégaoctets.
        static bool LooksLikeNsis(string uninstall)
        {
            try
            {
                var parts = UninstallPlan.Split(uninstall);
                string path = parts == null ? null : Environment.ExpandEnvironmentVariables(parts[0]);
                if (path == null || !path.EndsWith(".exe", StringComparison.OrdinalIgnoreCase) || !File.Exists(path)) return false;
                var info = new FileInfo(path);
                Tuple<long, DateTime, bool> known;
                lock (nsisSeen)
                    if (nsisSeen.TryGetValue(path, out known) && known.Item1 == info.Length && known.Item2 == info.LastWriteTimeUtc) return known.Item3;
                var buffer = new byte[Math.Min(info.Length, 2 * 1024 * 1024)];
                int read = 0;
                using (var f = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
                    while (read < buffer.Length) { int n = f.Read(buffer, read, buffer.Length - read); if (n <= 0) break; read += n; }
                bool nsis = UninstallPlan.IsNsis(buffer, read);
                lock (nsisSeen) nsisSeen[path] = Tuple.Create(info.Length, info.LastWriteTimeUtc, nsis);
                return nsis;
            }
            catch (Exception) { return false; }
        }

        static string AccountName(string sid)
        {
            try
            {
                string full = new SecurityIdentifier(sid).Translate(typeof(NTAccount)).Value;
                int slash = full.LastIndexOf('\\');
                return slash >= 0 ? full.Substring(slash + 1) : full;
            }
            catch (Exception) { return sid; }
        }

        // ------------------------------------------------------------------ désinstallation d'un programme

        // « key » : m64:<clé>, m32:<clé> (machine, registre 64 ou 32 bits) ou u:<SID>:<clé> (compte). Vrai si le
        // programme n'est plus là (désinstallé, ou déjà parti).
        static bool RemoveProgram(Dictionary<string, object> cmd, List<string> lines)
        {
            string reference = Str(cmd, "key"), expected = Str(cmd, "name");
            string scope, sid = null, sub;
            if (reference.StartsWith("m64:") || reference.StartsWith("m32:")) { scope = reference.Substring(0, 3); sub = reference.Substring(4); }
            else if (reference.StartsWith("u:") && reference.IndexOf(':', 2) > 2)
            {
                scope = "u";
                int colon = reference.IndexOf(':', 2);
                sid = reference.Substring(2, colon - 2);
                sub = reference.Substring(colon + 1);
                if (!UserSid.IsMatch(sid)) sub = "";
            }
            else { scope = ""; sub = ""; }
            if (sub.Length == 0 || sub.IndexOf('\\') >= 0)
            {
                lines.Add(Lang.T("Référence de programme invalide : rien n'a été lancé.", "Invalid program reference: nothing was started.", "Referencia de programa no válida: no se lanzó nada."));
                return false;
            }
            Func<RegistryKey> open = () => scope == "u" ? Registry.Users.OpenSubKey(sid + "\\" + UninstallKey + "\\" + sub)
                : RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, scope == "m64" ? RegistryView.Registry64 : RegistryView.Registry32).OpenSubKey(UninstallKey + "\\" + sub);
            string display, uninstall, quiet;
            bool msi, inno;
            using (var k = open())
            {
                if (k == null)
                {
                    if (scope == "u" && !Registry.Users.GetSubKeyNames().Contains(sid))
                    {
                        lines.Add(Lang.T("Ce programme est installé pour un compte dont la session n'est pas ouverte : il se désinstalle pendant que la personne est connectée. ",
                                         "This program is installed for an account that is not signed in: it can be removed while that person is signed in. ",
                                         "Este programa está instalado para una cuenta sin sesión abierta: se desinstala mientras la persona está conectada. ") + expected);
                        return false;
                    }
                    lines.Add(Lang.T("Déjà désinstallé : ", "Already removed: ", "Ya desinstalado: ") + expected);
                    return true;
                }
                display = Convert.ToString(k.GetValue("DisplayName") ?? "");
                uninstall = Convert.ToString(k.GetValue("UninstallString") ?? "");
                quiet = Convert.ToString(k.GetValue("QuietUninstallString") ?? "");
                msi = Convert.ToString(k.GetValue("WindowsInstaller")) == "1";
                inno = k.GetValue("Inno Setup: App Path") != null;
            }
            if (expected.Length > 0 && !string.Equals(display, expected, StringComparison.Ordinal))
            {
                lines.Add(Lang.T("Cette entrée ne correspond plus à ", "This entry no longer matches ", "Esta entrada ya no corresponde a ") + expected
                          + " (" + display + Lang.T(") : rien n'a été lancé.", "): nothing was started.", "): no se lanzó nada."));
                return false;
            }
            string libraries;
            string wingetPath = WingetPath(out libraries);
            bool nsis = UninstallPlan.ProductCode(sub, msi, uninstall) == null && string.IsNullOrWhiteSpace(quiet) && !inno && LooksLikeNsis(uninstall);
            string method = UninstallPlan.Method(sub, msi, uninstall, quiet, inno, nsis, wingetPath != null, scope == "u");
            if (method == UninstallPlan.None)
            {
                lines.Add(Lang.T("Pas de désinstallation silencieuse connue pour ", "No known silent uninstall for ", "No se conoce una desinstalación silenciosa para ") + display + ".");
                lines.Add(Lang.T("Son désinstalleur ouvre une fenêtre : lancez-le depuis le bureau à distance (Paramètres › Applications). Commande : ",
                                 "Its uninstaller opens a window: start it from the remote desktop (Settings › Apps). Command: ",
                                 "Su desinstalador abre una ventana: láncelo desde el escritorio remoto (Configuración › Aplicaciones). Comando: ") + uninstall);
                return false;
            }
            string output = "";
            int code;
            if (method == UninstallPlan.Winget)
            {
                lines.Add(Lang.T("Désinstallation par winget : ", "Uninstalling with winget: ", "Desinstalación con winget: ") + display);
                code = RunCapture(wingetPath, "uninstall --name \"" + display.Replace("\"", "") + "\" --exact --silent --force --accept-source-agreements --disable-interactivity",
                                  InstallerTimeout, out output, libraries, UninstallStallSeconds);
            }
            else
            {
                var command = UninstallPlan.Silent(method, sub, msi, uninstall, quiet);
                string exe = Environment.ExpandEnvironmentVariables(command[0]);
                lines.Add(Lang.T("Désinstallation : ", "Uninstalling: ", "Desinstalación: ") + display + " (" + MethodName(method) + ")");
                if (method == UninstallPlan.Msi && !WaitForInstallerFree(300))
                {
                    lines.Add(Lang.T("Windows Installer est occupé par une autre installation depuis 5 min : réessayez plus tard.",
                                     "Windows Installer has been busy with another installation for 5 min: try again later.",
                                     "Windows Installer lleva 5 min ocupado con otra instalación: inténtelo más tarde."));
                    return false;
                }
                if (scope == "u")
                {
                    string why;
                    int? asUser = RunAsSessionUser(sid, exe, command[1], InstallerTimeout, out why);
                    if (asUser == null) { lines.Add(why); return false; }
                    code = asUser.Value;
                }
                else code = RunCapture(exe, command[1], InstallerTimeout, out output, null, UninstallStallSeconds);
            }
            string tail = (output ?? "").Trim();
            if (tail.Length > 0 && tail != Lang.T("(aucune sortie)", "(no output)", "(sin salida)"))
                lines.Add(tail.Length > 3000 ? tail.Substring(tail.Length - 3000) : tail);
            if (code == InstallerStalled)
            {
                lines.Add(Lang.T("Le désinstalleur attendait une fenêtre : arrêté. Lancez-le depuis le bureau à distance (Paramètres › Applications).",
                                 "The uninstaller was waiting for a window: stopped. Start it from the remote desktop (Settings › Apps).",
                                 "El desinstalador esperaba una ventana: detenido. Láncelo desde el escritorio remoto (Configuración › Aplicaciones)."));
                return false;
            }
            string outcome = method == UninstallPlan.Winget ? (code == 0 ? "ok" : "failed") : UninstallPlan.Outcome(method, code);
            bool still;
            using (var k = open()) still = k != null;
            if (outcome == "absent") { lines.Add(Lang.T("Déjà désinstallé (Windows Installer).", "Already removed (Windows Installer).", "Ya desinstalado (Windows Installer).")); return true; }
            if (!still)
            {
                // L'entrée a disparu : c'est elle qui fait foi. Des désinstalleurs rendent un code non nul en cas de réussite
                // (navigateurs Chromium : 19), et winget le prend alors pour un échec.
                string note = code != 0 && outcome == "failed"
                    ? (method == UninstallPlan.Winget ? Lang.T(" (winget a rendu le code ", " (winget returned code ", " (winget devolvió el código ")
                                                      : Lang.T(" (le désinstalleur a rendu le code ", " (the uninstaller returned code ", " (el desinstalador devolvió el código ")) + code + ")"
                    : "";
                lines.Add(outcome == "reboot" ? Lang.T("Désinstallé ; un redémarrage termine le retrait.", "Removed; a restart completes the removal.", "Desinstalado; un reinicio completa la retirada.")
                          : Lang.T("OK : désinstallé", "OK: removed", "OK: desinstalado") + note + ".");
                return true;
            }
            if (outcome == "failed")
            {
                lines.Add(Lang.T("ÉCHEC : code ", "FAILED: code ", "FALLO: código ") + code + (method == UninstallPlan.Msi && code == 1618
                    ? Lang.T(" (Windows Installer occupé par une autre installation)", " (Windows Installer busy with another installation)", " (Windows Installer ocupado con otra instalación)") : ""));
                return false;
            }
            if (outcome == "reboot") lines.Add(Lang.T("Désinstallé ; un redémarrage termine le retrait.", "Removed; a restart completes the removal.", "Desinstalado; un reinicio completa la retirada."));
            else lines.Add(Lang.T("Le désinstalleur a fini, mais le programme est encore listé par Windows (un redémarrage peut être nécessaire).",
                                  "The uninstaller finished, but Windows still lists the program (a restart may be needed).",
                                  "El desinstalador terminó, pero Windows aún lista el programa (puede hacer falta un reinicio)."));
            return true;
        }

        static string MethodName(string method)
        {
            switch (method)
            {
                case UninstallPlan.Msi: return "Windows Installer";
                case UninstallPlan.Quiet: return Lang.T("commande silencieuse du programme", "the program's silent command", "comando silencioso del programa");
                case UninstallPlan.Inno: return "Inno Setup";
                case UninstallPlan.Nsis: return "NSIS";
                default: return method;
            }
        }

        static bool WaitForInstallerFree(int seconds)
        {
            for (int waited = 0; MsiLockHeld(); waited += 5)
            {
                if (waited >= seconds) return false;
                Thread.Sleep(5000);
            }
            return true;
        }

        // ------------------------------------------------------------------ comptes : lancement dans leur session

        [StructLayout(LayoutKind.Sequential)] struct WtsSession { public int Id; public IntPtr Name; public int State; }
        [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSEnumerateSessions(IntPtr server, int reserved, int version, out IntPtr sessions, out int count);
        [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr memory);
        [DllImport("wtsapi32.dll", SetLastError = true)] static extern bool WTSQueryUserToken(int session, out IntPtr token);
        [DllImport("kernel32.dll", SetLastError = true)] static extern uint ResumeThread(IntPtr thread);

        // Lance un programme en tant que la personne (SID), dans sa session ouverte, sans fenêtre de console, et attend
        // sa fin : code de sortie, ou null (avec la raison) si elle n'est pas connectée ou si le lancement échoue.
        static int? RunAsSessionUser(string sid, string exe, string arguments, int timeoutSeconds, out string why)
        {
            why = Lang.T("Ce programme est installé pour un compte dont la session n'est pas ouverte : il se désinstalle pendant que la personne est connectée.",
                         "This program is installed for an account that is not signed in: it can be removed while that person is signed in.",
                         "Este programa está instalado para una cuenta sin sesión abierta: se desinstala mientras la persona está conectada.");
            IntPtr token = FindSessionToken(sid);
            if (token == IntPtr.Zero) return null;
            IntPtr env = IntPtr.Zero;
            try
            {
                CreateEnvironmentBlock(out env, token, false);
                var si = new STARTUPINFO(); si.cb = Marshal.SizeOf(typeof(STARTUPINFO)); si.lpDesktop = "WinSta0\\Default";
                PROCESS_INFORMATION pi;
                const uint CREATE_SUSPENDED = 0x4, CREATE_UNICODE_ENVIRONMENT = 0x400, CREATE_NO_WINDOW = 0x08000000;
                string line = "\"" + exe + "\"" + (string.IsNullOrEmpty(arguments) ? "" : " " + arguments);
                if (!CreateProcessAsUser(token, null, line, IntPtr.Zero, IntPtr.Zero, false, CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW,
                                         env, Path.GetDirectoryName(exe), ref si, out pi))
                {
                    why = Lang.T("Lancement impossible dans la session de l'utilisateur : ", "Cannot start in the user's session: ", "No se puede lanzar en la sesión del usuario: ")
                          + new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error()).Message;
                    return null;
                }
                try
                {
                    using (var group = new ProcessGroup())
                    using (var p = Process.GetProcessById(pi.dwProcessId))
                    {
                        group.Add(p);                         // dans le groupe avant de démarrer : ses enfants y seront aussi
                        ResumeThread(pi.hThread);
                        if (WaitForSingleObject(pi.hProcess, (uint)timeoutSeconds * 1000) != 0)
                        {
                            group.KillTree(p);
                            why = Lang.T("Pas terminé après ", "Not finished after ", "No terminó tras ") + timeoutSeconds + Lang.T(" s : arrêté.", " s: stopped.", " s: detenido.");
                            return null;
                        }
                    }
                    uint code;
                    GetExitCodeProcess(pi.hProcess, out code);
                    return unchecked((int)code);
                }
                finally { CloseHandle(pi.hProcess); CloseHandle(pi.hThread); }
            }
            finally { if (env != IntPtr.Zero) DestroyEnvironmentBlock(env); CloseHandle(token); }
        }

        // Jeton de la session ouverte de ce compte (active ou déconnectée), ou IntPtr.Zero.
        static IntPtr FindSessionToken(string sid)
        {
            IntPtr sessions;
            int count;
            if (!WTSEnumerateSessions(IntPtr.Zero, 0, 1, out sessions, out count)) return IntPtr.Zero;
            try
            {
                int size = Marshal.SizeOf(typeof(WtsSession));
                for (int i = 0; i < count; i++)
                {
                    var s = (WtsSession)Marshal.PtrToStructure(new IntPtr(sessions.ToInt64() + i * size), typeof(WtsSession));
                    IntPtr token;
                    if (s.Id == 0 || !WTSQueryUserToken(s.Id, out token)) continue;
                    bool match = false;
                    try { using (var id = new WindowsIdentity(token)) match = id.User != null && id.User.Value == sid; }
                    catch (Exception) { }
                    if (match) return token;
                    CloseHandle(token);
                }
            }
            finally { WTSFreeMemory(sessions); }
            return IntPtr.Zero;
        }

        // ------------------------------------------------------------------ applications du Microsoft Store (AppX)

        // Applications du Store installées pour au moins un compte, hors composants (frameworks, ressources) et applis
        // système non supprimables. Relu à chaque inventaire complet (PowerShell, quelques secondes) ; gardé sinon.
        static List<Dictionary<string, object>> StoreApps(bool quick)
        {
            if (quick && storeAppsCache != null) return storeAppsCache;
            const string script = "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"
                + "@(Get-AppxPackage -AllUsers | Where-Object { -not $_.IsFramework -and -not $_.IsResourcePackage -and -not $_.NonRemovable -and $_.SignatureKind -ne 'System' }"
                + " | Sort-Object Name -Unique | ForEach-Object { [pscustomobject]@{ n = $_.Name; v = [string]$_.Version; p = $_.PublisherId; s = [string]$_.SignatureKind } })"
                + " | ConvertTo-Json -Compress";
            string output;
            int code = RunCapture("powershell.exe", "-NoProfile -NonInteractive -EncodedCommand " + Convert.ToBase64String(Encoding.Unicode.GetBytes(script)), 120, out output);
            var apps = new List<Dictionary<string, object>>();
            if (code != 0) return storeAppsCache ?? apps;
            try
            {
                string json = (output ?? "").Trim();
                int start = json.IndexOfAny(new[] { '[', '{' });
                if (start < 0) return storeAppsCache = apps;
                object parsed = new JavaScriptSerializer().DeserializeObject(json.Substring(start));
                var items = parsed as object[] ?? (parsed is Dictionary<string, object> ? new object[] { parsed } : new object[0]);
                foreach (var one in items.OfType<Dictionary<string, object>>())
                {
                    string name = Str(one, "n");
                    if (!StoreName.IsMatch(name)) continue;
                    apps.Add(new Dictionary<string, object> { { "name", name }, { "version", Str(one, "v") }, { "publisher", Str(one, "p") },
                        { "kind", "appx" }, { "signature", Str(one, "s") } });
                    if (apps.Count >= 500) break;
                }
            }
            catch (Exception e) { Log("applications du Store : " + e.Message); return storeAppsCache ?? apps; }
            return storeAppsCache = apps;
        }

        // Retire une application du Store pour tous les comptes, et sa copie « provisionnée » (sinon Windows la reposerait
        // pour chaque nouveau compte).
        static bool RemoveStoreApp(string name, List<string> lines)
        {
            if (!StoreName.IsMatch(name))
            {
                lines.Add(Lang.T("Nom d'application invalide : rien n'a été lancé.", "Invalid app name: nothing was started.", "Nombre de aplicación no válido: no se lanzó nada."));
                return false;
            }
            string script = "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; $n='" + name + "';"
                + " $p = @(Get-AppxPackage -AllUsers -Name $n); if ($p.Count -eq 0) { '@@absent' } else { $p | Remove-AppxPackage -AllUsers; '@@removed' };"
                + " Get-AppxProvisionedPackage -Online | Where-Object { $_.DisplayName -eq $n } | ForEach-Object { Remove-AppxProvisionedPackage -Online -AllUsers -PackageName $_.PackageName | Out-Null; '@@unprovisioned' }";
            string output;
            int code = RunCapture("powershell.exe", "-NoProfile -NonInteractive -EncodedCommand " + Convert.ToBase64String(Encoding.Unicode.GetBytes(script)),
                                  900, out output);
            storeAppsCache = null;                         // l'inventaire qui suit relit la liste
            string text = (output ?? "").Trim();
            if (code == 0 && text.Contains("@@absent")) { lines.Add(Lang.T("Déjà désinstallée : ", "Already removed: ", "Ya desinstalada: ") + name); return true; }
            if (code == 0 && text.Contains("@@removed"))
            {
                lines.Add(Lang.T("OK : désinstallée pour tous les comptes : ", "OK: removed for every account: ", "OK: desinstalada para todas las cuentas: ") + name
                          + (text.Contains("@@unprovisioned") ? Lang.T(" (et plus reposée pour les nouveaux comptes)", " (and no longer set up for new accounts)", " (y ya no se instala para cuentas nuevas)") : ""));
                return true;
            }
            lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + name);
            if (text.Length > 0) lines.Add(text.Length > 3000 ? text.Substring(text.Length - 3000) : text);
            return false;
        }
    }
}
