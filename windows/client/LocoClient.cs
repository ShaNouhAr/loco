// loco-client : agent loco des postes Windows (service Windows « loco-client », compte SYSTEM).
//
// Contacte le serveur loco toutes les deux minutes avec son identifiant et son jeton (propres au poste,
// indépendants de son adresse IP), envoie l'inventaire (Windows Update, logiciels installés) et exécute les
// actions demandées depuis le portail : inventaire, mise à jour (Windows Update et logiciels du catalogue),
// installation d'un logiciel du catalogue, redémarrage, retrait de l'agent. Terminal interactif séparé, réservé aux administrateurs du portail.
// L'autorité HTTPS de loco est épinglée (empreinte SHA-256) sans modifier le magasin de certificats du poste.
//
// Réglages d'inscription (installeur MSI ou GPO) : HKLM\SOFTWARE\Policies\loco\Client puis HKLM\SOFTWARE\loco\Client,
// valeurs Server, Key, CaSha256. Après inscription : %ProgramData%\loco-client\client.json (SYSTEM, Administrateurs).
//   loco-client.exe              service
//   loco-client.exe run-once     un contact, en console (administrateur)
//   loco-client.exe status

using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Diagnostics.Eventing.Reader;
using System.IO;
using System.Linq;
using System.Management;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Security;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Security.Principal;
using System.ServiceProcess;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32;

[assembly: AssemblyTitle("loco-client")]
[assembly: AssemblyDescription("Agent du parc loco")]
[assembly: AssemblyProduct("loco")]

namespace Loco
{
    public static class Program
    {
        public static int Main(string[] args)
        {
            string cmd = args.Length > 0 ? args[0] : "";
            if (cmd == "run-once") return Agent.RunOnce(null) ? 0 : 1;
            if (cmd == "status") { Agent.PrintStatus(); return 0; }
            if (cmd == "wu-diagnose") { Console.WriteLine(Agent.DiagnoseWindowsUpdate()); return 0; }
            if (cmd != "") { Console.Error.WriteLine("Usage : loco-client.exe [run-once | status | wu-diagnose]"); return 2; }
            ServiceBase.Run(new ClientService());
            return 0;
        }
    }

    public class ClientService : ServiceBase
    {
        readonly ManualResetEvent stopping = new ManualResetEvent(false);
        Thread worker;
        RemoteControl remote;

        public ClientService()
        {
            ServiceName = "loco-client";
            CanStop = true;
            CanShutdown = true;
        }

        protected override void OnStart(string[] args)
        {
            // Redémarrage automatique du service s'il s'arrête anormalement.
            try { Agent.Detached("sc.exe", "failure loco-client reset= 86400 actions= restart/60000/restart/60000/restart/300000"); }
            catch (Exception) { }
            Agent.PruneMsiCacheSoon();
            Agent.ForgetWingetMemory();
            worker = new Thread(Loop) { IsBackground = true, Name = "loco-client" };
            worker.Start();
            remote = new RemoteControl(stopping);
        }

        protected override void OnStop()
        {
            stopping.Set();
            DesktopIndicator.StopSessions();
            RequestAdditionalTime(30000);
            if (remote != null) remote.Join();
            if (worker != null) worker.Join(10000);
        }

        protected override void OnShutdown() { OnStop(); }

        void Loop()
        {
            // Premier contact peu après le démarrage (réseau prêt), puis à l'intervalle donné par le serveur — ou tout
            // de suite si le canal distant signale une action en attente (réveil). 0 = arrêt du service → sortir.
            int delay = 3000;
            // Changement de réseau (portable qui part ou revient) : contact tout de suite, pour retirer ou reposer le
            // proxy de Windows Update sans attendre l'intervalle.
            try { NetworkChange.NetworkAddressChanged += (sender, e) => RemoteControl.Checkin.Set(); } catch (Exception) { }
            var waits = new WaitHandle[] { stopping, RemoteControl.Checkin };
            var started = DateTime.UtcNow;
            bool reached = false;
            while (WaitHandle.WaitAny(waits, delay) != 0)
            {
                bool ok = false;
                try { DesktopIndicator.StartSessions(); ok = Agent.RunOnce(stopping); }
                catch (Exception e) { Agent.Log(Lang.T("erreur : ", "error: ", "error: ") + e.Message); }
                reached |= ok;
                // Juste après un redémarrage le réseau peut ne pas être prêt : essais toutes les 5 s pendant trois
                // minutes, pour que loco sache vite que le poste est revenu.
                delay = !reached && (DateTime.UtcNow - started).TotalMinutes < 3 ? 5000 : Agent.Interval * 1000;
            }
        }
    }

    public class LocoHttpException : Exception
    {
        public int Status;
        public LocoHttpException(int status) : base("HTTP " + status) { Status = status; }
    }

    public static class Agent
    {
        public static readonly string Version = typeof(Agent).Assembly.GetName().Version.ToString(3);
        static readonly string Root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), "loco-client");
        static readonly string ConfigPath = Path.Combine(Root, "client.json");
        static readonly string StatePath = Path.Combine(Root, "state.json");
        static readonly string CaPath = Path.Combine(Root, "ca.crt");
        static readonly string LogStatePath = Path.Combine(Root, "logs.json");
        // Action en cours (reprise du compte rendu si l'agent ou le poste s'arrête pendant qu'elle tourne) et comptes
        // rendus pas encore remis à loco (réseau coupé au moment de les rendre) : sur le disque, rendus au contact suivant.
        static readonly string CurrentPath = Path.Combine(Root, "current.json");
        static readonly string ResultsPath = Path.Combine(Root, "results.json");
        static readonly object resultsLock = new object();
        static readonly string LogPath = Path.Combine(Root, "loco-client.log");
        const string SecurityCategory = "0fa1201d-4330-4fa8-8ae9-b877473b6441";   // Windows Update : Security Updates
        // Windows Update : « Upgrades », les nouvelles versions de Windows (Windows 11 depuis Windows 10, 24H2 → 25H2…).
        // Elles ne partent jamais avec les mises à jour : loco les annonce à part et ne les pose que sur demande.
        const string UpgradesCategory = "3689bdc8-b205-4af4-8d4a-a63924c5e9d5";
        const int OutputLimit = 60000;
        const int InstallerTimeout = 1800;
        public static int Interval = 120;
        // Premier contact depuis le démarrage du service (démarrage du poste, mise à jour de l'agent) :
        // inventaire refait, pour ne pas garder l'état d'avant un redémarrage (mises à jour installées depuis).
        static bool firstRun = true;
        static X509Certificate2 ca;                     // autorité loco (premier certificat du faisceau)
        static X509Certificate2Collection trust;        // faisceau : autorité loco + autorité d'entreprise éventuelle
        static readonly object runLock = new object();
        static readonly ThreadLocal<JavaScriptSerializer> Serializers = new ThreadLocal<JavaScriptSerializer>(
            () => new JavaScriptSerializer { MaxJsonLength = 16 * 1024 * 1024 });
        static JavaScriptSerializer Json { get { return Serializers.Value; } }

        // ------------------------------------------------------------ journal et fichiers

        public static void Log(string text)
        {
            string line = DateTime.Now.ToString("s") + " " + text;
            try
            {
                Directory.CreateDirectory(Root);
                if (File.Exists(LogPath) && new FileInfo(LogPath).Length > 1024 * 1024)
                    File.Copy(LogPath, LogPath + ".1", true);
                if (File.Exists(LogPath) && new FileInfo(LogPath).Length > 1024 * 1024) File.Delete(LogPath);
                File.AppendAllText(LogPath, line + Environment.NewLine, new UTF8Encoding(false));
            }
            catch (Exception) { }
            if (Environment.UserInteractive) Console.WriteLine("loco-client : " + text);
        }

        static Dictionary<string, object> ReadJson(string path)
        {
            try { return Json.Deserialize<Dictionary<string, object>>(File.ReadAllText(path, Encoding.UTF8)); }
            catch (Exception) { return null; }
        }

        // Écrit jusqu'au disque avant de remplacer l'ancien fichier : après une coupure de courant, on retrouve l'ancien
        // contenu ou le nouveau, jamais un fichier rempli de zéros (l'identité du poste est dans client.json).
        static void SaveJson(string path, object data)
        {
            string tmp = path + ".tmp";
            byte[] bytes = new UTF8Encoding(false).GetBytes(Json.Serialize(data));
            using (var f = new FileStream(tmp, FileMode.Create, FileAccess.Write, FileShare.None, 4096, FileOptions.WriteThrough))
            {
                f.Write(bytes, 0, bytes.Length);
                f.Flush(true);
            }
            if (File.Exists(path)) File.Replace(tmp, path, null); else File.Move(tmp, path);
        }

        public static void PruneMsiCacheSoon()
        {
            new Thread(() => { Thread.Sleep(60000); PruneMsiCache(); }) { IsBackground = true, Name = "loco-msi-cache" }.Start();
        }

        // MSI des versions précédentes, gardés jusqu'ici à chaque mise à jour (des dizaines) : seuls restent celui de la
        // version en marche et ceux d'une version plus récente (mise à jour en cours). Windows Installer garde sa propre
        // copie pour désinstaller ou réparer.
        static void PruneMsiCache()
        {
            try
            {
                var running = typeof(Agent).Assembly.GetName().Version;
                int removed = 0;
                foreach (var file in Directory.GetFiles(Root, "loco-client-*.msi"))
                {
                    System.Version v;
                    string name = Path.GetFileNameWithoutExtension(file).Substring("loco-client-".Length);
                    if (!System.Version.TryParse(name, out v) || Normalize(v) >= Normalize(running)) continue;
                    try { File.Delete(file); removed++; } catch (Exception) { }
                }
                if (removed > 0) Log(Lang.T("anciens installeurs retirés : ", "old installers removed: ", "instaladores antiguos eliminados: ") + removed);
            }
            catch (Exception) { }
        }

        static System.Version Normalize(System.Version v)
        {
            return new System.Version(v.Major, v.Minor, Math.Max(v.Build, 0), Math.Max(v.Revision, 0));
        }

        static string Str(Dictionary<string, object> d, string key)
        {
            object v;
            return d != null && d.TryGetValue(key, out v) && v != null ? Convert.ToString(v) : "";
        }

        // Dossier des réglages : SYSTEM et Administrateurs uniquement (le jeton du poste y est stocké).
        static void SecureRoot()
        {
            Directory.CreateDirectory(Root);
            var sec = new DirectorySecurity();
            sec.SetAccessRuleProtection(true, false);
            foreach (var sid in new[] { WellKnownSidType.LocalSystemSid, WellKnownSidType.BuiltinAdministratorsSid })
                sec.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(sid, null), FileSystemRights.FullControl,
                    InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
            Directory.SetAccessControl(Root, sec);
        }

        // ------------------------------------------------------------ HTTPS avec autorité épinglée

        static bool CheckCertificate(object sender, X509Certificate cert, X509Chain chain, SslPolicyErrors errors)
        {
            if (trust == null) return errors == SslPolicyErrors.None;
            if ((errors & (SslPolicyErrors.RemoteCertificateNotAvailable | SslPolicyErrors.RemoteCertificateNameMismatch)) != 0) return false;
            using (var c = new X509Chain())
            {
                c.ChainPolicy.RevocationMode = X509RevocationMode.NoCheck;
                c.ChainPolicy.VerificationFlags = X509VerificationFlags.AllowUnknownCertificateAuthority;
                c.ChainPolicy.ExtraStore.AddRange(trust);
                if (!c.Build(new X509Certificate2(cert))) return false;
                // Ancre de la chaîne : l'une des autorités du faisceau épinglé (loco, ou l'autorité d'entreprise choisie).
                string anchor = c.ChainElements[c.ChainElements.Count - 1].Certificate.Thumbprint;
                foreach (X509Certificate2 t in trust) if (t.Thumbprint == anchor) return true;
                return false;
            }
        }

        // Faisceau PEM (un ou plusieurs certificats) ; repli sur un certificat DER isolé.
        static X509Certificate2Collection ReadCertificates(byte[] raw)
        {
            var col = new X509Certificate2Collection();
            string text = Encoding.ASCII.GetString(raw);
            foreach (Match m in Regex.Matches(text, "-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", RegexOptions.Singleline))
                col.Add(new X509Certificate2(Convert.FromBase64String(Regex.Replace(m.Groups[1].Value, "\\s", ""))));
            if (col.Count == 0) col.Add(new X509Certificate2(raw));
            return col;
        }

        static HttpWebRequest Request(string method, string url, string token, int timeout, RemoteCertificateValidationCallback check)
        {
            var r = (HttpWebRequest)WebRequest.Create(url);
            r.Method = method;
            r.Timeout = timeout;
            r.ReadWriteTimeout = timeout;
            r.ServicePoint.Expect100Continue = false;
            r.ServicePoint.UseNagleAlgorithm = false;
            r.Proxy = null;                      // serveur loco sur le réseau local
            r.UserAgent = "loco-client/" + Version;
            r.ServerCertificateValidationCallback = check ?? CheckCertificate;
            if (!string.IsNullOrEmpty(token)) r.Headers["Authorization"] = "Bearer " + token;
            return r;
        }

        static HttpWebResponse Send(HttpWebRequest r)
        {
            try { return (HttpWebResponse)r.GetResponse(); }
            catch (WebException e)
            {
                var resp = e.Response as HttpWebResponse;
                if (resp != null) throw new LocoHttpException((int)resp.StatusCode);
                throw;
            }
        }

        static Dictionary<string, object> Post(string server, string path, object data, string token, int timeout = 120000)
        {
            var r = Request("POST", server + path, token, timeout, null);
            r.ContentType = "application/json; charset=utf-8";
            byte[] body = new UTF8Encoding(false).GetBytes(Json.Serialize(data));
            r.ContentLength = body.Length;
            using (Stream s = r.GetRequestStream()) s.Write(body, 0, body.Length);
            using (var resp = Send(r))
            using (var rd = new StreamReader(resp.GetResponseStream(), Encoding.UTF8))
                return Json.Deserialize<Dictionary<string, object>>(rd.ReadToEnd());
        }

        static readonly Regex ServerPattern = new Regex(@"^https://[A-Za-z0-9.\[\]:-]+(:[0-9]{1,5})?$");

        // Adresse habituelle du serveur, puis celles qu'il a annoncées (changement d'adresse prévu).
        static List<string> KnownServers(Dictionary<string, object> conf)
        {
            var urls = new List<string> { Str(conf, "server") };
            object v;
            if (conf.TryGetValue("servers", out v) && v is ArrayList) foreach (object u in (ArrayList)v) urls.Add(Convert.ToString(u));
            var known = new List<string>();
            foreach (string u in urls)
            {
                string url = (u ?? "").TrimEnd('/');
                if (ServerPattern.IsMatch(url) && !known.Contains(url) && known.Count < 8) known.Add(url);
            }
            return known;
        }

        // Contact du serveur. Si son adresse habituelle ne répond plus (réseau, certificat), les adresses annoncées sont
        // essayées ; la première qui répond avec un certificat de l'autorité loco épinglée devient l'adresse du poste.
        static Dictionary<string, object> Checkin(Dictionary<string, object> conf, Dictionary<string, object> data)
        {
            var servers = KnownServers(conf);
            data["servers"] = servers;
            Exception failure = null;
            foreach (string server in servers)
            {
                Dictionary<string, object> answer;
                try { answer = Post(server, "/agent/api/checkin", data, Str(conf, "token")); }
                catch (LocoHttpException) { throw; }            // le serveur a répondu : ce n'est pas une question d'adresse
                catch (Exception e) { if (failure == null) failure = e; continue; }
                var announced = new ArrayList();
                object v;
                if (answer.TryGetValue("servers", out v) && v is ArrayList)
                    foreach (object u in (ArrayList)v)
                    {
                        string url = Convert.ToString(u).TrimEnd('/');
                        if (ServerPattern.IsMatch(url) && !announced.Contains(url) && announced.Count < 8) announced.Add(url);
                    }
                bool moved = server != Str(conf, "server");
                object previous;
                conf.TryGetValue("servers", out previous);
                bool listChanged = announced.Count > 0 && !(previous is ArrayList && ((ArrayList)previous).Cast<object>().Select(Convert.ToString).SequenceEqual(announced.Cast<string>()));
                if (moved) Log(Lang.T("serveur joint à sa nouvelle adresse : ", "server reached at its new address: ", "servidor contactado en su nueva dirección: ") + server + Lang.T(" (au lieu de ", " (instead of ", " (en lugar de ") + Str(conf, "server") + ")");
                if (moved || listChanged)
                {
                    conf["server"] = server;
                    if (announced.Count > 0) conf["servers"] = announced;
                    SaveJson(ConfigPath, conf);
                }
                return answer;
            }
            throw failure ?? new Exception(Lang.T("aucune adresse de serveur connue", "no known server address", "ninguna dirección de servidor conocida"));
        }

        static void Download(string url, string path, RemoteCertificateValidationCallback check = null, Action<int> percent = null)
        {
            using (var resp = Send(Request("GET", url, null, 600000, check)))
            using (Stream s = resp.GetResponseStream())
            using (FileStream f = File.Create(path))
            {
                long length = resp.ContentLength, done = 0;
                var buffer = new byte[81920];
                int n;
                while ((n = s.Read(buffer, 0, buffer.Length)) > 0)
                {
                    f.Write(buffer, 0, n); done += n;
                    if (percent != null && length > 0) percent((int)Math.Min(100, 100 * done / length));
                }
            }
        }

        static string Sha256File(string path)
        {
            using (var sha = SHA256.Create())
            using (var f = File.OpenRead(path))
                return BitConverter.ToString(sha.ComputeHash(f)).Replace("-", "").ToLowerInvariant();
        }

        static void LoadCa()
        {
            trust = null; ca = null;
            if (!File.Exists(CaPath)) return;
            try { trust = ReadCertificates(File.ReadAllBytes(CaPath)); }
            catch (Exception e) { Log(Lang.T("autorités de confiance illisibles : ", "unreadable trusted authorities: ", "autoridades de confianza ilegibles: ") + e.Message); return; }
            if (trust.Count > 0) ca = trust[0]; else trust = null;
        }

        // Faisceau d'autorités envoyé par le serveur (au fil du canal déjà épinglé) : remplace ca.crt s'il a changé.
        // Agent installé sans autorité épinglée (magasin du système) : rien à faire.
        static void ApplyTrust(Dictionary<string, object> answer)
        {
            object v;
            if (!answer.TryGetValue("trust", out v) || !(v is Dictionary<string, object>) || !File.Exists(CaPath)) return;
            var d = (Dictionary<string, object>)v;
            string pem = Str(d, "pem"), sha = Str(d, "sha256").ToLowerInvariant();
            if (pem == "" || sha == "" || sha == TrustSha()) return;
            byte[] raw = Encoding.UTF8.GetBytes(pem);
            string digest;
            using (var h = SHA256.Create()) digest = BitConverter.ToString(h.ComputeHash(raw)).Replace("-", "").ToLowerInvariant();
            if (digest != sha) return;
            try
            {
                var col = ReadCertificates(raw);
                if (col.Count == 0) return;
                string tmp = CaPath + ".new";
                File.WriteAllBytes(tmp, raw);
                File.Copy(tmp, CaPath, true);
                File.Delete(tmp);
                LoadCa();
                Log(Lang.T("autorités de confiance mises à jour (", "trusted authorities updated (", "autoridades de confianza actualizadas (") + col.Count + ")");
            }
            catch (Exception e) { Log(Lang.T("faisceau d'autorités refusé : ", "authority bundle refused: ", "conjunto de autoridades rechazado: ") + e.Message); }
        }

        static string TrustSha()
        {
            try { return File.Exists(CaPath) ? Sha256File(CaPath) : ""; } catch (Exception) { return ""; }
        }

        internal static Dictionary<string, object> RemoteExchange(object data)
        {
            var conf = ReadJson(ConfigPath);
            if (Str(conf, "token") == "") throw new IOException(Lang.T("Inscription du poste en attente", "Machine enrollment pending", "Inscripción del equipo pendiente"));
            ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
            if (ca == null) LoadCa();
            return Post(Str(conf, "server"), "/agent/api/remote", data, Str(conf, "token"), 10000);
        }

        // Canal persistant (RemoteChannel) : même serveur, même jeton et même vérification du certificat que ci-dessus.
        internal static string RemoteKey()
        {
            var conf = ReadJson(ConfigPath);
            return Str(conf, "token") == "" ? "" : Str(conf, "server") + "\n" + Str(conf, "token");
        }
        internal static RemoteChannel RemoteConnect()
        {
            var conf = ReadJson(ConfigPath);
            if (Str(conf, "token") == "") throw new IOException(Lang.T("Inscription du poste en attente", "Machine enrollment pending", "Inscripción del equipo pendiente"));
            if (ca == null) LoadCa();
            return new RemoteChannel(Str(conf, "server"), Str(conf, "token"), CheckCertificate, Version);
        }
        internal static string ToJson(object data) { return Json.Serialize(data); }
        internal static Dictionary<string, object> FromJson(string text) { return Json.Deserialize<Dictionary<string, object>>(text); }

        // ------------------------------------------------------------ inscription

        const string InstallerSettings = @"SOFTWARE\loco\Client";

        static string Setting(string name, bool installerOnly = false)
        {
            foreach (var key in installerOnly ? new[] { InstallerSettings } : new[] { @"SOFTWARE\Policies\loco\Client", InstallerSettings })
            {
                using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(key))
                {
                    var v = k == null ? null : k.GetValue(name) as string;
                    if (!string.IsNullOrEmpty(v)) return v.Trim();
                }
            }
            return "";
        }

        // Autorité du serveur téléchargée une fois et vérifiée par l'empreinte fournie à l'installation.
        static void FetchCa(string server, string pin)
        {
            pin = pin.Replace(":", "").Replace(" ", "").ToLowerInvariant();
            string tmp = CaPath + ".new";
            Download(server + "/ca.crt", tmp, (s, c, ch, e) => true);   // contenu vérifié ci-dessous par l'empreinte
            // Faisceau : l'autorité loco en tête (celle de l'empreinte), puis l'autorité d'entreprise éventuelle.
            var cert = ReadCertificates(File.ReadAllBytes(tmp))[0];
            string digest;
            using (var sha = SHA256.Create()) digest = BitConverter.ToString(sha.ComputeHash(cert.RawData)).Replace("-", "").ToLowerInvariant();
            if (digest != pin) { File.Delete(tmp); throw new Exception(Lang.T("empreinte de l'autorité différente de celle attendue : inscription refusée", "authority fingerprint differs from the expected one: enrollment refused", "huella de la autoridad distinta de la esperada: inscripción rechazada")); }
            if (File.Exists(CaPath)) File.Delete(CaPath);
            File.Move(tmp, CaPath);
        }

        static Dictionary<string, object> Enroll(Dictionary<string, object> conf, bool installerOnly = false)
        {
            string key = Setting("Key", installerOnly), pin = Setting("CaSha256", installerOnly);
            // Server : une adresse, ou plusieurs séparées par des virgules, essayées dans l'ordre (nom DNS du portail, puis
            // IP). Un nom peut présenter le certificat d'une autorité d'entreprise absente du faisceau ; l'IP, celui de loco.
            var servers = Setting("Server", installerOnly).Split(',').Select(u => u.Trim().TrimEnd('/')).Where(u => ServerPattern.IsMatch(u)).Distinct().Take(4).ToList();
            if (servers.Count == 0 || key == "") return null;
            SecureRoot();
            string uid = Str(conf, "uid");
            if (uid == "") uid = Guid.NewGuid().ToString("N");
            var data = Identity();
            data["key"] = key;
            data["uid"] = uid;
            Dictionary<string, object> answer = null;
            string server = "";
            Exception failure = null;
            foreach (string candidate in servers)
            {
                try
                {
                    if (pin != "") FetchCa(candidate, pin); else if (File.Exists(CaPath)) File.Delete(CaPath);
                    LoadCa();
                    answer = Post(candidate, "/agent/api/enroll", data, null);
                    server = candidate;
                    break;
                }
                catch (LocoHttpException) { throw; }        // le serveur a répondu (clé refusée…) : pas une question d'adresse
                catch (Exception e)
                {
                    Log(Lang.T("serveur injoignable à ", "server unreachable at ", "servidor inaccesible en ") + candidate + " : " + e.Message);
                    failure = e;
                }
            }
            if (answer == null) throw failure ?? new Exception(Lang.T("aucune adresse de serveur", "no server address", "ninguna dirección de servidor"));
            // Identité retenue par le serveur (loco 2.144.0 et plus) : il en attribue une neuve si l'identifiant
            // présenté est déjà celui d'un poste inscrit dont on n'a pas le jeton.
            if (Str(answer, "uid") != "") uid = Str(answer, "uid");
            conf = new Dictionary<string, object> {
                { "server", server }, { "uid", uid }, { "token", Str(answer, "token") }, { "enrolled", DateTime.Now.ToString("s") } };
            var others = new ArrayList(servers.Where(u => u != server).ToList());
            if (others.Count > 0) conf["servers"] = others;      // en secours, essayées si l'adresse retenue ne répond plus
            SaveJson(ConfigPath, conf);
            SaveJson(StatePath, new Dictionary<string, object> { { "last_scan", 0 }, { "scan_hours", 6 }, { "rescan", true } });
            Log(Lang.T("poste inscrit auprès de ", "machine enrolled with ", "equipo inscrito en ") + server);
            ClearInstallerKey();
            return conf;
        }

        static void ClearInstallerKey()
        {
            // Ne conserver aucune clé locale une fois que le serveur accepte l'identité du poste.
            try
            {
                using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(InstallerSettings, true))
                    if (k != null && k.GetValue("Key") != null) k.DeleteValue("Key");
            }
            catch (Exception) { }
        }

        // ------------------------------------------------------------ poste

        // ------------------------------------------------------------ supervision

        [StructLayout(LayoutKind.Sequential)]
        struct FileTime { public uint Low, High; public ulong Value { get { return ((ulong)High << 32) | Low; } } }
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GetSystemTimes(out FileTime idle, out FileTime kernel, out FileTime user);
        [DllImport("kernel32.dll")]
        static extern ulong GetTickCount64();

        [StructLayout(LayoutKind.Sequential)]
        struct MemoryStatus { public uint Length, Load; public ulong TotalPhys, AvailPhys, TotalPageFile, AvailPageFile, TotalVirtual, AvailVirtual, AvailExtendedVirtual; }
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);

        // Processeur et réseau en moyenne depuis l'appel précédent ; une instance par usage (relevé des 2 min, direct),
        // chacune dans son propre fil : leurs états ne se mélangent pas.
        internal sealed class UsageSampler
        {
            ulong lastIdle, lastTotal;
            long lastRx = -1, lastTx = -1;
            DateTime last = DateTime.MinValue;

            internal void Reset() { last = DateTime.MinValue; lastRx = -1; lastTx = -1; }

            internal void Sample(Dictionary<string, object> m)
            {
                DateTime now = DateTime.UtcNow;
                double elapsed = (now - last).TotalSeconds;
                bool recent = elapsed > 0 && elapsed < 1800;
                try
                {
                    FileTime idle, kernel, user;
                    if (GetSystemTimes(out idle, out kernel, out user))
                    {
                        ulong total = kernel.Value + user.Value;       // le temps noyau inclut le temps inactif
                        if (recent && total > lastTotal)
                            m["cpu"] = Math.Round(100.0 * (1 - (double)(idle.Value - lastIdle) / (total - lastTotal)), 1);
                        else
                        {
                            // Pas de mesure précédente utilisable (agent ou poste qui vient de démarrer, longue action) :
                            // mesure sur une demi-seconde plutôt qu'un « — » dans loco jusqu'au contact suivant.
                            ulong idle0 = idle.Value, total0 = total;
                            Thread.Sleep(500);
                            if (GetSystemTimes(out idle, out kernel, out user))
                            {
                                total = kernel.Value + user.Value;
                                if (total > total0) m["cpu"] = Math.Round(100.0 * (1 - (double)(idle.Value - idle0) / (total - total0)), 1);
                            }
                        }
                        lastIdle = idle.Value; lastTotal = total;
                    }
                }
                catch (Exception) { }
                try
                {
                    long rx = 0, tx = 0;
                    foreach (var nic in NetworkInterface.GetAllNetworkInterfaces())
                    {
                        if (nic.OperationalStatus != OperationalStatus.Up || nic.NetworkInterfaceType == NetworkInterfaceType.Loopback) continue;
                        var stats = nic.GetIPv4Statistics();
                        rx += stats.BytesReceived; tx += stats.BytesSent;
                    }
                    if (recent && lastRx >= 0 && rx >= lastRx && tx >= lastTx)
                    {
                        m["net_rx"] = (long)((rx - lastRx) / elapsed);
                        m["net_tx"] = (long)((tx - lastTx) / elapsed);
                    }
                    lastRx = rx; lastTx = tx;
                }
                catch (Exception) { }
                last = now;
            }
        }

        static readonly UsageSampler checkinSampler = new UsageSampler();

        // Relevé léger du mode direct (fiche du poste regardée) : processeur, mémoire, réseau.
        internal static Dictionary<string, object> LiveMetrics(UsageSampler sampler)
        {
            var m = new Dictionary<string, object>();
            sampler.Sample(m);
            var status = new MemoryStatus { Length = (uint)Marshal.SizeOf(typeof(MemoryStatus)) };
            if (GlobalMemoryStatusEx(ref status))
            {
                m["mem_total"] = (long)status.TotalPhys;
                m["mem_used"] = (long)(status.TotalPhys - status.AvailPhys);
            }
            return m;
        }

        // Relevé joint à chaque contact : processeur et réseau en moyenne depuis le contact précédent, mémoire, fichier
        // d'échange, disques fixes et durée depuis le démarrage.
        // Cartes graphiques et leur usage : NVIDIA par nvidia-smi (nom, occupation, mémoire, température), sinon le nom par
        // WMI et l'occupation par le compteur de performance « GPU Engine » (toutes marques). Liste vide si rien de pertinent.
        static List<object> Gpus()
        {
            var cards = new List<object>();
            try
            {
                string output;
                int code = RunCapture("nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits", 8, out output, null);
                if (code == 0)
                    foreach (string line in (output ?? "").Replace("\r", "").Split('\n'))
                    {
                        string[] p = line.Split(',');
                        if (p.Length < 5 || p[0].Trim() == "") continue;
                        var card = new Dictionary<string, object> { { "name", p[0].Trim() } };
                        int v;
                        if (int.TryParse(p[1].Trim(), out v)) card["usage"] = v;
                        if (int.TryParse(p[2].Trim(), out v)) card["mem_used"] = (long)v * 1048576;
                        if (int.TryParse(p[3].Trim(), out v)) card["mem_total"] = (long)v * 1048576;
                        if (int.TryParse(p[4].Trim(), out v)) card["temp"] = v;
                        cards.Add(card);
                        if (cards.Count >= 8) break;
                    }
            }
            catch (Exception) { }
            if (cards.Count > 0) return cards;
            double usage = GpuEngineUsage();                 // -1 si indisponible
            try
            {
                using (var q = new ManagementObjectSearcher("SELECT Name FROM Win32_VideoController"))
                    foreach (ManagementObject o in q.Get())
                    {
                        string name = Convert.ToString(o["Name"]);
                        if (string.IsNullOrEmpty(name) || name.IndexOf("Basic Display", StringComparison.OrdinalIgnoreCase) >= 0
                            || name.IndexOf("Remote Display", StringComparison.OrdinalIgnoreCase) >= 0) continue;
                        var card = new Dictionary<string, object> { { "name", name } };
                        if (usage >= 0) card["usage"] = (int)Math.Round(usage);
                        cards.Add(card);
                        if (cards.Count >= 8) break;
                    }
            }
            catch (Exception) { }
            return cards;
        }

        // Occupation globale du GPU par le compteur « GPU Engine \ Utilization Percentage » (deux relevés à 150 ms, moteur
        // 3D sommé puis plafonné à 100). -1 si le compteur n'existe pas (pas de carte ou compteurs absents).
        static double GpuEngineUsage()
        {
            try
            {
                var category = new System.Diagnostics.PerformanceCounterCategory("GPU Engine");
                var counters = new List<System.Diagnostics.PerformanceCounter>();
                foreach (string inst in category.GetInstanceNames())
                    if (inst.IndexOf("engtype_3D", StringComparison.OrdinalIgnoreCase) >= 0)
                        counters.Add(new System.Diagnostics.PerformanceCounter("GPU Engine", "Utilization Percentage", inst, true));
                if (counters.Count == 0) return -1;
                foreach (var c in counters) { try { c.NextValue(); } catch (Exception) { } }
                System.Threading.Thread.Sleep(150);
                double sum = 0;
                foreach (var c in counters) { try { sum += c.NextValue(); } catch (Exception) { } c.Dispose(); }
                return Math.Min(100, sum);
            }
            catch (Exception) { return -1; }
        }

        static Dictionary<string, object> Metrics()
        {
            var m = new Dictionary<string, object> { { "cores", Environment.ProcessorCount } };
            checkinSampler.Sample(m);
            try
            {
                using (var q = new ManagementObjectSearcher("SELECT TotalVisibleMemorySize, FreePhysicalMemory FROM Win32_OperatingSystem"))
                    foreach (ManagementObject o in q.Get())
                    {
                        long total = Convert.ToInt64(o["TotalVisibleMemorySize"]) * 1024, free = Convert.ToInt64(o["FreePhysicalMemory"]) * 1024;
                        m["mem_total"] = total; m["mem_used"] = Math.Max(0, total - free);
                    }
                long swapTotal = 0, swapUsed = 0;
                using (var q = new ManagementObjectSearcher("SELECT AllocatedBaseSize, CurrentUsage FROM Win32_PageFileUsage"))
                    foreach (ManagementObject o in q.Get())
                    {
                        swapTotal += Convert.ToInt64(o["AllocatedBaseSize"]) * 1024 * 1024;
                        swapUsed += Convert.ToInt64(o["CurrentUsage"]) * 1024 * 1024;
                    }
                m["swap_total"] = swapTotal; m["swap_used"] = swapUsed;
            }
            catch (Exception) { }
            try { m["uptime"] = (long)(GetTickCount64() / 1000); } catch (Exception) { }
            var disks = new List<object>();
            try
            {
                foreach (var d in DriveInfo.GetDrives())
                {
                    if (disks.Count >= 16 || d.DriveType != DriveType.Fixed || !d.IsReady) continue;
                    disks.Add(new Dictionary<string, object> { { "mount", d.Name.TrimEnd('\\') }, { "fs", d.DriveFormat },
                        { "total", d.TotalSize }, { "used", d.TotalSize - d.TotalFreeSpace } });
                }
            }
            catch (Exception) { }
            m["disks"] = disks;
            try { var gpus = Gpus(); if (gpus.Count > 0) m["gpus"] = gpus; } catch (Exception) { }
            return m;
        }

        // Version de Windows telle que l'affichent ses Paramètres (24H2, 25H2…), lue dans le registre : la liste du parc la
        // montre à côté du système (sans elle, « Mettre à jour vers 26H2 » ne disait pas d'où le poste partait). Rien pour
        // Windows Server, nommé par son année.
        static string ReleaseName(string caption)
        {
            if (caption.IndexOf("Server", StringComparison.OrdinalIgnoreCase) >= 0) return "";
            try
            {
                using (var root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64))
                using (var k = root.OpenSubKey(@"SOFTWARE\Microsoft\Windows NT\CurrentVersion"))
                {
                    if (k == null) return "";
                    string v = Convert.ToString(k.GetValue("DisplayVersion") ?? k.GetValue("ReleaseId") ?? "").Trim();
                    return System.Text.RegularExpressions.Regex.IsMatch(v, @"^(\d{2}H\d|\d{4})$") ? v : "";
                }
            }
            catch (Exception) { return ""; }
        }

        // Révision du build (UBR : 26100.4349), qui avance avec chaque mise à jour cumulative : la liste du parc la montre
        // pour Windows Server, nommé par son année, et le nom complet du système la garde pour tous.
        static string BuildRevision()
        {
            try
            {
                using (var root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64))
                using (var k = root.OpenSubKey(@"SOFTWARE\Microsoft\Windows NT\CurrentVersion"))
                {
                    object v = k == null ? null : k.GetValue("UBR");
                    return v is int && (int)v > 0 ? "." + ((int)v).ToString(System.Globalization.CultureInfo.InvariantCulture) : "";
                }
            }
            catch (Exception) { return ""; }
        }

        static Dictionary<string, object> Identity()
        {
            string caption = "Windows";
            try
            {
                using (var s = new ManagementObjectSearcher("SELECT Caption, Version FROM Win32_OperatingSystem"))
                    foreach (ManagementObject o in s.Get())
                    {
                        string name = Convert.ToString(o["Caption"]).Trim(), release = ReleaseName(name);
                        caption = name + (release.Length > 0 ? " " + release : "") + " (" + Convert.ToString(o["Version"]) + BuildRevision() + ")";
                    }
            }
            catch (Exception) { }
            // Carte de la route par défaut d'abord (Hyper-V, WSL ou Docker Desktop passent sinon devant), IPv4 avant IPv6.
            var found = new List<KeyValuePair<int, string>>();
            foreach (var nic in NetworkInterface.GetAllNetworkInterfaces())
            {
                if (nic.OperationalStatus != OperationalStatus.Up || nic.NetworkInterfaceType == NetworkInterfaceType.Loopback) continue;
                var props = nic.GetIPProperties();
                bool routed = props.GatewayAddresses.Any(g => !g.Address.Equals(IPAddress.Any) && !g.Address.Equals(IPAddress.IPv6Any));
                foreach (var a in props.UnicastAddresses)
                {
                    var ip = a.Address;
                    if (IPAddress.IsLoopback(ip) || ip.IsIPv6LinkLocal || ip.ToString().StartsWith("169.254.")) continue;
                    found.Add(new KeyValuePair<int, string>((routed ? 0 : 2) + (ip.AddressFamily == AddressFamily.InterNetwork ? 0 : 1), ip.ToString().Split('%')[0]));
                }
            }
            var addresses = found.OrderBy(f => f.Key).Select(f => f.Value).Take(16).ToList();
            var networks = new List<string>();
            var cards = NetworkCards(networks);
            return new Dictionary<string, object> {
                { "hostname", Environment.MachineName.ToLowerInvariant() }, { "agent_version", Version },
                { "addresses", addresses }, { "trust", TrustSha() }, { "cards", cards }, { "networks", networks.Take(16).ToList() }, { "wake_error", wakeError },
                { "interfaces", Interfaces() },
                { "os", new Dictionary<string, object> { { "family", "windows" }, { "name", caption } } }, { "wazuh", WazuhInfo() },
                { "boot", BootTime() } };
        }

        // Instant de démarrage du poste (secondes Unix), à chaque contact : le serveur sait qu'un redémarrage a eu lieu dès
        // que le poste revient, au lieu de le croire en cours jusqu'à la fin de son délai de garde.
        static long BootTime()
        {
            return (long)((DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds - GetTickCount64() / 1000.0);
        }

        static readonly Regex VirtualNic = new Regex("virtual|vpn|tap-|wintun|wireguard|tailscale|zerotier|bluetooth|npcap|loopback|wsl|^vethernet", RegexOptions.IgnoreCase);
        static readonly Regex WakeMac = new Regex("^[0-9a-f]{2}(:[0-9a-f]{2}){5}$");

        // Cartes physiques (Ethernet, Wi-Fi), branchées ou non : le réveil à distance dépend de ce qu'elles sont à l'extinction.
        static List<Dictionary<string, object>> NetworkCards(List<string> networks)
        {
            var wake = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            var usb = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            try
            {
                // MSFT_NetAdapterPowerManagementSettingData.WakeOnMagicPacket : 0 non géré, 1 désactivé, 2 activé, 3 inactif.
                using (var s = new ManagementObjectSearcher(@"root\StandardCimv2", "SELECT Name, WakeOnMagicPacket FROM MSFT_NetAdapterPowerManagementSettingData"))
                    foreach (ManagementObject o in s.Get())
                    {
                        uint state = Convert.ToUInt32(o["WakeOnMagicPacket"]);
                        wake[Convert.ToString(o["Name"])] = state == 2 ? "on" : state == 0 ? "none" : "off";
                    }
            }
            catch (Exception) { }
            try
            {
                using (var s = new ManagementObjectSearcher("SELECT GUID, PNPDeviceID FROM Win32_NetworkAdapter WHERE GUID IS NOT NULL"))
                    foreach (ManagementObject o in s.Get())
                        if (Convert.ToString(o["PNPDeviceID"]).StartsWith("USB\\", StringComparison.OrdinalIgnoreCase)) usb.Add(Convert.ToString(o["GUID"]));
            }
            catch (Exception) { }
            var cards = new List<Dictionary<string, object>>();
            foreach (var nic in NetworkInterface.GetAllNetworkInterfaces())
            {
                var type = nic.NetworkInterfaceType;
                bool wifi = type == NetworkInterfaceType.Wireless80211;
                bool wired = type == NetworkInterfaceType.Ethernet || type == NetworkInterfaceType.Ethernet3Megabit || type == NetworkInterfaceType.FastEthernetFx
                    || type == NetworkInterfaceType.FastEthernetT || type == NetworkInterfaceType.GigabitEthernet;
                if ((!wifi && !wired) || VirtualNic.IsMatch(nic.Name + " " + nic.Description)) continue;
                var bytes = nic.GetPhysicalAddress().GetAddressBytes();
                if (bytes.Length != 6) continue;
                bool up = nic.OperationalStatus == OperationalStatus.Up;
                var addresses = new List<string>();
                if (up)
                    foreach (var a in nic.GetIPProperties().UnicastAddresses)
                        if (a.Address.AddressFamily == AddressFamily.InterNetwork && !a.Address.ToString().StartsWith("169.254."))
                            addresses.Add(a.Address + "/" + a.PrefixLength);
                networks.AddRange(addresses);
                string state;
                if (!wake.TryGetValue(nic.Name, out state)) state = "";
                cards.Add(new Dictionary<string, object> {
                    { "name", nic.Name }, { "mac", string.Join(":", bytes.Select(b => b.ToString("x2"))) }, { "kind", wifi ? "wifi" : "ethernet" },
                    { "up", up }, { "usb", usb.Contains(nic.Id) }, { "wol", wifi ? "" : state }, { "networks", addresses } });
            }
            return cards.Take(16).ToList();
        }

        static readonly Regex TunnelNic = new Regex("tailscale|wireguard|wintun|tap-|openvpn|zerotier|vpn|fortinet|globalprotect|pangp|anyconnect|cisco", RegexOptions.IgnoreCase);
        static readonly Regex HostOnlyNic = new Regex("hyper-v|virtualbox|vmware|docker|wsl|^vethernet|npcap|loopback|bluetooth", RegexOptions.IgnoreCase);

        // Cartes en service et leurs adresses (avec la longueur du préfixe), pour que loco reconnaisse le réseau local, Tailscale ou
        // un autre VPN, les cartes virtuelles (Hyper-V, WSL, VirtualBox) et les données mobiles. IPv6 temporaires (vie privée) signalées.
        static List<Dictionary<string, object>> Interfaces()
        {
            var found = new List<Dictionary<string, object>>();
            try
            {
                foreach (var nic in NetworkInterface.GetAllNetworkInterfaces())
                {
                    if (nic.OperationalStatus != OperationalStatus.Up || nic.NetworkInterfaceType == NetworkInterfaceType.Loopback) continue;
                    var addresses = new List<string>();
                    var temporary = new List<string>();
                    var props = nic.GetIPProperties();
                    bool routed = props.GatewayAddresses.Any(g => !g.Address.Equals(IPAddress.Any) && !g.Address.Equals(IPAddress.IPv6Any));
                    foreach (var a in props.UnicastAddresses)
                    {
                        var ip = a.Address;
                        if (IPAddress.IsLoopback(ip) || ip.IsIPv6LinkLocal || ip.ToString().StartsWith("169.254.")) continue;
                        string text = ip.ToString().Split('%')[0];
                        int prefix = 0;
                        try { prefix = a.PrefixLength; } catch (Exception) { }
                        addresses.Add(prefix > 0 ? text + "/" + prefix : text);
                        try { if (ip.AddressFamily == AddressFamily.InterNetworkV6 && a.SuffixOrigin == SuffixOrigin.Random) temporary.Add(text); } catch (Exception) { }
                        if (addresses.Count >= 16) break;
                    }
                    if (addresses.Count == 0) continue;
                    string label = nic.Name + " " + nic.Description, kind = "";
                    var type = nic.NetworkInterfaceType;
                    if (TunnelNic.IsMatch(label) || type == NetworkInterfaceType.Tunnel) kind = "tunnel";
                    else if (HostOnlyNic.IsMatch(label) && !routed) kind = "virtual";     // vEthernet d'un commutateur externe Hyper-V : la vraie carte
                    else if (type == NetworkInterfaceType.Wireless80211) kind = "wifi";
                    else if (type == NetworkInterfaceType.Wwanpp || type == NetworkInterfaceType.Wwanpp2 || type == NetworkInterfaceType.Ppp) kind = "mobile";
                    else if (type == NetworkInterfaceType.Ethernet || type == NetworkInterfaceType.GigabitEthernet || type == NetworkInterfaceType.FastEthernetT
                             || type == NetworkInterfaceType.FastEthernetFx || type == NetworkInterfaceType.Ethernet3Megabit) kind = "ethernet";
                    found.Add(new Dictionary<string, object> { { "name", nic.Name }, { "type", kind }, { "addresses", addresses }, { "temporary", temporary } });
                    if (found.Count >= 16) break;
                }
            }
            catch (Exception) { }
            return found;
        }

        static string wakeError = "";
        static DateTime wakeTried = DateTime.MinValue;
        static bool wakeTriedFor;

        // Réveil demandé depuis le portail. Sous Windows le réglage persiste, et la commande peut relancer la carte : une tentative par jour au plus.
        static void ApplyWake(Dictionary<string, object> answer)
        {
            object v;
            if (!answer.TryGetValue("wake", out v) || !(v is Dictionary<string, object>)) { wakeError = ""; return; }
            bool enabled = Convert.ToBoolean(((Dictionary<string, object>)v)["enabled"]);
            var todo = NetworkCards(new List<string>()).Where(c => Convert.ToString(c["kind"]) == "ethernet" && Convert.ToString(c["wol"]) == (enabled ? "off" : "on")).ToList();
            if (todo.Count == 0) { wakeError = ""; wakeTried = DateTime.MinValue; return; }
            if (enabled == wakeTriedFor && (DateTime.UtcNow - wakeTried).TotalHours < 24) return;
            wakeTried = DateTime.UtcNow;
            wakeTriedFor = enabled;
            var errors = new List<string>();
            foreach (var card in todo)
            {
                string name = Convert.ToString(card["name"]), output;
                string script = "Set-NetAdapterPowerManagement -Name '" + name.Replace("'", "''") + "' -WakeOnMagicPacket " + (enabled ? "Enabled" : "Disabled") + " -ErrorAction Stop";
                string encoded = Convert.ToBase64String(Encoding.Unicode.GetBytes(script));
                if (RunCapture("powershell.exe", "-NoProfile -NonInteractive -EncodedCommand " + encoded, 90, out output) != 0)
                    errors.Add(name + " : " + (output ?? "").Trim());
            }
            string all = string.Join(" ; ", errors);
            wakeError = all.Length > 200 ? all.Substring(0, 200) : all;
        }

        // Diffuse des paquets magiques pour des postes éteints voisins, seulement sur un réseau de ce poste.
        static bool RelayWake(Dictionary<string, object> cmd, out string output)
        {
            object value;
            var order = cmd.TryGetValue("wake", out value) ? value as Dictionary<string, object> : null;
            string broadcast = order != null && order.ContainsKey("broadcast") ? Convert.ToString(order["broadcast"]) : "";
            var macs = new List<string>();
            if (order != null && order.ContainsKey("macs") && order["macs"] is IEnumerable)
                foreach (object one in (IEnumerable)order["macs"])
                    if (WakeMac.IsMatch(Convert.ToString(one)) && macs.Count < 64) macs.Add(Convert.ToString(one));
            IPAddress source = null;
            foreach (var nic in NetworkInterface.GetAllNetworkInterfaces())
            {
                if (nic.OperationalStatus != OperationalStatus.Up) continue;
                foreach (var a in nic.GetIPProperties().UnicastAddresses)
                {
                    if (a.Address.AddressFamily != AddressFamily.InterNetwork || a.IPv4Mask == null) continue;
                    byte[] ip = a.Address.GetAddressBytes(), mask = a.IPv4Mask.GetAddressBytes(), edge = new byte[4];
                    for (int i = 0; i < 4; i++) edge[i] = (byte)(ip[i] | ~mask[i]);
                    if (new IPAddress(edge).ToString() == broadcast) source = a.Address;
                }
            }
            if (source == null || macs.Count == 0)
            {
                output = Lang.T("Ce poste n'est plus sur ce réseau, ou l'adresse à réveiller est invalide.", "This machine is no longer on this network, or the address to wake is invalid.",
                                "Este equipo ya no está en esta red, o la dirección que despertar no es válida.");
                return false;
            }
            using (var udp = new UdpClient(new IPEndPoint(source, 0)))
            {
                udp.EnableBroadcast = true;
                foreach (string mac in macs)
                {
                    var packet = new byte[102];
                    for (int i = 0; i < 6; i++) packet[i] = 0xff;
                    var parts = mac.Split(':');
                    for (int i = 0; i < 96; i++) packet[6 + i] = Convert.ToByte(parts[i % 6], 16);
                    foreach (string target in new[] { broadcast, "255.255.255.255" })
                        for (int round = 0; round < 3; round++) udp.Send(packet, packet.Length, target, 9);
                }
            }
            output = Lang.T("Paquet de réveil envoyé depuis ", "Wake packet sent from ", "Paquete de activación enviado desde ") + source + " (" + string.Join(", ", macs) + ").";
            return true;
        }

        static List<Dictionary<string, object>> InstalledApps()
        {
            var apps = new List<Dictionary<string, object>>();
            var seen = new HashSet<string>();
            foreach (var view in new[] { RegistryView.Registry64, RegistryView.Registry32 })
            {
                using (var root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, view).OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"))
                {
                    if (root == null) continue;
                    foreach (string name in root.GetSubKeyNames())
                    {
                        using (var k = root.OpenSubKey(name))
                        {
                            var display = k == null ? null : k.GetValue("DisplayName") as string;
                            if (string.IsNullOrEmpty(display) || Convert.ToString(k.GetValue("SystemComponent")) == "1" || k.GetValue("ParentKeyName") != null) continue;
                            string version = Convert.ToString(k.GetValue("DisplayVersion") ?? "");
                            if (!seen.Add(display + "|" + version)) continue;
                            apps.Add(new Dictionary<string, object> { { "name", display }, { "version", version },
                                { "publisher", Convert.ToString(k.GetValue("Publisher") ?? "") } });
                        }
                    }
                }
            }
            return apps;
        }

        static bool RebootRequired()
        {
            try
            {
                dynamic info = Activator.CreateInstance(Type.GetTypeFromProgID("Microsoft.Update.SystemInfo"));
                if ((bool)info.RebootRequired) return true;
            }
            catch (Exception) { }
            using (var k = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending"))
                return k != null;
        }

        static dynamic NewSession()
        {
            dynamic session = Activator.CreateInstance(Type.GetTypeFromProgID("Microsoft.Update.Session"));
            session.ClientApplicationID = "loco-client";
            return session;
        }

        static bool IsSecurity(dynamic u)
        {
            string sev = Convert.ToString(u.MsrcSeverity);
            if (sev == "Critical" || sev == "Important") return true;
            foreach (dynamic c in u.Categories)
                if (string.Equals(Convert.ToString(c.CategoryID), SecurityCategory, StringComparison.OrdinalIgnoreCase)) return true;
            return false;
        }

        static bool IsUpgrade(dynamic u)
        {
            try
            {
                foreach (dynamic c in u.Categories)
                    if (string.Equals(Convert.ToString(c.CategoryID), UpgradesCategory, StringComparison.OrdinalIgnoreCase)) return true;
            }
            catch (Exception) { }
            return false;
        }

        static readonly Regex UpgradeVersion = new Regex(@"\b(\d{2}H\d)\b", RegexOptions.IgnoreCase);

        // Nouvelle version de Windows proposée par Windows Update, pour l'inventaire : la plus récente s'il y en a plusieurs.
        static Dictionary<string, object> ReleaseEntry(dynamic u)
        {
            string title = Convert.ToString(u.Title);
            Match m = UpgradeVersion.Match(title);
            return new Dictionary<string, object> { { "kind", "windows" }, { "name", title }, { "id", Convert.ToString(u.Identity.UpdateID) },
                { "version", m.Success ? m.Groups[1].Value.ToUpperInvariant() : "" } };
        }

        static bool IsDriver(dynamic u)
        {
            try { return Convert.ToInt32(u.Type) == 2; }    // UpdateType : 1 = logiciel, 2 = pilote
            catch (Exception) { return false; }
        }

        // Logiciels ET pilotes manquants : les pilotes (carte graphique NVIDIA/AMD, chipset…) distribués par Windows Update
        // sont de type « Driver », exclus d'une recherche « Type='Software' ». On les ajoute pour qu'ils soient vus et posés.
        const string UpdateCriteria = "IsInstalled=0 and IsHidden=0 and (Type='Software' or Type='Driver')";
        // Certains postes (build récente, pilotes désactivés par stratégie, source WU redirigée…) refusent le critère
        // « Driver » avec 0x80240032 (WU_E_INVALID_CRITERIA). On retombe alors sur les logiciels seuls, pour inventorier
        // et poser quand même les mises à jour logicielles au lieu de ne rien remonter.
        const string UpdateCriteriaSoftware = "IsInstalled=0 and IsHidden=0 and Type='Software'";

        // Pannes de liaison : la recherche comme le téléchargement de Windows Update passent par WinHTTP, donc par le
        // proxy posé sur le poste. Ces codes disent « je n'ai pas pu parler à la source », jamais « la mise à jour est
        // mauvaise » : ils méritent une reprise, puis un message qui nomme le chemin réseau à vérifier.
        static bool UpdateLinkDown(int hresult)
        {
            switch (unchecked((uint)hresult))
            {
                case 0x80072EFE:        // liaison coupée au milieu (ERROR_INTERNET_CONNECTION_ABORTED)
                case 0x80072EFF:        // liaison rompue
                case 0x80072EE2:        // délai dépassé
                case 0x80072EE7:        // nom introuvable
                case 0x80072EFD:        // connexion impossible
                case 0x80072F19:        // couche TLS refusée
                case 0x80072F8F:        // négociation TLS refusée (certificat remplacé par une inspection TLS, horloge)
                case 0x80072F7D:        // canal sécurisé en erreur
                case 0x80072F78:        // réponse qui n'est pas celle d'un serveur (page d'un portail ou d'un filtre)
                case 0x80190193:        // refusé par un intermédiaire (403)
                case 0x80244017:        // refusé (HTTP 401) : ce que rend Windows Update quand un proxy refuse CONNECT (mesuré)
                case 0x80244018:        // refusé (HTTP 403) : proxy ou filtre qui bloque Windows Update
                case 0x8024401B:        // le proxy demande une authentification (407)
                case 0x8024401C:        // délai dépassé (408)
                case 0x80244021:        // intermédiaire en erreur (502)
                case 0x8024402C:        // le proxy ne répond pas
                case 0x80244023:        // intermédiaire hors délai (504)
                case 0x80244022: return true;   // intermédiaire indisponible (503)
                default: return false;
            }
        }

        // Certificat du serveur refusé : ce n'est pas la liaison qui casse, c'est un équipement qui présente son propre
        // certificat (inspection TLS : 0x800B0109 mesuré derrière un faux pare-feu de labo) ou une horloge fausse. Pas de
        // reprise, mais le même diagnostic, qui nomme l'émetteur du certificat présenté.
        static bool UpdateTrustBroken(int hresult)
        {
            switch (unchecked((uint)hresult))
            {
                case 0x800B0109:        // racine non approuvée
                case 0x800B010A:        // chaîne incomplète
                case 0x800B0101:        // certificat expiré ou pas encore valide (horloge)
                case 0x800B010F:        // nom du certificat qui ne correspond pas
                case 0x80096004: return true;   // signature du certificat invalide
                default: return false;
            }
        }

        static dynamic SearchOnce(dynamic searcher)
        {
            try { return searcher.Search(UpdateCriteria); }
            catch (Exception e)
            {
                if (unchecked((uint)e.HResult) != 0x80240032) throw;   // seule l'erreur « critère invalide » déclenche le repli
                return searcher.Search(UpdateCriteriaSoftware);
            }
        }

        // Recherche des mises à jour, avec deux reprises quand la liaison casse : un proxy qui vient d'être posé, un
        // cache qui redémarre ou une coupure de quelques secondes ne doivent pas faire échouer toute la mise à jour.
        static readonly int[] UpdateRetryWaits = { 3000, 15000 };

        static dynamic SearchUpdates(dynamic searcher)
        {
            try { return SearchWithRetries(searcher); }
            catch (Exception e)
            {
                if (!UpdateLinkDown(e.HResult) && !UpdateTrustBroken(e.HResult)) throw;
                WuDiagnose();               // peut écarter le proxy de loco s'il coupait ce que le direct laisse passer
                if (!wuWentDirect) throw;
                wuWentDirect = false;
                Log(Lang.T("Windows Update : nouvel essai en direct", "Windows Update: retrying directly", "Windows Update: nuevo intento en directo"));
                return SearchOnce(searcher);
            }
        }

        static dynamic SearchWithRetries(dynamic searcher)
        {
            for (int attempt = 0; ; attempt++)
            {
                try { return SearchOnce(searcher); }
                catch (Exception e)
                {
                    if (attempt >= UpdateRetryWaits.Length || !UpdateLinkDown(e.HResult)) throw;
                    Log(Lang.T("Windows Update : liaison coupée (0x", "Windows Update: connection dropped (0x", "Windows Update: conexión cortada (0x")
                        + unchecked((uint)e.HResult).ToString("X8") + Lang.T("), nouvelle tentative", "), retrying", "), nuevo intento"));
                    Thread.Sleep(UpdateRetryWaits[attempt]);
                }
            }
        }

        // ===== Diagnostic de la liaison avec Windows Update =====
        // Ce que font les outils de dépannage de Microsoft, en automatique et avec le compte du service (SYSTEM) : quel
        // proxy WinHTTP Windows Update utilise, où le DNS envoie ses serveurs, si la connexion aboutit, et QUI présente
        // le certificat — un pare-feu qui inspecte le HTTPS remplace celui de Microsoft, et Windows Update, qui épingle
        // ses certificats, coupe alors la liaison (0x80072EFE, 0x80072F8F). Le rapport nomme ce qui casse au lieu de
        // « vérifiez l'accès Internet » (un navigateur peut très bien sortir quand Windows Update ne le peut pas).
        // fe2cr : premier serveur que Windows Update contacte pour sa recherche (Windows 11, vu dans le journal d'un proxy
        // de loco) ; fe3cr et slscr : métadonnées et services. Une connexion réussie ne suffit pas : une requête est
        // échangée, car un pare-feu qui reconnaît le trafic peut le couper juste après la négociation TLS.
        static readonly string[] WuProbeHosts = { "fe2cr.update.microsoft.com", "fe3cr.delivery.mp.microsoft.com", "slscr.update.microsoft.com" };
        static string wuDiagnosis;
        static DateTime wuDiagnosisAt = DateTime.MinValue;
        static volatile string agentServer = "";      // adresse du serveur loco, pour reconnaître son proxy et ses adresses
        static bool wuWentDirect;                      // le diagnostic vient de retirer le proxy de loco qui coupait la liaison
        // Proxy de loco mis de côté sur ce poste parce qu'il coupait Windows Update alors que le direct passe : il n'est
        // pas reposé avant WuProxyBypassHours (puis l'est de nouveau, et le diagnostic tranche encore s'il casse).
        static readonly string WuProxyBypassMarker = Path.Combine(Root, "winhttp-proxy-bypass");
        const int WuProxyBypassHours = 24;

        // « loco-client.exe wu-diagnose » (compte SYSTEM ou administrateur) : le même diagnostic à la demande, qui ne
        // change rien sur le poste (le proxy de loco n'est pas retiré).
        public static string DiagnoseWindowsUpdate()
        {
            var conf = ReadJson(ConfigPath);
            if (conf != null) agentServer = Str(conf, "server");
            string proxy = WinHttpProxy();
            return Lang.T("Proxy WinHTTP : ", "WinHTTP proxy: ", "Proxy WinHTTP: ") + (proxy == "" ? Lang.T("aucun (accès direct)", "none (direct access)", "ninguno (acceso directo)") : proxy)
                + "\n" + WuDiagnoseNow(false);
        }

        static string WuDiagnose()
        {
            if (wuDiagnosis != null && (DateTime.UtcNow - wuDiagnosisAt).TotalMinutes < 10) return wuDiagnosis;
            string found;
            try { found = WuDiagnoseNow(true); }
            catch (Exception e) { found = ""; Log(Lang.T("diagnostic Windows Update impossible : ", "Windows Update diagnosis failed: ", "diagnóstico de Windows Update imposible: ") + e.Message); }
            wuDiagnosis = found;
            wuDiagnosisAt = DateTime.UtcNow;
            return found;
        }

        static string WuDiagnoseNow(bool heal)
        {
            string proxy = WinHttpProxy();
            bool locoProxy = proxy != "" && (File.Exists(WuProxyMarker) || IsLocoProxy(proxy));
            string cause = "", issuer;
            foreach (string host in WuProbeHosts)
            {
                cause = ProbeWu(host, proxy, out issuer);
                if (cause != "") break;
            }
            string path = proxy == "" ? Lang.T("en direct", "directly", "directamente")
                : (locoProxy ? Lang.T("par le proxy de loco ", "through loco's proxy ", "por el proxy de loco ")
                             : Lang.T("par le proxy WinHTTP ", "through the WinHTTP proxy ", "por el proxy WinHTTP ")) + proxy;
            if (cause == "")
                return Lang.T("au moment du diagnostic, le poste joignait bien Microsoft (" + path + ") : coupure passagère, ou Windows Update à réinitialiser (script intégré « Réinitialiser Windows Update »).",
                              "when diagnosed, the machine did reach Microsoft (" + path + "): a passing outage, or Windows Update needs a reset (built-in script \"Réinitialiser Windows Update\").",
                              "en el diagnóstico, el equipo sí alcanzaba Microsoft (" + path + "): corte pasajero, o Windows Update por restablecer (script integrado «Réinitialiser Windows Update»).");
            if (proxy == "") return cause + ".";
            // Par le proxy, ça casse : et en direct ?
            string direct = "", ignored;
            foreach (string host in WuProbeHosts)
            {
                direct = ProbeWu(host, "", out ignored);
                if (direct != "") break;
            }
            if (direct == "" && locoProxy && !heal)
                return Lang.T("le proxy de loco " + proxy + " coupe la liaison (" + cause + ") alors que le poste joint Microsoft en direct.",
                              "loco's proxy " + proxy + " cuts the connection (" + cause + ") while the machine reaches Microsoft directly.",
                              "el proxy de loco " + proxy + " corta la conexión (" + cause + ") mientras el equipo alcanza Microsoft directamente.");
            if (direct == "" && locoProxy)
            {
                // Le proxy de loco casse Windows Update alors que le poste sort en direct : Windows Update passe en direct
                // tout de suite (la recherche est relancée), le proxy est reposé plus tard.
                try { File.WriteAllText(WuProxyBypassMarker, DateTime.UtcNow.ToString("o") + "\n" + cause); } catch (Exception) { }
                ClearWuProxy(Lang.T("il coupait Windows Update, qui passe en direct", "it was cutting Windows Update off, which now goes direct", "cortaba Windows Update, que pasa a directo"));
                wuWentDirect = WinHttpProxy() == "";
                return Lang.T("le proxy de loco " + proxy + " coupait la liaison (" + cause + ") alors que le poste joint Microsoft en direct : Windows Update passe en direct pendant " + WuProxyBypassHours + " h.",
                              "loco's proxy " + proxy + " was cutting the connection (" + cause + ") while the machine reaches Microsoft directly: Windows Update goes direct for " + WuProxyBypassHours + " h.",
                              "el proxy de loco " + proxy + " cortaba la conexión (" + cause + ") mientras el equipo alcanza Microsoft directamente: Windows Update pasa a directo durante " + WuProxyBypassHours + " h.");
            }
            if (direct == "")
                return cause + Lang.T(" ; en direct, le poste joint bien Microsoft : le proxy WinHTTP du poste est à revoir (netsh winhttp show proxy).",
                                      "; directly, the machine does reach Microsoft: review the machine's WinHTTP proxy (netsh winhttp show proxy).",
                                      "; en directo, el equipo sí alcanza Microsoft: revise el proxy WinHTTP del equipo (netsh winhttp show proxy).");
            return cause + " (" + path + Lang.T(" ; en direct non plus : ", "; directly neither: ", "; en directo tampoco: ") + direct + ").";
        }

        // Proxy WinHTTP du poste (« hôte:port »), vide en accès direct. Lu dans le registre où netsh l'écrit
        // (WinHttpSettings), sans dépendre de la langue de netsh.
        static string WinHttpProxy()
        {
            try
            {
                using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64)
                           .OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Internet Settings\Connections"))
                {
                    var bin = k == null ? null : k.GetValue("WinHttpSettings") as byte[];
                    if (bin == null || bin.Length < 16) return "";
                    int flags = BitConverter.ToInt32(bin, 8), length = BitConverter.ToInt32(bin, 12);
                    if ((flags & 2) == 0 || length <= 0 || 16 + length > bin.Length) return "";
                    string list = Encoding.ASCII.GetString(bin, 16, length).Trim();
                    // « http=hôte:port;https=hôte:port » : Windows Update passe par l'entrée https.
                    string chosen = "";
                    foreach (string part in list.Split(';'))
                    {
                        string p = part.Trim();
                        if (p.StartsWith("https=", StringComparison.OrdinalIgnoreCase)) { chosen = p.Substring(6); break; }
                        if (chosen == "") chosen = p.IndexOf('=') >= 0 ? p.Substring(p.IndexOf('=') + 1) : p;
                    }
                    int scheme = chosen.IndexOf("://", StringComparison.Ordinal);
                    return (scheme >= 0 ? chosen.Substring(scheme + 3) : chosen).Trim().TrimEnd('/');
                }
            }
            catch (Exception) { }
            return "";
        }

        static bool SplitHostPort(string value, out string host, out int port)
        {
            host = value;
            port = 80;
            int colon = value.LastIndexOf(':');
            int parsed;
            if (colon > 0 && value.IndexOf(']') < colon && int.TryParse(value.Substring(colon + 1), out parsed)) { host = value.Substring(0, colon); port = parsed; }
            host = host.Trim('[', ']');
            return host != "" && port > 0 && port < 65536;
        }

        static IPAddress[] LocoAddresses()
        {
            Uri server;
            if (!Uri.TryCreate(agentServer, UriKind.Absolute, out server)) return new IPAddress[0];
            try { return Dns.GetHostAddresses(server.Host); } catch (Exception) { return new IPAddress[0]; }
        }

        // Le proxy WinHTTP du poste est-il celui de loco ? Le marqueur le dit d'ordinaire ; sans lui (perdu, ou posé
        // par un agent plus ancien), son adresse le dit : celle du serveur loco.
        static bool IsLocoProxy(string proxy)
        {
            string host; int port;
            if (proxy == "" || !SplitHostPort(proxy, out host, out port)) return false;
            Uri server;
            if (Uri.TryCreate(agentServer, UriKind.Absolute, out server) && string.Equals(host, server.Host, StringComparison.OrdinalIgnoreCase)) return true;
            IPAddress ip;
            if (!IPAddress.TryParse(host, out ip)) return false;
            foreach (var a in LocoAddresses()) if (a.Equals(ip)) return true;
            return false;
        }

        static bool IsPrivate(IPAddress a)
        {
            if (IPAddress.IsLoopback(a)) return true;
            if (a.AddressFamily == AddressFamily.InterNetworkV6) return a.IsIPv6LinkLocal || a.IsIPv6SiteLocal || (a.GetAddressBytes()[0] & 0xFE) == 0xFC;
            byte[] b = a.GetAddressBytes();
            return b[0] == 10 || (b[0] == 172 && b[1] >= 16 && b[1] <= 31) || (b[0] == 192 && b[1] == 168) || (b[0] == 169 && b[1] == 254);
        }

        // Réponse d'un proxy à CONNECT, jusqu'à la ligne vide (8 Ko au plus).
        static string ReadHead(Stream stream)
        {
            var head = new StringBuilder();
            var buffer = new byte[1];
            while (head.Length < 8192 && stream.Read(buffer, 0, 1) == 1)
            {
                head.Append((char)buffer[0]);
                if (head.Length >= 4 && head.ToString(head.Length - 4, 4) == "\r\n\r\n") break;
            }
            return head.ToString();
        }

        // Connexion de test vers « host » (port 443), directe ou par le proxy, comme Windows Update la ferait. Rend la
        // cause lisible, ou "" quand le poste parle bien à Microsoft (issuer : émetteur du certificat présenté).
        static string ProbeWu(string host, string proxy, out string issuer)
        {
            issuer = "";
            string proxyHost = "";
            int proxyPort = 0;
            string redirect = "";
            if (proxy != "" && !SplitHostPort(proxy, out proxyHost, out proxyPort)) proxy = "";
            if (proxy == "")
            {
                IPAddress[] addresses;
                try { addresses = Dns.GetHostAddresses(host); }
                catch (Exception)
                {
                    return Lang.T("le nom " + host + " ne se résout pas (DNS du poste)", "the name " + host + " does not resolve (machine's DNS)", "el nombre " + host + " no se resuelve (DNS del equipo)");
                }
                // Redirection DNS : loco relaie par leur nom (SNI) les domaines de sa liste ; elle n'est mise en cause que
                // si la connexion échoue vraiment par ce chemin.
                var loco = LocoAddresses();
                foreach (var a in addresses)
                {
                    if (loco.Contains(a))
                        redirect = Lang.T("le DNS du poste envoie " + host + " vers loco (" + a + "), qui ne le relaie pas : retirez ce nom de la redirection DNS, ou ajoutez-le aux domaines de la page Windows Update de loco",
                                          "the machine's DNS sends " + host + " to loco (" + a + "), which does not relay it: remove this name from the DNS redirection, or add it to the domains on loco's Windows Update page",
                                          "el DNS del equipo envía " + host + " a loco (" + a + "), que no lo retransmite: quite este nombre de la redirección DNS, o añádalo a los dominios de la página Windows Update de loco");
                    else if (IsPrivate(a))
                        redirect = Lang.T("le DNS du poste envoie " + host + " vers une adresse privée (" + a + ") : redirection DNS à vérifier",
                                          "the machine's DNS sends " + host + " to a private address (" + a + "): check the DNS redirection",
                                          "el DNS del equipo envía " + host + " a una dirección privada (" + a + "): revise la redirección DNS");
                    if (redirect != "") break;
                }
            }
            string found = ProbeTls(host, proxy, proxyHost, proxyPort, out issuer);
            return found != "" && redirect != "" ? redirect : found;
        }

        static string ProbeTls(string host, string proxy, string proxyHost, int proxyPort, out string issuer)
        {
            issuer = "";
            string viaProxy = Lang.T("le proxy WinHTTP ", "the WinHTTP proxy ", "el proxy WinHTTP ") + proxy;
            using (var client = new TcpClient())
            {
                bool connected;
                try { connected = (proxy == "" ? client.ConnectAsync(host, 443) : client.ConnectAsync(proxyHost, proxyPort)).Wait(6000) && client.Connected; }
                catch (Exception) { connected = false; }
                if (!connected)
                    return proxy == ""
                        ? Lang.T("connexion impossible vers " + host + ":443 : un pare-feu bloque la sortie HTTPS du poste", "cannot connect to " + host + ":443: a firewall blocks the machine's outgoing HTTPS", "conexión imposible a " + host + ":443: un cortafuegos bloquea la salida HTTPS del equipo")
                        : viaProxy + Lang.T(" ne répond pas", " does not answer", " no responde");
                var stream = client.GetStream();
                stream.ReadTimeout = stream.WriteTimeout = 8000;
                if (proxy != "")
                {
                    string head;
                    try
                    {
                        byte[] ask = Encoding.ASCII.GetBytes("CONNECT " + host + ":443 HTTP/1.1\r\nHost: " + host + ":443\r\n\r\n");
                        stream.Write(ask, 0, ask.Length);
                        head = ReadHead(stream);
                    }
                    catch (Exception) { head = ""; }
                    var status = Regex.Match(head, @"^HTTP/\d(?:\.\d)?\s+(\d{3})");
                    if (!status.Success) return viaProxy + Lang.T(" coupe la connexion sans répondre", " drops the connection without answering", " corta la conexión sin responder");
                    if (status.Groups[1].Value != "200")
                        return viaProxy + Lang.T(" refuse " + host + " (HTTP " + status.Groups[1].Value + ")", " refuses " + host + " (HTTP " + status.Groups[1].Value + ")", " rechaza " + host + " (HTTP " + status.Groups[1].Value + ")");
                }
                X509Certificate2 seen = null;
                SslPolicyErrors errors = SslPolicyErrors.None;
                bool handshake, answered = false;
                using (var ssl = new SslStream(stream, false, (sender, cert, chain, e) =>
                       {
                           if (cert != null) seen = new X509Certificate2(cert);
                           errors = e;
                           return true;            // on regarde le certificat, rien de sensible n'est échangé
                       }))
                {
                    try { ssl.AuthenticateAsClient(host, null, System.Security.Authentication.SslProtocols.Tls12, false); handshake = true; }
                    catch (Exception) { handshake = false; }
                    if (handshake)
                    {
                        // Une requête anodine : n'importe quelle réponse HTTP (404 compris) prouve que le chemin tient.
                        try
                        {
                            byte[] ask = Encoding.ASCII.GetBytes("HEAD / HTTP/1.1\r\nHost: " + host + "\r\nUser-Agent: loco-client\r\nConnection: close\r\n\r\n");
                            ssl.Write(ask, 0, ask.Length);
                            answered = Regex.IsMatch(ReadHead(ssl), @"^HTTP/\d(?:\.\d)?\s+\d{3}");
                        }
                        catch (Exception) { answered = false; }
                    }
                }
                if (seen != null) issuer = seen.Issuer;
                if (seen != null && issuer.IndexOf("Microsoft", StringComparison.OrdinalIgnoreCase) < 0)
                {
                    string name = issuer;
                    var cn = Regex.Match(issuer, @"CN=([^,]+)");
                    if (cn.Success) name = cn.Groups[1].Value.Trim();
                    return Lang.T("le certificat de " + host + " est émis par « " + name + " » et non par Microsoft : un équipement du réseau inspecte le HTTPS, ce que Windows Update refuse — exemptez *.update.microsoft.com, *.delivery.mp.microsoft.com et *.windowsupdate.com de l'inspection TLS",
                                  "the certificate of " + host + " is issued by \"" + name + "\", not Microsoft: a network device inspects HTTPS, which Windows Update refuses — exempt *.update.microsoft.com, *.delivery.mp.microsoft.com and *.windowsupdate.com from TLS inspection",
                                  "el certificado de " + host + " lo emite «" + name + "» y no Microsoft: un equipo de la red inspecciona el HTTPS, lo que Windows Update rechaza — excluya *.update.microsoft.com, *.delivery.mp.microsoft.com y *.windowsupdate.com de la inspección TLS");
                }
                if (!handshake || seen == null)
                    return Lang.T("la connexion vers " + host + " est coupée pendant la négociation TLS : un pare-feu ou un filtrage web coupe le HTTPS de Windows Update",
                                  "the connection to " + host + " is cut during the TLS handshake: a firewall or web filter cuts Windows Update's HTTPS",
                                  "la conexión a " + host + " se corta durante la negociación TLS: un cortafuegos o un filtrado web corta el HTTPS de Windows Update");
                if (errors != SslPolicyErrors.None)
                    return Lang.T("le certificat de Microsoft n'est pas validé pour " + host + " (" + errors + ") : horloge du poste ou certificats racines à vérifier",
                                  "Microsoft's certificate is not validated for " + host + " (" + errors + "): check the machine's clock or root certificates",
                                  "el certificado de Microsoft no se valida para " + host + " (" + errors + "): revise el reloj del equipo o los certificados raíz");
                if (!answered)
                    return Lang.T("la connexion vers " + host + " est coupée juste après la négociation TLS, sans réponse : un pare-feu qui reconnaît le trafic Windows Update (filtrage applicatif) le coupe",
                                  "the connection to " + host + " is cut right after the TLS handshake, with no answer: a firewall recognising Windows Update traffic (application filtering) cuts it",
                                  "la conexión a " + host + " se corta justo después de la negociación TLS, sin respuesta: un cortafuegos que reconoce el tráfico de Windows Update (filtrado de aplicaciones) la corta");
                return "";
            }
        }

        // Où regarder quand le poste n'arrive pas à joindre la source : ce que le diagnostic a trouvé, sinon le chemin
        // à vérifier (le proxy est nommé quand c'est loco qui l'a posé).
        static string LinkHint()
        {
            string pac = wuPacNote;
            if (pac != "") return " — " + pac + ".";
            string found = WuDiagnose();
            if (found != "") return " — " + found;
            if (File.Exists(WuProxyMarker))
                return Lang.T(" — ce poste sort par le proxy de loco : sur la page Windows Update, « Ce que le proxy relaie » doit être « Tout le trafic », et le port 3128 de loco doit être joignable depuis le poste.",
                              " — this machine goes out through loco's proxy: on the Windows Update page, \"What the proxy relays\" must be \"All traffic\", and loco's port 3128 must be reachable from the machine.",
                              " — este equipo sale por el proxy de loco: en la página Windows Update, «Lo que retransmite el proxy» debe ser «Todo el tráfico», y el puerto 3128 de loco debe ser alcanzable desde el equipo.");
            return Lang.T(" — accès Internet du poste (ou son proxy WinHTTP) à vérifier.",
                          " — check this machine's Internet access (or its WinHTTP proxy).",
                          " — compruebe el acceso a Internet del equipo (o su proxy WinHTTP).");
        }

        // Ce que le rapport dit d'une panne de Windows Update : « Exception de HRESULT : 0x80072EFE » ne sert à personne.
        static string UpdateFailure(Exception e)
        {
            string head = Lang.T("Windows Update : ", "Windows Update: ", "Windows Update: ");
            if (UpdateLinkDown(e.HResult))
                return head + Lang.T("liaison coupée avec la source des mises à jour", "connection to the update source dropped",
                                     "conexión cortada con el origen de actualizaciones")
                     + " (0x" + unchecked((uint)e.HResult).ToString("X8") + ")" + LinkHint();
            if (UpdateTrustBroken(e.HResult))
                return head + Lang.T("certificat de la source des mises à jour refusé", "the update source's certificate was refused",
                                     "certificado del origen de actualizaciones rechazado")
                     + " (0x" + unchecked((uint)e.HResult).ToString("X8") + ")" + LinkHint();
            string hint = UpdateHint(e.HResult);
            return head + e.Message + (hint == "" ? "" : " — " + hint);
        }

        static Dictionary<string, object> UpdateEntry(dynamic u)
        {
            var kbs = new List<string>();
            foreach (object kb in u.KBArticleIDs) kbs.Add("KB" + kb);
            return new Dictionary<string, object> { { "name", Convert.ToString(u.Title) },
                { "version", string.Join(" ", kbs) }, { "security", IsSecurity(u) }, { "driver", IsDriver(u) },
                { "id", Convert.ToString(u.Identity.UpdateID) }, { "pending_reboot", AwaitsReboot(u) } };
        }

        // Mise à jour déjà installée qui n'attend plus que le redémarrage de Windows : la recherche la rend encore « non
        // installée » jusque-là. Rien à installer, seulement à redémarrer (loco ne la compte plus à mettre à jour). Windows
        // le dit (RebootRequired), et l'agent se souvient de celles qu'il vient d'installer, jusqu'au prochain démarrage.
        static bool AwaitsReboot(dynamic u)
        {
            try { if ((bool)u.RebootRequired) return true; }
            catch (Exception) { }
            try { return AwaitingReboot().Contains(Convert.ToString(u.Identity.UpdateID)); }
            catch (Exception) { return false; }
        }

        static readonly string AwaitingRebootPath = Path.Combine(Root, "awaiting-reboot.json");

        // Identifiants des mises à jour installées par l'agent qui attendent le redémarrage — vides après un redémarrage.
        static HashSet<string> AwaitingReboot()
        {
            var ids = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var saved = ReadJson(AwaitingRebootPath);
            object boot, list;
            long then;
            if (saved == null || !saved.TryGetValue("boot", out boot) || !saved.TryGetValue("ids", out list)
                || !long.TryParse(Convert.ToString(boot), out then) || Math.Abs(then - BootTime()) > 120) return ids;
            if (list is ArrayList) foreach (object id in (ArrayList)list) ids.Add(Convert.ToString(id));
            return ids;
        }

        static void RememberAwaitingReboot(string id)
        {
            var ids = AwaitingReboot();
            if (!ids.Add(id)) return;
            try { SaveJson(AwaitingRebootPath, new Dictionary<string, object> { { "boot", BootTime() }, { "ids", ids.ToList() } }); }
            catch (Exception e) { Log("awaiting-reboot.json : " + e.Message); }
        }

        // ------------------------------------------------------------ mises à jour bloquées dans loco

        // Motifs reçus du serveur et mises à jour masquées par loco, gardés sur disque : un service qui redémarre refait
        // son inventaire avant son premier contact, et ne doit pas démasquer ce qui reste bloqué.
        static readonly string BlocksPath = Path.Combine(Root, "update-blocks.json");
        static List<string> blockPatterns;
        static List<Regex> blockRules;
        static HashSet<string> hiddenUpdates;

        static void SetBlockRules(List<string> patterns)
        {
            blockPatterns = patterns;
            blockRules = patterns.Select(p => new Regex("^" + string.Join(".*", p.Split('*').Select(Regex.Escape)) + "$",
                RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)).ToList();
        }

        static void LoadBlocks()
        {
            if (blockRules != null) return;
            var patterns = new List<string>();
            hiddenUpdates = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            try
            {
                if (File.Exists(BlocksPath))
                {
                    var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(BlocksPath));
                    foreach (object one in (data["patterns"] as IEnumerable) ?? new ArrayList()) patterns.Add(Convert.ToString(one));
                    foreach (object one in (data["hidden"] as IEnumerable) ?? new ArrayList()) hiddenUpdates.Add(Convert.ToString(one));
                }
            }
            catch (Exception e) { Log(Lang.T("blocages illisibles : ", "unreadable blocks: ", "bloqueos ilegibles: ") + e.Message); }
            SetBlockRules(patterns);
        }

        static void SaveBlocks()
        {
            try
            {
                File.WriteAllText(BlocksPath, new JavaScriptSerializer().Serialize(new Dictionary<string, object> {
                    { "patterns", blockPatterns }, { "hidden", hiddenUpdates.ToList() } }));
            }
            catch (Exception e) { Log(Lang.T("blocages non enregistrés : ", "blocks not saved: ", "bloqueos no guardados: ") + e.Message); }
        }

        // Réappliqués à chaque contact. Vrai si la liste a changé : l'inventaire suivant masque ou démasque ce qu'il faut.
        static bool ApplyUpdateBlocks(Dictionary<string, object> answer)
        {
            object v;
            if (!answer.TryGetValue("update_blocks", out v) || !(v is Dictionary<string, object>)) return false;   // serveur plus ancien : ne rien changer
            LoadBlocks();
            var patterns = new List<string>();
            object list;
            if (((Dictionary<string, object>)v).TryGetValue("patterns", out list) && list is IEnumerable)
                foreach (object one in (IEnumerable)list)
                {
                    string pattern = Convert.ToString(one);
                    if (pattern.Length > 0 && pattern.Length <= 200) patterns.Add(pattern);
                }
            if (patterns.SequenceEqual(blockPatterns)) return false;
            SetBlockRules(patterns);
            SaveBlocks();
            return true;
        }

        static bool IsBlocked(dynamic u)
        {
            LoadBlocks();
            if (blockRules.Count == 0) return false;
            var texts = new List<string>();
            texts.Add(Convert.ToString(u.Title));
            foreach (object kb in u.KBArticleIDs) texts.Add("KB" + kb);
            return texts.Any(text => blockRules.Any(rule => rule.IsMatch(text)));
        }

        // Masquée (comme l'outil « Afficher ou masquer des mises à jour » de Microsoft) : Windows ne l'installe plus seul.
        // Windows refuse de masquer certaines mises à jour imposées : loco ne les installe pas pour autant.
        static void HideUpdate(dynamic u)
        {
            try
            {
                string id = Convert.ToString(u.Identity.UpdateID);
                if (!(bool)u.IsHidden) u.IsHidden = true;
                if (hiddenUpdates.Add(id)) SaveBlocks();
            }
            catch (Exception e) { Log(Lang.T("mise à jour bloquée non masquée : ", "blocked update not hidden: ", "actualización bloqueada no ocultada: ") + e.Message); }
        }

        // Les masquées n'apparaissent plus dans la recherche habituelle : le portail doit les voir pour les signaler bloquées.
        // Celles qui ne sont plus bloquées sont rendues à Windows ; celles masquées à la main sur le poste ne sont jamais touchées.
        static void AddHiddenUpdates(dynamic searcher, List<Dictionary<string, object>> updates)
        {
            LoadBlocks();
            if (hiddenUpdates.Count == 0) return;
            try
            {
                var seen = new HashSet<string>(updates.Select(entry => Convert.ToString(entry["id"])), StringComparer.OrdinalIgnoreCase);
                var kept = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                dynamic hidden = searcher.Search("IsInstalled=0 and IsHidden=1");
                foreach (dynamic u in hidden.Updates)
                {
                    string id = Convert.ToString(u.Identity.UpdateID);
                    if (!hiddenUpdates.Contains(id)) continue;
                    if (IsBlocked(u)) kept.Add(id);
                    else u.IsHidden = false;
                    if (seen.Add(id)) updates.Add(UpdateEntry(u));
                }
                hiddenUpdates = kept;
                SaveBlocks();
            }
            catch (Exception e) { Log(Lang.T("mises à jour masquées illisibles : ", "cannot read hidden updates: ", "actualizaciones ocultas ilegibles: ") + e.Message); }
        }

        static void ReleaseHiddenUpdates()
        {
            LoadBlocks();
            if (hiddenUpdates.Count == 0) return;
            dynamic hidden = NewSession().CreateUpdateSearcher().Search("IsInstalled=0 and IsHidden=1");
            foreach (dynamic u in hidden.Updates)
                if (hiddenUpdates.Contains(Convert.ToString(u.Identity.UpdateID))) u.IsHidden = false;
        }

        // quick : juste après une action (mise à jour, installation…), pour rendre son résultat sans attendre. Windows
        // Update vient de relire son catalogue : la recherche se fait hors ligne, sur ce catalogue, en quelques secondes
        // au lieu d'une nouvelle recherche en ligne (souvent plusieurs minutes, pendant lesquelles loco affichait
        // encore « Mise à jour en cours »). Si elle échoue, la recherche en ligne prend le relais.
        static Dictionary<string, object> Inventory(bool quick = false)
        {
            var updates = new List<Dictionary<string, object>>();
            Dictionary<string, object> release = null;
            string error = "";
            try
            {
                dynamic searcher = NewSession().CreateUpdateSearcher();
                dynamic result = null;
                if (quick)
                    try { searcher.Online = false; result = SearchOnce(searcher); }
                    catch (Exception e) { Log(Lang.T("recherche hors ligne impossible, recherche en ligne : ", "offline search failed, searching online: ", "búsqueda sin conexión imposible, búsqueda en línea: ") + e.Message); }
                if (result == null)
                {
                    searcher = NewSession().CreateUpdateSearcher();
                    result = SearchUpdates(searcher);            // reprises des coupures de liaison comprises
                }
                foreach (dynamic u in result.Updates)
                {
                    if (IsUpgrade(u) && !IsBlocked(u))
                    {
                        var entry = ReleaseEntry(u);
                        if (release == null || string.CompareOrdinal(Convert.ToString(entry["version"]), Convert.ToString(release["version"])) > 0) release = entry;
                        continue;
                    }
                    updates.Add(UpdateEntry(u));
                    if (IsBlocked(u)) HideUpdate(u);
                }
                AddHiddenUpdates(searcher, updates);
            }
            catch (Exception e)
            {
                error = UpdateFailure(e);
                Log(error);
            }
            var inv = new Dictionary<string, object> { { "updates", updates }, { "apps", InstalledApps() },
                { "reboot_required", RebootRequired() }, { "error", error } };
            if (release != null) inv["release"] = release;
            string bypass = WuProxyBypassNote();
            if (bypass != "") inv["warning"] = bypass;
            // Caractéristiques et configuration matérielle (fiche du poste), comme l'agent Linux.
            try { inv["system"] = HardwareInfo.SystemInfo(); } catch (Exception e) { Log("caractéristiques : " + e.Message); }
            try { inv["hardware"] = HardwareInfo.Hardware(); } catch (Exception e) { Log("matériel : " + e.Message); }
            string note;
            List<Dictionary<string, object>> aside;
            inv["software"] = WingetInstalled(out note, out aside);
            if (note != "") inv["software_note"] = note;
            if (aside.Count > 0) inv["software_aside"] = aside;      // mis de côté, avec la raison (agents 2.214.0 et plus)
            return inv;
        }

        // ------------------------------------------------------------ logiciels hors catalogue (winget)

        static readonly Regex WingetIdRe = new Regex(@"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}$");

        // Logiciels que winget relève mais ne sait pas mettre à jour sur ce poste (introuvable pour la mise à jour, ou rien
        // d'applicable) : retenus avec la version alors installée, et plus remontés tant que cette version ne change pas.
        static readonly string WingetSkipPath = Path.Combine(Root, "winget-skip.json");
        static Dictionary<string, string> lastExport = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);

        // Un logiciel mis de côté : la version installée à ce moment-là, et pourquoi. La raison part au serveur, pour que
        // la fiche du poste le dise au lieu de laisser le logiciel disparaître de la liste sans explication.
        sealed class Aside
        {
            internal string Version = "";
            internal string Reason = "";
            // L'installeur lui-même exige quelqu'un devant l'écran (il reste bloqué ou demande une confirmation, même
            // dans la session ouverte) : une nouvelle version de l'agent n'y change rien. Le relancer à chaque version
            // bloquait Windows Installer jusqu'à son arrêt forcé (Epic Online Services, vu en vrai).
            internal bool Keep;
        }

        static Dictionary<string, Aside> LoadWingetSkip()
        {
            var skip = new Dictionary<string, Aside>(StringComparer.OrdinalIgnoreCase);
            try
            {
                var data = File.Exists(WingetSkipPath) ? new JavaScriptSerializer().DeserializeObject(File.ReadAllText(WingetSkipPath)) as Dictionary<string, object> : null;
                if (data == null) return skip;
                foreach (var kv in data)
                {
                    var detail = kv.Value as Dictionary<string, object>;
                    // Agents d'avant 2.214.0 : la valeur était la seule version, sans raison.
                    object keep = null;
                    if (detail != null) detail.TryGetValue("keep", out keep);
                    skip[kv.Key] = detail == null
                        ? new Aside { Version = Convert.ToString(kv.Value) }
                        : new Aside { Version = Str(detail, "version"), Reason = Str(detail, "reason"), Keep = keep is bool && (bool)keep };
                }
            }
            catch (Exception) { }
            return skip;
        }

        // Mises de côté et compteurs d'échec de winget : oubliés à chaque nouvelle version de l'agent. Un logiciel
        // écarté à cause d'une panne passagère (téléchargement refusé par le proxy du poste, installeur bloqué) n'était
        // plus jamais proposé tant que sa version ne changeait pas ; une version de l'agent qui corrige justement ces
        // cas doit leur rendre leur chance.
        static readonly string WingetMemoryMarker = Path.Combine(Root, "winget-memory");

        internal static void ForgetWingetMemory()
        {
            try
            {
                string current = Convert.ToString(typeof(Agent).Assembly.GetName().Version);
                if (File.Exists(WingetMemoryMarker) && File.ReadAllText(WingetMemoryMarker).Trim() == current) return;
                bool had = File.Exists(WingetFailPath);
                var skip = LoadWingetSkip();
                var kept = skip.Where(kv => kv.Value.Keep).ToDictionary(kv => kv.Key, kv => kv.Value, StringComparer.OrdinalIgnoreCase);
                had |= kept.Count != skip.Count;
                if (kept.Count == 0) { try { File.Delete(WingetSkipPath); } catch (Exception) { } }
                else if (kept.Count != skip.Count) SaveWingetSkip(kept);
                try { File.Delete(WingetFailPath); } catch (Exception) { }
                // Réparations tentées sans succès : une version de l'agent qui corrige justement ces cas doit pouvoir
                // les rejouer. Ce qui reste désinstallé (winget-missing.json) n'est PAS oublié : il faut le reposer.
                try { File.Delete(WingetRepairPath); } catch (Exception) { }
                File.WriteAllText(WingetMemoryMarker, current);
                if (had) Log(Lang.T("logiciels mis de côté : remis en jeu après la mise à jour de l'agent",
                                    "software set aside: given another chance after the agent update",
                                    "programas apartados: se les da otra oportunidad tras la actualización del agente"));
            }
            catch (Exception e) { Log("winget-memory : " + e.Message); }
        }

        static void SaveWingetSkip(Dictionary<string, Aside> skip)
        {
            var raw = new Dictionary<string, object>();
            foreach (var kv in skip)
                raw[kv.Key] = new Dictionary<string, object> { { "version", kv.Value.Version }, { "reason", kv.Value.Reason }, { "keep", kv.Value.Keep } };
            try { SaveJson(WingetSkipPath, raw); }
            catch (Exception e) { Log("winget-skip.json : " + e.Message); }
        }

        // Fermer de force un logiciel pour qu'une mise à jour winget puisse remplacer ses fichiers verrouillés (sans confirmation).
        const int PROCESS_QUERY_LIMITED_INFORMATION = 0x1000;
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern IntPtr OpenProcess(int access, bool inherit, int pid);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool QueryFullProcessImageName(IntPtr process, int flags, StringBuilder name, ref int size);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool CloseHandle(IntPtr handle);

        // Arrêter un installeur qui ne finit pas, AVEC ce qu'il a lancé : Process.Kill() ne tue que le processus
        // demandé. winget lance msiexec ; tuer winget seul laisse un msiexec vivant qui garde le verrou de Windows
        // Installer, et toutes les installations suivantes échouent en 1618. Chaque installeur est donc placé dans
        // un « job » Windows, qu'on peut arrêter en entier. Pas de JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE : un installeur
        // qui s'est bien terminé a le droit de laisser un service ou une tâche derrière lui.
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern IntPtr CreateJobObject(IntPtr attributes, string name);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool TerminateJobObject(IntPtr job, uint exitCode);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool QueryInformationJobObject(IntPtr job, int infoClass, out JobAccounting info, int length, IntPtr returned);

        // Temps processeur et entrées-sorties de TOUT le groupe : de quoi distinguer un installeur qui travaille en
        // silence (il consomme) d'un installeur planté qui attend une fenêtre (il ne consomme plus rien).
        [StructLayout(LayoutKind.Sequential)]
        struct JobAccounting
        {
            public long TotalUserTime, TotalKernelTime, ThisPeriodUserTime, ThisPeriodKernelTime;
            public uint PageFaults, TotalProcesses, ActiveProcesses, TerminatedProcesses;
            public ulong ReadOperations, WriteOperations, OtherOperations, ReadBytes, WrittenBytes, OtherBytes;
        }

        sealed class ProcessGroup : IDisposable
        {
            const int JobObjectBasicAndIoAccountingInformation = 8;
            IntPtr job = CreateJobObject(IntPtr.Zero, null);

            internal bool Measurable { get { return job != IntPtr.Zero; } }

            // Compteur d'activité du groupe, ou -1 si le groupe n'est pas mesurable.
            internal long Activity()
            {
                JobAccounting info;
                if (job == IntPtr.Zero || !QueryInformationJobObject(job, JobObjectBasicAndIoAccountingInformation, out info, Marshal.SizeOf(typeof(JobAccounting)), IntPtr.Zero))
                    return -1;
                return info.TotalUserTime + info.TotalKernelTime
                     + (long)(info.ReadOperations + info.WriteOperations + info.OtherOperations);
            }

            internal void Add(Process p)
            {
                // Windows 8 et suivants acceptent les jobs imbriqués ; si l'ajout échoue, on retombe sur taskkill.
                if (job != IntPtr.Zero && !AssignProcessToJobObject(job, p.Handle)) { CloseHandle(job); job = IntPtr.Zero; }
            }

            internal void KillTree(Process p)
            {
                if (job != IntPtr.Zero) { TerminateJobObject(job, 1); return; }
                try { Process.Start(new ProcessStartInfo("taskkill.exe", "/PID " + p.Id + " /T /F") { UseShellExecute = false, CreateNoWindow = true }).WaitForExit(20000); }
                catch (Exception) { }
                try { if (!p.HasExited) p.Kill(); } catch (Exception) { }
            }

            public void Dispose() { if (job != IntPtr.Zero) { CloseHandle(job); job = IntPtr.Zero; } }
        }

        // Verrou de Windows Installer (une installation MSI à la fois sur le poste). Test officiel : ouvrir le mutex
        // et tenter de le prendre sans attendre, puis le relâcher aussitôt.
        const string MsiMutex = @"Global\_MSIExecute";

        static bool MsiLockHeld()
        {
            // Le test se fait sur un fil à lui : prendre le verrou appartient au fil qui l'a pris, et s'il n'arrivait
            // pas à le rendre, la fin de ce fil le libère. L'agent ne peut donc jamais bloquer les installations.
            bool busy = false;
            var probe = new Thread(() =>
            {
                Mutex m;
                if (!Mutex.TryOpenExisting(MsiMutex, System.Security.AccessControl.MutexRights.Synchronize, out m))
                    return;                                       // aucune installation en cours (ou droit refusé)
                using (m)
                {
                    bool taken;
                    try { taken = m.WaitOne(0); }
                    catch (AbandonedMutexException) { taken = true; }   // installeur mort sans rendre le verrou
                    catch (Exception) { return; }
                    busy = !taken;
                    if (taken) { try { m.ReleaseMutex(); } catch (Exception) { } }
                }
            }) { IsBackground = true, Name = "loco-msi-probe" };
            probe.Start();
            return probe.Join(5000) && busy;                      // fil bloqué : on ne retient pas les mises à jour
        }

        // Une installation MSI en cours sur le poste : son processus, son âge, et s'il s'agit de loco lui-même.
        sealed class MsiProcess
        {
            internal int Pid;
            internal string Line = "";
            internal int Minutes;
            internal DateTime Started = DateTime.MinValue;
            internal bool Ours;         // mise à jour de l'agent loco : jamais arrêtée, elle doit aboutir
            // Serveur d'actions personnalisées (« msiexec -Embedding … ») : lancé PAR LE SERVICE Windows Installer
            // pour une installation en cours, jamais par l'appelant. Tant qu'il vit, l'installation est ouverte.
            internal bool Server;
            internal string Name = "msiexec";   // ou le programme d'une action personnalisée lancé par le service
            internal string Text { get { return Name + " " + Pid + " " + Lang.T("depuis ", "for ", "desde hace ") + Minutes + " min : " + Line; } }
        }

        // Les installations MSI en cours (le msiexec de service, au repos, est écarté).
        static List<MsiProcess> MsiProcesses()
        {
            var found = new List<MsiProcess>();
            try
            {
                using (var search = new ManagementObjectSearcher("SELECT ProcessId, CommandLine, CreationDate FROM Win32_Process WHERE Name = 'msiexec.exe'"))
                    foreach (ManagementObject p in search.Get())
                        using (p)
                        {
                            string line = Convert.ToString(p["CommandLine"] ?? "");
                            if (line.IndexOf("/V", StringComparison.OrdinalIgnoreCase) >= 0 && line.Length < 40) continue;   // service msiexec au repos
                            var one = new MsiProcess();
                            try { one.Pid = Convert.ToInt32(p["ProcessId"]); } catch (Exception) { continue; }
                            try
                            {
                                one.Started = ManagementDateTimeConverter.ToDateTime(Convert.ToString(p["CreationDate"]));
                                one.Minutes = (int)(DateTime.Now - one.Started).TotalMinutes;
                            }
                            catch (Exception) { }
                            one.Ours = line.IndexOf("loco-client", StringComparison.OrdinalIgnoreCase) >= 0
                                    || line.IndexOf(Root, StringComparison.OrdinalIgnoreCase) >= 0;
                            one.Server = line.IndexOf("-Embedding", StringComparison.OrdinalIgnoreCase) >= 0;
                            one.Line = line.Length > 120 ? line.Substring(0, 120) + "…" : line;
                            found.Add(one);
                        }
                // Programmes d'actions personnalisées lancés par le service lui-même (« msiexec /V ») : tant qu'ils
                // tournent, l'installation reste ouverte dans le service, même verrou libre et client arrêté (vu en
                // essai réel : « cmd.exe /c … » d'une action figée tenait Windows Installer après l'arrêt du client).
                foreach (int service in InstallerServicePids())
                    using (var search = new ManagementObjectSearcher("SELECT ProcessId, Name, CommandLine, CreationDate FROM Win32_Process WHERE ParentProcessId = " + service))
                        foreach (ManagementObject p in search.Get())
                            using (p)
                            {
                                string name = Convert.ToString(p["Name"] ?? "");
                                if (string.Equals(name, "msiexec.exe", StringComparison.OrdinalIgnoreCase)) continue;   // déjà vu plus haut
                                var one = new MsiProcess { Name = name, Server = true };
                                try { one.Pid = Convert.ToInt32(p["ProcessId"]); } catch (Exception) { continue; }
                                try
                                {
                                    one.Started = ManagementDateTimeConverter.ToDateTime(Convert.ToString(p["CreationDate"]));
                                    one.Minutes = (int)(DateTime.Now - one.Started).TotalMinutes;
                                }
                                catch (Exception) { }
                                string line = Convert.ToString(p["CommandLine"] ?? "");
                                one.Line = line.Length > 120 ? line.Substring(0, 120) + "…" : line;
                                found.Add(one);
                            }
            }
            catch (Exception) { }
            return found;
        }

        // Le processus du service Windows Installer (« msiexec /V »), s'il tourne.
        static List<int> InstallerServicePids()
        {
            var pids = new List<int>();
            try
            {
                using (var search = new ManagementObjectSearcher("SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name = 'msiexec.exe'"))
                    foreach (ManagementObject p in search.Get())
                        using (p)
                        {
                            string line = Convert.ToString(p["CommandLine"] ?? "");
                            if (line.IndexOf("/V", StringComparison.OrdinalIgnoreCase) >= 0 && line.Length < 40)
                                pids.Add(Convert.ToInt32(p["ProcessId"]));
                        }
            }
            catch (Exception) { }
            return pids;
        }

        // Qui tient Windows Installer, pour que le rapport le dise au lieu d'un « MSI 1618 » sans suite.
        static string MsiHolders()
        {
            return string.Join(" | ", MsiProcesses().Select(p => p.Text).ToArray());
        }

        // Descendants d'un processus (ses enfants, leurs enfants…), d'après Win32_Process. Un identifiant peut être
        // réutilisé : un « enfant » né avant son parent n'en est pas un.
        static List<int> Descendants(int root)
        {
            var found = new List<int>();
            try
            {
                var parent = new Dictionary<int, int>();
                var born = new Dictionary<int, DateTime>();
                using (var search = new ManagementObjectSearcher("SELECT ProcessId, ParentProcessId, CreationDate FROM Win32_Process"))
                    foreach (ManagementObject p in search.Get())
                        using (p)
                        {
                            int id = Convert.ToInt32(p["ProcessId"]);
                            parent[id] = Convert.ToInt32(p["ParentProcessId"]);
                            try { born[id] = ManagementDateTimeConverter.ToDateTime(Convert.ToString(p["CreationDate"])); } catch (Exception) { }
                        }
                var queue = new Queue<int>();
                queue.Enqueue(root);
                while (queue.Count > 0 && found.Count < 200)
                {
                    int current = queue.Dequeue();
                    DateTime currentBorn;
                    born.TryGetValue(current, out currentBorn);
                    foreach (var kv in parent)
                    {
                        if (kv.Value != current || kv.Key == current || kv.Key == root || found.Contains(kv.Key)) continue;
                        DateTime childBorn;
                        if (born.TryGetValue(kv.Key, out childBorn) && currentBorn != DateTime.MinValue && childBorn < currentBorn) continue;
                        found.Add(kv.Key);
                        queue.Enqueue(kv.Key);
                    }
                }
            }
            catch (Exception) { }
            return found;
        }

        static string ProcessName(int pid)
        {
            try { using (var p = Process.GetProcessById(pid)) return p.ProcessName; }
            catch (Exception) { return "?"; }
        }

        // Arrête une installation MSI avec tout ce qu'elle a lancé. Un serveur d'actions personnalisées (« msiexec
        // -Embedding ») est lancé PAR LE SERVICE Windows Installer : quand on arrête un installeur, seuls winget et le
        // msiexec qu'il a lancé meurent, l'installation reste ouverte dans le service, et toute installation MSI du poste
        // échoue ensuite en 1618 — y compris la mise à jour de l'agent — alors que le verrou « _MSIExecute » paraît libre
        // (Epic Online Services, vu en vrai : 19 h). Arrêter ce serveur fait échouer l'action en cours : le service
        // annule l'installation (retour à l'état d'avant) et redevient disponible.
        static void StopInstallation(MsiProcess one, List<string> lines, string why)
        {
            var children = Descendants(one.Pid);
            string names = string.Join(", ", children.Take(3).Select(ProcessName).ToArray());
            lines.Add("  " + why + " : " + one.Name + " " + one.Pid + (names == "" ? "" : " (" + names + ")") + " "
                + Lang.T("depuis ", "for ", "desde hace ") + one.Minutes + " min" + (one.Server && one.Name == "msiexec" ? "" : " — " + one.Line));
            KillProcessTree(one.Pid);
            foreach (int child in children)                    // taskkill /T suit l'arbre, sauf un enfant déjà détaché
                try { using (var p = Process.GetProcessById(child)) if (!p.HasExited) p.Kill(); } catch (Exception) { }
        }

        // Le service a-t-il refermé l'installation ? Plus aucun des processus arrêtés, et le verrou libre.
        static bool InstallerSettled(IEnumerable<int> stopped, int seconds)
        {
            var pids = stopped.ToList();
            for (int waited = 0; ; waited += 2)
            {
                bool gone = pids.All(pid => { try { using (var p = Process.GetProcessById(pid)) return p.HasExited; } catch (Exception) { return true; } });
                if (gone && !MsiLockHeld()) return true;
                if (waited >= seconds) return false;
                Thread.Sleep(2000);
            }
        }

        // Ferme ce qu'un installeur arrêté par loco a laissé ouvert dans le service : les serveurs d'actions nés après
        // son lancement lui appartiennent (le service n'installe qu'une chose à la fois).
        static bool EndOrphanInstallation(DateTime started, List<string> lines)
        {
            var mine = MsiProcesses().Where(p => p.Server && !p.Ours && p.Started != DateTime.MinValue
                                                 && p.Started >= started.AddSeconds(-5)).ToList();
            if (mine.Count == 0) return false;
            foreach (var server in mine)
                StopInstallation(server, lines, Lang.T("installation restée ouverte dans Windows Installer, refermée",
                                                       "installation left open in Windows Installer, closed",
                                                       "instalación que quedó abierta en Windows Installer, cerrada"));
            // Le service annule l'installation arrêtée et refuse encore quelques secondes (1618) : relancé, il accepte
            // tout de suite la suivante (vu en vrai sur Windows 11 : refus une seconde après l'arrêt sans cela).
            StopInstallerService(lines);
            InstallerSettled(mine.Select(p => p.Pid), 30);
            return true;
        }

        // Dernier recours : arrêter le service Windows Installer lui-même. Il annule ce qu'il tenait encore et redémarre
        // de lui-même à la prochaine installation (service à la demande).
        // Juste après l'arrêt d'une installation, le service l'annule et refuse encore quelques secondes (1618, vu en vrai
        // sur Windows 11). On tente de l'arrêter pendant 30 s au plus : soit il s'arrête (et repart propre à la demande),
        // soit il a eu le temps de finir son annulation — mesuré : l'installation de loco passe alors du premier coup.
        // Un refus d'arrêt n'est donc pas une erreur, rien n'est écrit dans ce cas.
        static void StopInstallerService(List<string> lines)
        {
            for (int waited = 0; waited <= 30; waited += 2)
            {
                try
                {
                    using (var service = new ServiceController("msiserver"))
                    {
                        if (service.Status == ServiceControllerStatus.Stopped) return;
                        service.Stop();
                        service.WaitForStatus(ServiceControllerStatus.Stopped, TimeSpan.FromSeconds(30));
                    }
                    lines.Add(Lang.T("  service Windows Installer redémarré pour le libérer",
                                     "  Windows Installer service restarted to release it",
                                     "  servicio Windows Installer reiniciado para liberarlo"));
                    return;
                }
                catch (Exception) { }
                Thread.Sleep(2000);
            }
        }

        // Âge à partir duquel une installation est tenue pour figée. Plus jeune, elle travaille peut-être : désinstallation
        // de l'ancienne version lancée par l'installeur précédent (vu en vrai : loco arrêtait « msiexec /qb /x … depuis
        // 0 min » juste après la mise à jour de RealVNC Server, et Windows Installer répondait ensuite 1601 à toute
        // installation, mise à jour de l'agent comprise, jusqu'au redémarrage), installation lancée par quelqu'un. Comme
        // Intune, ConfigMgr ou Winget-AutoUpdate, loco l'attend au lieu de l'arrêter ; seule une installation figée depuis
        // longtemps (pc-shanouhar : 19 h) est arrêtée.
        const int MsiStaleMinutes = 30;

        static bool InstallerBusy(List<MsiProcess> open)
        {
            return MsiLockHeld() || open.Any(p => p.Server && !p.Ours);
        }

        // Verrou pris sans aucun msiexec visible (setup.exe qui appelle Windows Installer lui-même) : son âge n'est pas
        // lisible, il est donc observé — depuis quand loco le voit pris sans discontinuer. Remis à zéro dès qu'il est libre.
        static DateTime lockWithoutProcessSince = DateTime.MinValue;

        // Une installation travaille-t-elle encore (à attendre, jamais à arrêter) ?
        static bool InstallerWorking(List<MsiProcess> open)
        {
            if (open.Any(p => p.Ours || p.Minutes < MsiStaleMinutes)) return true;
            if (open.Any(p => !p.Ours)) return false;                  // il ne reste que des installations figées
            if (lockWithoutProcessSince == DateTime.MinValue) lockWithoutProcessSince = DateTime.UtcNow;
            return (DateTime.UtcNow - lockWithoutProcessSince).TotalMinutes < MsiStaleMinutes;
        }

        // Windows Installer doit être libre pour l'installation que loco va lancer. Ce qui est récent (et la mise à jour
        // de loco lui-même) est attendu jusqu'à « waitSeconds » ; ce qui est figé depuis MsiStaleMinutes est arrêté
        // (Windows l'annule proprement), puis le service s'il garde l'installation ouverte. Faux s'il reste occupé : la
        // série s'arrête en le disant et reprend à la mise à jour suivante, rien n'est forcé.
        static bool ReleaseInstaller(List<string> lines, int waitSeconds = MsiWaitSeconds, Action waiting = null)
        {
            var open = MsiProcesses();
            if (!InstallerBusy(open)) { lockWithoutProcessSince = DateTime.MinValue; return true; }
            if (InstallerWorking(open) && waitSeconds > 0)
            {
                if (waiting != null) waiting();          // la fiche du poste dit l'attente, pas l'étape d'avant
                lines.Add(Lang.T("  Windows Installer est occupé par une installation en cours : loco attend qu'elle se termine (" + waitSeconds / 60 + " min au plus) — ",
                                 "  Windows Installer is busy with an installation in progress: loco waits for it to finish (" + waitSeconds / 60 + " min at most) — ",
                                 "  Windows Installer está ocupado con una instalación en curso: loco espera a que termine (" + waitSeconds / 60 + " min como máximo) — ")
                          + (open.Count > 0 ? string.Join(" | ", open.Select(p => p.Text).ToArray()) : Lang.T("verrou pris par un installeur", "lock held by an installer", "bloqueo tomado por un instalador")));
                for (int waited = 0; waited < waitSeconds; waited += 5)
                {
                    Thread.Sleep(5000);
                    open = MsiProcesses();
                    if (!InstallerBusy(open)) { lockWithoutProcessSince = DateTime.MinValue; return true; }
                    if (!InstallerWorking(open)) break;  // ce qui reste est figé : on le traite tout de suite
                }
            }
            open = MsiProcesses();
            if (!InstallerBusy(open)) { lockWithoutProcessSince = DateTime.MinValue; return true; }
            if (InstallerWorking(open)) return false;   // une installation récente travaille encore : jamais arrêtée
            var stopped = new List<int>();
            bool serviceSide = false;
            foreach (var one in open.Where(p => !p.Ours))
            {
                serviceSide |= one.Server;
                StopInstallation(one, lines, Lang.T("installation figée depuis plus de " + MsiStaleMinutes + " min, arrêtée",
                                                    "installation stuck for more than " + MsiStaleMinutes + " min, stopped",
                                                    "instalación bloqueada desde hace más de " + MsiStaleMinutes + " min, detenida"));
                stopped.Add(one.Pid);
            }
            // Une installation tenue par le service (serveur d'actions) : le service l'annule et refuse encore quelques
            // secondes ; relancé, il accepte tout de suite l'installation de loco.
            if (serviceSide) StopInstallerService(lines);
            if (InstallerSettled(stopped, stopped.Count > 0 ? 30 : 2)) return true;
            // Verrou figé tenu sans msiexec visible (setup.exe qui appelle Windows Installer lui-même), ou service qui ne
            // referme pas : on arrête le service.
            StopInstallerService(lines);
            return InstallerSettled(new int[0], 30);
        }

        static void KillProcessTree(int pid)
        {
            try
            {
                using (var kill = Process.Start(new ProcessStartInfo("taskkill.exe", "/PID " + pid + " /T /F")
                { UseShellExecute = false, CreateNoWindow = true }))
                    kill.WaitForExit(30000);
            }
            catch (Exception) { }
        }

        // Dossier d'installation d'un paquet winget : son nom (winget list) retrouvé dans la base des programmes installés.
        static string InstallDir(string wingetId, string winget, string libraries)
        {
            try
            {
                string outp;
                RunCapture(winget, "list --id \"" + wingetId + "\" --exact --disable-interactivity --accept-source-agreements", 60, out outp, libraries);
                string name = null;
                foreach (string raw in (outp ?? "").Split('\n'))
                {
                    string line = raw.Replace("\r", "");
                    int at = line.IndexOf(wingetId, StringComparison.OrdinalIgnoreCase);
                    if (at > 0) { name = line.Substring(0, at).Trim(); break; }
                }
                if (string.IsNullOrEmpty(name)) return "";
                // 1) InstallLocation de la base des programmes, quand elle est renseignée.
                foreach (var vw in new[] { RegistryView.Registry64, RegistryView.Registry32 })
                    using (var root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, vw).OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"))
                    {
                        if (root == null) continue;
                        foreach (string sub in root.GetSubKeyNames())
                            using (var k = root.OpenSubKey(sub))
                            {
                                if (k == null) continue;
                                string dn = k.GetValue("DisplayName") as string;
                                string loc = k.GetValue("InstallLocation") as string;
                                if (dn != null && loc != null && string.Equals(dn.Trim(), name, StringComparison.OrdinalIgnoreCase))
                                {
                                    string d = loc.Trim().TrimEnd('\\');
                                    if (SafeAppDir(d)) return d;
                                }
                            }
                    }
                // 2) Beaucoup de ces logiciels n'ont pas d'InstallLocation (installés dans un profil) : le raccourci du menu
                //    Démarrer pointe sur leur exécutable, ce qui donne leur dossier.
                string exe = ShortcutTarget(name);
                if (!string.IsNullOrEmpty(exe) && File.Exists(exe))
                {
                    string d = Path.GetDirectoryName(exe);
                    if (SafeAppDir(d)) return d;
                }
            }
            catch (Exception) { }
            return "";
        }

        // Cible (exécutable) du raccourci « <name>*.lnk » des menus Démarrer (tous les utilisateurs et chaque profil), ou "".
        static string ShortcutTarget(string name)
        {
            var menus = new List<string>();
            try { menus.Add(Environment.GetFolderPath(Environment.SpecialFolder.CommonStartMenu)); } catch (Exception) { }
            try { menus.Add(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), @"System32\config\systemprofile\AppData\Roaming\Microsoft\Windows\Start Menu")); } catch (Exception) { }
            try
            {
                string users = Path.Combine(Environment.GetEnvironmentVariable("SystemDrive") ?? "C:", "Users");
                if (Directory.Exists(users))
                    foreach (string u in Directory.GetDirectories(users))
                        menus.Add(Path.Combine(u, @"AppData\Roaming\Microsoft\Windows\Start Menu"));
            }
            catch (Exception) { }
            try
            {
                Type shellType = Type.GetTypeFromProgID("WScript.Shell");
                if (shellType == null) return "";
                object shell = Activator.CreateInstance(shellType);
                foreach (string menu in menus)
                {
                    if (string.IsNullOrEmpty(menu) || !Directory.Exists(menu)) continue;
                    string[] links;
                    try { links = Directory.GetFiles(menu, name + "*.lnk", SearchOption.AllDirectories); }
                    catch (Exception) { continue; }
                    foreach (string lnk in links)
                        try
                        {
                            object shortcut = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { lnk });
                            string target = shortcut.GetType().InvokeMember("TargetPath", BindingFlags.GetProperty, null, shortcut, null) as string;
                            if (!string.IsNullOrEmpty(target) && target.EndsWith(".exe", StringComparison.OrdinalIgnoreCase) && File.Exists(target))
                                return target;
                        }
                        catch (Exception) { }
                }
            }
            catch (Exception) { }
            return "";
        }

        // Un dossier d'application assez précis pour qu'on puisse y fermer des processus sans risque : au moins deux
        // niveaux sous la racine du disque, et jamais un dossier racine partagé (Program Files, Windows, C:\\...).
        static bool SafeAppDir(string d)
        {
            if (string.IsNullOrEmpty(d) || d.Length < 6 || d.IndexOf(':') != 1) return false;
            if (d.TrimEnd('\\').Split('\\').Length < 3) return false;
            foreach (var bad in new[] {
                Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
                Environment.GetFolderPath(Environment.SpecialFolder.CommonProgramFiles),
                Environment.GetFolderPath(Environment.SpecialFolder.Windows),
                Environment.GetFolderPath(Environment.SpecialFolder.System) })
                if (!string.IsNullOrEmpty(bad) && string.Equals(d.TrimEnd('\\'), bad.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase)) return false;
            return true;
        }

        // Tue les processus lancés depuis ce dossier (et ses sous-dossiers) ; renvoie le nombre fermé. Chemin obtenu par
        // QueryFullProcessImageName (fiable quelle que soit l'architecture du processus, en SYSTEM).
        static int CloseApp(string dir)
        {
            if (string.IsNullOrEmpty(dir)) return 0;
            string prefix = dir.EndsWith("\\") ? dir : dir + "\\";
            int killed = 0;
            int self = Process.GetCurrentProcess().Id;
            foreach (var proc in Process.GetProcesses())
            {
                IntPtr h = IntPtr.Zero;
                try
                {
                    if (proc.Id == self) continue;
                    h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, proc.Id);
                    if (h == IntPtr.Zero) continue;
                    var sb = new StringBuilder(1024);
                    int len = sb.Capacity;
                    if (!QueryFullProcessImageName(h, 0, sb, ref len)) continue;
                    if (sb.ToString().StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    {
                        proc.Kill();
                        proc.WaitForExit(5000);
                        killed++;
                    }
                }
                catch (Exception) { }
                finally { if (h != IntPtr.Zero) CloseHandle(h); try { proc.Dispose(); } catch (Exception) { } }
            }
            return killed;
        }

        // winget n'est pas dans le PATH du compte SYSTEM : son exécutable est pris dans le paquet App Installer
        // (WindowsApps), dans sa version la plus récente pour l'architecture du poste. Lancé hors de toute session, il ne
        // trouve pas seul les bibliothèques Visual C++ de son paquet VCLibs (code 0xC0000135) : leur dossier va dans son PATH.
        static string WingetPath(out string libraries)
        {
            libraries = "";
            try
            {
                string root = Path.Combine(Environment.GetEnvironmentVariable("ProgramW6432") ?? Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "WindowsApps");
                string cpu = Environment.GetEnvironmentVariable("PROCESSOR_ARCHITEW6432") ?? Environment.GetEnvironmentVariable("PROCESSOR_ARCHITECTURE") ?? "";
                string arch = cpu.Equals("ARM64", StringComparison.OrdinalIgnoreCase) ? "arm64" : "x64";
                string best = NewestPackage(root, "Microsoft.DesktopAppInstaller_*_" + arch + "__8wekyb3d8bbwe", "winget.exe");
                if (best == null) return null;
                var dirs = new List<string>();
                foreach (string name in new[] { "Microsoft.VCLibs.140.00.UWPDesktop_*_" + arch + "__8wekyb3d8bbwe", "Microsoft.VCLibs.140.00_*_" + arch + "__8wekyb3d8bbwe" })
                {
                    string lib = NewestPackage(root, name, null);
                    if (lib != null) dirs.Add(lib);
                }
                dirs.Add(Path.GetDirectoryName(best));
                libraries = string.Join(";", dirs);
                return best;
            }
            catch (Exception) { return null; }
        }

        // Dossier (ou fichier « file » dans ce dossier) du paquet WindowsApps le plus récent qui suit ce motif.
        static string NewestPackage(string root, string pattern, string file)
        {
            string best = null; System.Version bestVersion = null;
            foreach (string dir in Directory.GetDirectories(root, pattern))
            {
                string path = file == null ? dir : Path.Combine(dir, file);
                string[] parts = Path.GetFileName(dir).Split('_');
                System.Version v;
                if ((file != null && !File.Exists(path)) || parts.Length < 2 || !System.Version.TryParse(parts[1], out v)) continue;
                if (bestVersion == null || v > bestVersion) { best = path; bestVersion = v; }
            }
            return best;
        }

        // Dernière ligne utile d'une sortie de winget (sans barres de progression ni sablier), avec le code de sortie.
        static string WingetMessage(string output, int code)
        {
            string last = "";
            foreach (string raw in (output ?? "").Split('\n'))
            {
                string line = Regex.Replace(raw, @"[\u2580-\u259F]+|\r", "").Trim();
                if (line.Length > 1 && !Regex.IsMatch(line, @"^[-\\|/ ]+$") && !Regex.IsMatch(line, @"\d ?[KMG]?B / \d")) last = line;
            }
            if (last.Length > 200) last = last.Substring(0, 200);
            return (last + " (0x" + unchecked((uint)code).ToString("X8") + ")").Trim();
        }

        // Logiciels installés que winget sait suivre (identifiant winget et version installée), relevés par
        // « winget export » : loco compare ces versions à son index winget. Rien n'est installé ni changé ici.
        // note : pourquoi ce relevé n'a pas pu se faire (winget absent, échec), vide sinon.
        static List<Dictionary<string, object>> WingetInstalled(out string note, out List<Dictionary<string, object>> aside)
        {
            note = "";
            aside = new List<Dictionary<string, object>>();
            var list = new List<Dictionary<string, object>>();
            string libraries;
            string winget = WingetPath(out libraries);
            if (winget == null)
            {
                note = Lang.T("winget absent du poste (paquet App Installer de Microsoft)", "winget is not on this machine (Microsoft App Installer package)", "winget no está en el equipo (paquete App Installer de Microsoft)");
                return list;
            }
            string file = Path.Combine(Path.GetTempPath(), "loco-winget-" + Guid.NewGuid().ToString("N") + ".json");
            try
            {
                string output;
                string export = "export -o \"" + file + "\" --include-versions --source winget --accept-source-agreements --disable-interactivity";
                int code = RunCapture(winget, export, 300, out output, libraries);
                if (unchecked((uint)code) == 0x8A15000F)
                {
                    // « Data required by the source is missing » : l'index de la source winget du compte SYSTEM est
                    // abîmé. Sans ça, le relevé repart vide et loco croirait qu'aucun logiciel n'est installé.
                    Log(Lang.T("source winget abîmée, réinitialisation", "winget source damaged, resetting", "origen de winget dañado, reiniciando"));
                    string reset;
                    RunCapture(winget, "source reset --force --disable-interactivity", 180, out reset, libraries);
                    RunCapture(winget, "source update --disable-interactivity", 300, out reset, libraries);
                    code = RunCapture(winget, export, 300, out output, libraries);
                }
                if (!File.Exists(file)) { note = "winget export : " + WingetMessage(output, code); return list; }
                var doc = new JavaScriptSerializer { MaxJsonLength = 32 * 1024 * 1024 }.DeserializeObject(File.ReadAllText(file, Encoding.UTF8)) as Dictionary<string, object>;
                object sources;
                if (doc == null || !doc.TryGetValue("Sources", out sources) || !(sources is IEnumerable)) return list;
                foreach (object source in (IEnumerable)sources)
                {
                    var src = source as Dictionary<string, object>;
                    object packages;
                    if (src == null || !src.TryGetValue("Packages", out packages) || !(packages is IEnumerable)) continue;
                    foreach (object one in (IEnumerable)packages)
                    {
                        var pkg = one as Dictionary<string, object>;
                        if (pkg == null) continue;
                        string pid = Str(pkg, "PackageIdentifier"), version = Str(pkg, "Version");
                        if (WingetIdRe.IsMatch(pid) && version != "" && list.Count < 3000)
                            list.Add(new Dictionary<string, object> { { "id", pid }, { "version", version.Length > 60 ? version.Substring(0, 60) : version } });
                    }
                }
                // Ceux que winget n'a pas su mettre à jour restent de côté tant que leur version n'a pas changé. Ils ne
                // sont plus comptés comme « à mettre à jour », mais ils partent au serveur avec leur raison : un
                // logiciel ne disparaît pas de la fiche du poste sans explication, et loco peut proposer de le réparer.
                var skip = LoadWingetSkip();
                int before = skip.Count;
                foreach (string pid in skip.Keys.ToList())
                    if (GoogleUpdaterApps.ContainsKey(pid)) skip.Remove(pid);      // jugés par Google Updater, plus mis de côté
                foreach (var item in list)
                {
                    string appid;
                    if (!GoogleUpdaterApps.TryGetValue(Str(item, "id"), out appid)) continue;
                    string current, available, after;
                    string error = GoogleUpdaterRun(appid, false, out current, out available, out after);
                    item["updater"] = "google";                                  // serveurs 2.218.0 et plus
                    item["available"] = error == "" ? available : "";
                    // La version qui compte est celle que Google Updater sait installée : c'est à elle qu'il compare.
                    if (current != "") item["version"] = current.Length > 60 ? current.Substring(0, 60) : current;
                    if (error != "") item["updater_error"] = error.Length > 200 ? error.Substring(0, 200) : error;
                }
                lastExport = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                foreach (var item in list) lastExport[Str(item, "id")] = Str(item, "version");
                foreach (string pid in skip.Keys.ToList())
                {
                    string now;
                    if (!lastExport.TryGetValue(pid, out now) || now != skip[pid].Version) skip.Remove(pid);
                }
                if (skip.Count != before) SaveWingetSkip(skip);
                foreach (var kv in skip)
                    if (aside.Count < 200)
                        aside.Add(new Dictionary<string, object> { { "id", kv.Key }, { "version", kv.Value.Version },
                                                                  { "reason", kv.Value.Reason } });
                list = list.Where(item => !skip.ContainsKey(Str(item, "id"))).ToList();
            }
            catch (Exception e) { note = "winget : " + e.Message; }
            finally { try { File.Delete(file); } catch (Exception) { } }
            return list;
        }

        // ---- Repli à winget : installeur officiel de l'éditeur, quand winget ne sait pas mettre à jour -----------
        // Trois cas rencontrés sur un vrai parc : (1) le fichier du manifeste winget a été retiré par l'éditeur (HWiNFO,
        // 0x80190194) → le serveur résout l'installeur courant sur un miroir officiel et l'agent le pose après avoir
        // vérifié sa signature Authenticode ; (2) un installeur qui se termine brutalement hors session interactive
        // (iCUE, 0xC0000409) → rejoué en SYSTEM dans la session console active ; (3) un logiciel que l'éditeur tient
        // lui-même à jour et dont winget ne verra jamais la version bouger → mis de côté « à jour » (Google Play Games,
        // lui, est désormais confié à Google Updater : voir GoogleUpdaterApps).

        // ---- Logiciels tenus à jour par Google Updater (Google Play Games)
        // Le catalogue winget de Google Play Games porte le numéro de l'installeur de Google (159.x), pas celui de
        // l'application (26.x) : winget le croit toujours en retard (winget-pkgs#418257, ouvert, réintroduit par le robot
        // de publication). Et son installeur demande une INSTALLATION : Google répond avec la version de base, souvent
        // celle déjà en place — d'où un « OK » sans effet. Le vrai juge est Google Updater, présent sur le poste : il
        // connaît le canal (beta) et la cohorte du poste (déploiement progressif, vu en vrai : « Public_Beta » sans mise
        // à jour quand une autre cohorte avait déjà la suivante), et il sait poser la mise à jour. loco l'interroge par
        // l'interface COM que Chrome utilise pour sa page « À propos » (GoogleUpdate3Web), pour ces seuls logiciels.
        static readonly Dictionary<string, string> GoogleUpdaterApps = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase) {
            { "Google.PlayGames", "{47B07D71-505D-4665-AFD4-4972A30C6530}" },
            { "Google.PlayGames.Beta", "{47B07D71-505D-4665-AFD4-4972A30C6530}" },
        };
        const string GoogleUpdaterProgId = "GoogleUpdate.Update3WebMachine";
        // États de ICurrentState (interface d'Omaha reprise par Google Updater).
        const int GuChecking = 3, GuUpdateAvailable = 4, GuInstallComplete = 14, GuNoUpdate = 16, GuError = 17;

        static object GuGet(object target, string name, params object[] args)
        {
            return target.GetType().InvokeMember(name, BindingFlags.GetProperty, null, target, args);
        }

        static object GuCall(object target, string name, params object[] args)
        {
            return target.GetType().InvokeMember(name, BindingFlags.InvokeMethod, null, target, args);
        }

        // Version que Google Updater a enregistrée pour l'application (la plus sûre après une installation).
        static string GoogleUpdaterVersion(string appid)
        {
            foreach (string key in new[] { @"SOFTWARE\WOW6432Node\Google\Update\Clients\", @"SOFTWARE\Google\Update\Clients\" })
                try
                {
                    using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(key + appid))
                    {
                        string pv = k == null ? null : k.GetValue("pv") as string;
                        if (!string.IsNullOrEmpty(pv)) return pv;
                    }
                }
                catch (Exception) { }
            return "";
        }

        // Attend que l'état quitte « busy » (ou le délai) ; rend l'état atteint, -1 si le délai est passé.
        static int GuWait(object app, int[] busy, int seconds, Action<int> percent)
        {
            var started = DateTime.UtcNow;
            int last = -2;
            while ((DateTime.UtcNow - started).TotalSeconds < seconds)
            {
                Thread.Sleep(500);
                object state = GuGet(app, "currentState");
                int value = Convert.ToInt32(GuGet(state, "stateValue"));
                if (Array.IndexOf(busy, value) < 0) return value;
                if (percent != null)
                    try
                    {
                        long done = Convert.ToInt64(GuGet(state, "bytesDownloaded")), total = Convert.ToInt64(GuGet(state, "totalBytesToDownload"));
                        int p = total > 0 ? (int)(done * 100 / total) : -1;
                        if (p != last) { last = p; percent(p); }
                    }
                    catch (Exception) { }
            }
            return -1;
        }

        static string GuErrorText(object app)
        {
            try
            {
                object state = GuGet(app, "currentState");
                int code = Convert.ToInt32(GuGet(state, "errorCode"));
                string message = Convert.ToString(GuGet(state, "completionMessage")).Trim();
                return "Google Updater : 0x" + unchecked((uint)code).ToString("X8") + (message != "" ? " " + message : "");
            }
            catch (Exception e) { return "Google Updater : " + e.Message; }
        }

        // Interroge Google Updater pour une application et, si « install », pose sa mise à jour. Rend "" si tout s'est
        // bien passé — available vide : à jour pour ce poste —, sinon la raison de l'échec.
        static string GoogleUpdaterRun(string appid, bool install, out string current, out string available, out string after, Action<int> percent = null)
        {
            current = GoogleUpdaterVersion(appid);
            available = after = "";
            Type type = Type.GetTypeFromProgID(GoogleUpdaterProgId);
            if (type == null)
                return Lang.T("Google Updater absent du poste", "Google Updater is not on this machine", "Google Updater no está en el equipo");
            var held = new List<object>();
            try
            {
                object server = Activator.CreateInstance(type); held.Add(server);
                object bundle = GuCall(server, "createAppBundleWeb"); held.Add(bundle);
                GuCall(bundle, "initialize");
                GuCall(bundle, "createInstalledApp", appid);
                object app = GuGet(bundle, "appWeb", 0); held.Add(app);
                GuCall(bundle, "checkForUpdate");
                int state = GuWait(app, new[] { 1, 2, GuChecking }, 120, null);
                if (state == GuNoUpdate) return "";
                if (state == GuError) return GuErrorText(app);
                if (state != GuUpdateAvailable)
                    return Lang.T("Google Updater ne répond pas (état ", "Google Updater does not answer (state ", "Google Updater no responde (estado ") + state + ")";
                available = Convert.ToString(GuGet(GuGet(app, "currentState"), "availableVersion"));
                if (!install) return "";
                GuCall(bundle, "install");
                // Téléchargement (près d'1 Go pour Play Games) puis installation : une heure au plus.
                state = GuWait(app, new[] { GuUpdateAvailable, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15 }, 3600, percent);
                after = GoogleUpdaterVersion(appid);
                if (state == GuInstallComplete) return "";
                if (state == GuError) return GuErrorText(app);
                return Lang.T("installation par Google Updater inachevée (état ", "installation by Google Updater not finished (state ", "instalación por Google Updater sin terminar (estado ") + state + ")";
            }
            catch (Exception e) { return "Google Updater : " + (e.InnerException ?? e).Message; }
            finally
            {
                foreach (object o in held) try { Marshal.FinalReleaseComObject(o); } catch (Exception) { }
            }
        }

        static bool GoogleUpdaterUpgrade(string pid, string appid, List<string> lines, Action<string, string> markPkg, Action<int> percent)
        {
            string before, available, after;
            string error = GoogleUpdaterRun(appid, true, out before, out available, out after, percent);
            if (error != "")
            {
                lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : " + error
                    + Lang.T(" (réessayé à la prochaine mise à jour)", " (will be retried at the next update)", " (se reintentará en la próxima actualización)"));
                if (markPkg != null) markPkg(pid, "failed");
                return false;
            }
            ForgetFailure(pid);
            if (available == "")
                lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + pid + Lang.T(" — déjà à jour selon Google Updater (", " — already up to date according to Google Updater (", " — ya actualizado según Google Updater (") + before + ")");
            else
                lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + pid + " " + before + " → " + (after != "" ? after : available) + " (Google Updater)");
            if (markPkg != null) markPkg(pid, "ok");
            return true;
        }

        const int TokenSessionId = 12;
        const uint MaximumAllowed = 0x02000000;
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        struct STARTUPINFO { public int cb; public string lpReserved; public string lpDesktop; public string lpTitle;
            public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;
            public short wShowWindow, cbReserved2; public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError; }
        [StructLayout(LayoutKind.Sequential)]
        struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public int dwProcessId, dwThreadId; }
        [DllImport("kernel32.dll")] static extern uint WTSGetActiveConsoleSessionId();
        [DllImport("advapi32.dll", SetLastError = true)] static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
        [DllImport("advapi32.dll", SetLastError = true)] static extern bool DuplicateTokenEx(IntPtr token, uint access, IntPtr attr, int impersonation, int type, out IntPtr dup);
        [DllImport("advapi32.dll", SetLastError = true)] static extern bool SetTokenInformation(IntPtr token, int cls, ref uint value, int length);
        [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        static extern bool CreateProcessAsUser(IntPtr token, string app, string cmd, IntPtr pa, IntPtr ta, bool inherit, uint flags, IntPtr env, string cwd, ref STARTUPINFO si, out PROCESS_INFORMATION pi);
        [DllImport("userenv.dll", SetLastError = true)] static extern bool CreateEnvironmentBlock(out IntPtr env, IntPtr token, bool inherit);
        [DllImport("userenv.dll", SetLastError = true)] static extern bool DestroyEnvironmentBlock(IntPtr env);
        [DllImport("kernel32.dll", SetLastError = true)] static extern uint WaitForSingleObject(IntPtr handle, uint ms);
        [DllImport("kernel32.dll", SetLastError = true)] static extern bool GetExitCodeProcess(IntPtr handle, out uint code);

        // Lance une ligne de commande en tant que SYSTEM mais DANS la session console active (bureau interactif) :
        // certains installeurs (Corsair iCUE) se terminent brutalement en session 0 et n'aboutissent que là. Renvoie le
        // code de sortie, ou null si aucune session console n'est ouverte (personne de connecté) ou si le lancement échoue.
        static int? RunInActiveSession(string commandLine, int timeoutMs)
        {
            uint session = WTSGetActiveConsoleSessionId();
            if (session == 0xFFFFFFFF) return null;                      // aucune session console active
            IntPtr token = IntPtr.Zero, dup = IntPtr.Zero, env = IntPtr.Zero;
            try
            {
                if (!OpenProcessToken(Process.GetCurrentProcess().Handle, MaximumAllowed, out token)) return null;
                if (!DuplicateTokenEx(token, MaximumAllowed, IntPtr.Zero, 2, 1, out dup)) return null;   // SecurityImpersonation, TokenPrimary
                if (!SetTokenInformation(dup, TokenSessionId, ref session, sizeof(uint))) return null;
                CreateEnvironmentBlock(out env, dup, false);
                var si = new STARTUPINFO(); si.cb = Marshal.SizeOf(typeof(STARTUPINFO)); si.lpDesktop = "WinSta0\\Default";
                PROCESS_INFORMATION pi;
                const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400, CREATE_NO_WINDOW = 0x08000000;
                if (!CreateProcessAsUser(dup, null, commandLine, IntPtr.Zero, IntPtr.Zero, false,
                        CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW, env, null, ref si, out pi)) return null;
                try
                {
                    if (WaitForSingleObject(pi.hProcess, (uint)timeoutMs) != 0) return null;   // délai dépassé : laissé en cours
                    uint code; GetExitCodeProcess(pi.hProcess, out code);
                    return unchecked((int)code);                      // code de winget tel quel (ses échecs sont de grands uint)
                }
                finally { CloseHandle(pi.hProcess); CloseHandle(pi.hThread); }
            }
            catch (Exception) { return null; }
            finally { if (env != IntPtr.Zero) DestroyEnvironmentBlock(env); if (dup != IntPtr.Zero) CloseHandle(dup); if (token != IntPtr.Zero) CloseHandle(token); }
        }

        // Vérifie la signature Authenticode du fichier (chaîne de confiance valide jusqu'à une racine du système) ET que
        // l'éditeur attendu l'a bien signé (son nom dans le sujet du certificat). Fausse si l'un ou l'autre échoue.
        static readonly Guid WINTRUST_ACTION_GENERIC_VERIFY_V2 = new Guid("00AAC56B-CD44-11d0-8CC2-00C04FC295EE");
        [StructLayout(LayoutKind.Sequential)]
        struct WINTRUST_FILE_INFO { public uint cbStruct; public IntPtr pcwszFilePath; public IntPtr hFile; public IntPtr pgKnownSubject; }
        [StructLayout(LayoutKind.Sequential)]
        struct WINTRUST_DATA { public uint cbStruct; public IntPtr pPolicyCallbackData; public IntPtr pSIPClientData;
            public uint dwUIChoice; public uint fdwRevocationChecks; public uint dwUnionChoice; public IntPtr pFile;
            public uint dwStateAction; public IntPtr hWVTStateData; public IntPtr pwszURLReference; public uint dwProvFlags;
            public uint dwUIContext; public IntPtr pSignatureSettings; }
        [DllImport("wintrust.dll", CharSet = CharSet.Unicode)] static extern uint WinVerifyTrust(IntPtr hwnd, ref Guid action, IntPtr data);

        static bool PublisherTrusted(string path, string signer)
        {
            bool valid = false;
            IntPtr pPath = IntPtr.Zero, pFile = IntPtr.Zero, pData = IntPtr.Zero;
            try
            {
                var fi = new WINTRUST_FILE_INFO { cbStruct = (uint)Marshal.SizeOf(typeof(WINTRUST_FILE_INFO)) };
                pPath = Marshal.StringToCoTaskMemUni(path);
                fi.pcwszFilePath = pPath;
                pFile = Marshal.AllocCoTaskMem(Marshal.SizeOf(typeof(WINTRUST_FILE_INFO)));
                Marshal.StructureToPtr(fi, pFile, false);
                var wd = new WINTRUST_DATA { cbStruct = (uint)Marshal.SizeOf(typeof(WINTRUST_DATA)),
                    dwUIChoice = 2 /*WTD_UI_NONE*/, fdwRevocationChecks = 0 /*WTD_REVOKE_NONE*/,
                    dwUnionChoice = 1 /*WTD_CHOICE_FILE*/, pFile = pFile, dwStateAction = 1 /*WTD_STATEACTION_VERIFY*/,
                    dwProvFlags = 0x00000010 /*WTD_SAFER_FLAG*/ };
                pData = Marshal.AllocCoTaskMem(Marshal.SizeOf(typeof(WINTRUST_DATA)));
                Marshal.StructureToPtr(wd, pData, false);
                var action = WINTRUST_ACTION_GENERIC_VERIFY_V2;
                valid = WinVerifyTrust((IntPtr)(-1), ref action, pData) == 0;    // INVALID_HANDLE_VALUE : pas d'interface
                wd = (WINTRUST_DATA)Marshal.PtrToStructure(pData, typeof(WINTRUST_DATA));
                wd.dwStateAction = 2 /*WTD_STATEACTION_CLOSE*/;
                Marshal.StructureToPtr(wd, pData, false);
                WinVerifyTrust((IntPtr)(-1), ref action, pData);
            }
            catch (Exception) { valid = false; }
            finally { if (pData != IntPtr.Zero) Marshal.FreeCoTaskMem(pData); if (pFile != IntPtr.Zero) Marshal.FreeCoTaskMem(pFile); if (pPath != IntPtr.Zero) Marshal.FreeCoTaskMem(pPath); }
            if (!valid) return false;
            try
            {
                string subject = X509Certificate.CreateFromSignedFile(path).Subject ?? "";
                return string.IsNullOrEmpty(signer) || subject.IndexOf(signer, StringComparison.OrdinalIgnoreCase) >= 0;
            }
            catch (Exception) { return false; }
        }

        // Version installée que winget connaît pour ce paquet (colonne « Version » de winget list), ou "".
        static string InstalledWingetVersion(string pid, string winget, string libraries)
        {
            try
            {
                string outp;
                RunCapture(winget, "list --id \"" + pid + "\" --exact --disable-interactivity --accept-source-agreements", 60, out outp, libraries);
                foreach (string raw in (outp ?? "").Split('\n'))
                {
                    string line = raw.Replace("\r", "");
                    int at = line.IndexOf(pid, StringComparison.OrdinalIgnoreCase);
                    if (at < 0) continue;
                    string ver = line.Substring(at + pid.Length).Trim().Split(new[] { ' ', '\t' }, StringSplitOptions.RemoveEmptyEntries).FirstOrDefault() ?? "";
                    if (Regex.IsMatch(ver, @"^\d")) return ver;
                }
            }
            catch (Exception) { }
            return "";
        }

        // Installeur qui s'est arrêté en attendant quelqu'un : 1602 (annulé) et 1601 (service occupé par une demande
        // interactive) viennent de l'installeur, pas de winget, et se lisent dans sa sortie.
        static readonly Regex InteractiveInstaller = new Regex(@"exit code:?\s*(?:1602|1601)\b", RegexOptions.IgnoreCase);

        // Échecs répétés d'un même logiciel : { identifiant : "version attendue|code|nombre" }. Un logiciel qui échoue
        // trois fois de suite avec le même code n'a aucune raison de réussir la quatrième : il passe de côté.
        static readonly string WingetFailPath = Path.Combine(Root, "winget-fails.json");

        static Dictionary<string, string> LoadWingetFails()
        {
            var fails = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            try
            {
                var data = File.Exists(WingetFailPath) ? new JavaScriptSerializer().DeserializeObject(File.ReadAllText(WingetFailPath)) as Dictionary<string, object> : null;
                if (data != null) foreach (var pair in data) fails[pair.Key] = Convert.ToString(pair.Value);
            }
            catch (Exception e) { Log("winget-fails.json : " + e.Message); }
            return fails;
        }

        static void SaveWingetFails(Dictionary<string, string> fails)
        {
            try { SaveJson(WingetFailPath, fails); }
            catch (Exception e) { Log("winget-fails.json : " + e.Message); }
        }

        static int RememberFailure(string pid, int code)
        {
            var fails = LoadWingetFails();
            string seen;
            lastExport.TryGetValue(pid, out seen);
            string key = (seen ?? "") + "|" + unchecked((uint)code).ToString("X8");
            string previous;
            int count = 1;
            if (fails.TryGetValue(pid, out previous) && previous.StartsWith(key + "|", StringComparison.Ordinal))
            {
                int before;
                if (int.TryParse(previous.Substring(key.Length + 1), out before)) count = before + 1;
            }
            fails[pid] = key + "|" + count;
            SaveWingetFails(fails);
            return count;
        }

        static void ForgetFailure(string pid)
        {
            var fails = LoadWingetFails();
            if (fails.Remove(pid)) SaveWingetFails(fails);
        }

        // Met un logiciel de côté avec sa raison : plus remonté par l'inventaire tant que sa version installée ne change
        // pas (même mécanisme que « introuvable/rien d'applicable », étendu aux installeurs retirés et aux faux positifs).
        static void SetAside(string pid, string reason, List<string> lines, Action<string, string> markPkg, bool keep = false)
        {
            lines.Add(Lang.T("Non mis à jour : ", "Not updated: ", "No actualizado: ") + pid + " — " + reason
                + Lang.T(" (plus proposé tant que sa version ne change pas)", " (no longer offered until its version changes)",
                         " (ya no se propone mientras su versión no cambie)"));
            var skip = LoadWingetSkip();
            string seen;
            skip[pid] = new Aside { Version = lastExport.TryGetValue(pid, out seen) ? seen : "", Reason = reason, Keep = keep };
            SaveWingetSkip(skip);
            ForgetFailure(pid);
            if (markPkg != null) markPkg(pid, "ok");
        }

        // Repli : télécharge l'installeur officiel indiqué par le serveur, vérifie sa signature Authenticode (éditeur
        // attendu), puis le pose en silence. Sert aux logiciels dont le fichier du manifeste winget a été retiré (HWiNFO).
        static readonly Dictionary<string, string> DirectSilent = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase) {
            { "inno", "/SP- /VERYSILENT /SUPPRESSMSGBOXES /NORESTART" }, { "nullsoft", "/S" },
            { "msi", "/qn /norestart" }, { "wix", "/qn /norestart" }, { "burn", "/quiet /norestart" } };

        static readonly Regex Sha256Hex = new Regex("^[0-9a-f]{64}$");

        static bool DirectInstall(string pid, Dictionary<string, object> desc, List<string> lines, Action<string, string> markPkg)
        {
            string url = Str(desc, "url"), type = Str(desc, "type"), args = Str(desc, "args"), signer = Str(desc, "signer");
            string sha = Str(desc, "sha256").ToLowerInvariant();
            // Installeur gardé par loco (le poste ne peut pas le télécharger lui-même : réseau filtré) : pris sur loco, avec
            // l'autorité de loco, et vérifié par la somme SHA-256 du manifeste winget — comme winget l'aurait vérifié.
            bool fromLoco = url.StartsWith("/win/files/", StringComparison.Ordinal) && url.IndexOf("..", StringComparison.Ordinal) < 0
                            && Sha256Hex.IsMatch(sha) && agentServer != "";
            if (!fromLoco && !(url.StartsWith("https://", StringComparison.OrdinalIgnoreCase)))
            {
                lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + Lang.T(" : source de repli invalide", " : invalid fallback source", " : origen de reserva no válido"));
                if (markPkg != null) markPkg(pid, "failed");
                return false;
            }
            string ext = Path.GetExtension(url.Split('?')[0]);
            if (ext == "" || ext.Length > 5) ext = ".exe";
            string file = Path.Combine(Path.GetTempPath(), "loco-dl-" + Guid.NewGuid().ToString("N") + ext);
            string source = fromLoco ? Lang.T(" (installeur servi par loco)", " (installer served by loco)", " (instalador servido por loco)")
                                     : Lang.T(" (installeur de l'éditeur)", " (publisher installer)", " (instalador del editor)");
            try
            {
                if (fromLoco)
                {
                    Download(agentServer.TrimEnd('/') + url, file);
                    if (Sha256File(file) != sha)
                    {
                        lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + Lang.T(" : somme SHA-256 de l'installeur servi par loco invalide (installeur ignoré)",
                            " : invalid SHA-256 checksum of the installer served by loco (installer skipped)", " : suma SHA-256 del instalador servido por loco no válida (instalador ignorado)"));
                        if (markPkg != null) markPkg(pid, "failed");
                        return false;
                    }
                }
                else
                {
                    Download(url, file, (s, cert, chain, errors) => errors == SslPolicyErrors.None);   // éditeur tiers : racines du système
                    if (!PublisherTrusted(file, signer))
                    {
                        lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + Lang.T(" : signature de l'éditeur non vérifiée (installeur ignoré)",
                            " : publisher signature not verified (installer skipped)", " : firma del editor no verificada (instalador ignorado)"));
                        if (markPkg != null) markPkg(pid, "failed");
                        return false;
                    }
                }
                if (args == "") { string d; args = DirectSilent.TryGetValue(type ?? "", out d) ? d : "/S"; }
                string output;
                bool msi = ext.Equals(".msi", StringComparison.OrdinalIgnoreCase) || type == "msi" || type == "wix";
                int code = msi ? RunCapture("msiexec.exe", "/i \"" + file + "\" " + args, InstallerTimeout, out output, null)
                               : RunCapture(file, args, InstallerTimeout, out output, null);
                uint r = unchecked((uint)code);
                if (code == 0 || r == 0x8A15010D || r == 0x8A150109 || r == 0x8A15010B || code == 3010)   // 3010 : redémarrage MSI
                {
                    lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + pid + source);
                    if (markPkg != null) markPkg(pid, "ok");
                    return true;
                }
                lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : " + WingetMessage(output, code)
                    + Lang.T(" (installeur de l'éditeur ; réessayé à la prochaine mise à jour)", " (publisher installer; will be retried at the next update)",
                             " (instalador del editor; se reintentará en la próxima actualización)"));
                if (markPkg != null) markPkg(pid, "failed");
                return false;
            }
            catch (Exception e)
            {
                lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : " + e.Message.Trim()
                    + Lang.T(" (installeur de l'éditeur)", " (publisher installer)", " (instalador del editor)"));
                if (markPkg != null) markPkg(pid, "failed");
                return false;
            }
            finally { try { File.Delete(file); } catch (Exception) { } }
        }

        // Pilote NVIDIA demandé depuis loco : installeur officiel (adresse download.nvidia.com donnée par le serveur), signé par
        // NVIDIA (Authenticode vérifié), posé sans fenêtre ni redémarrage. Réussi quand Windows rapporte la version voulue.
        static readonly Regex NvidiaUrl = new Regex(@"^https://(?:[a-z]{2}|international)\.download\.nvidia\.com/Windows/\d{3}\.\d{2}/[A-Za-z0-9._-]+\.exe$");
        static readonly Regex NvidiaVer = new Regex(@"^\d{3}\.\d{2}$");

        static bool InstallGpuDriver(Dictionary<string, object> cmd, List<string> lines, Action<string, int> step)
        {
            string url = Str(cmd, "url"), version = Str(cmd, "version"), signer = Str(cmd, "signer");
            if (signer == "") signer = "NVIDIA Corporation";
            if (!NvidiaUrl.IsMatch(url) || !NvidiaVer.IsMatch(version) || !url.Contains("/" + version + "/"))
            {
                lines.Add(Lang.T("Adresse ou version du pilote invalide : rien n'est installé.", "Invalid driver address or version: nothing installed.",
                                 "Dirección o versión del controlador no válida: no se instala nada."));
                return false;
            }
            string before = HardwareInfo.NvidiaInstalled();
            if (before == "")
            {
                lines.Add(Lang.T("Aucune carte NVIDIA sur ce poste : rien n'est installé.", "No NVIDIA card on this machine: nothing installed.",
                                 "Ninguna tarjeta NVIDIA en este equipo: no se instala nada."));
                return false;
            }
            string drive = Path.GetPathRoot(Environment.GetFolderPath(Environment.SpecialFolder.Windows));
            try
            {
                if (new DriveInfo(drive).AvailableFreeSpace < (4L << 30))
                {
                    lines.Add(Lang.T("Moins de 4 Go libres sur ", "Less than 4 GB free on ", "Menos de 4 GB libres en ") + drive
                        + Lang.T(" : l'installeur (1 Go) et ses fichiers n'y tiendraient pas.", ": the installer (1 GB) and its files would not fit.",
                                 ": el instalador (1 GB) y sus archivos no cabrían."));
                    return false;
                }
            }
            catch (Exception) { }
            string dir = Path.Combine(Root, "gpu-driver");
            Directory.CreateDirectory(dir);
            string file = Path.Combine(dir, version + ".exe");
            try
            {
                step("download", 0);
                Download(url, file, (s, cert, chain, errors) => errors == SslPolicyErrors.None, percent => step("download", percent));   // racines du système
                step("signature", -1);
                if (!PublisherTrusted(file, signer))
                {
                    lines.Add(Lang.T("ÉCHEC : installeur non signé par ", "FAILED: installer not signed by ", "FALLO: instalador no firmado por ") + signer
                        + Lang.T(" (rien n'est installé).", " (nothing installed).", " (no se instala nada)."));
                    return false;
                }
                step("install", -1);
                int code = RunInstaller(file, "-s -noreboot -noeula -nofinish");
                string after = HardwareInfo.NvidiaInstalled();
                if (after == version)
                {
                    lines.Add(Lang.T("OK : pilote NVIDIA ", "OK: NVIDIA driver ", "OK: controlador NVIDIA ") + version
                        + Lang.T(" installé (avant : ", " installed (before: ", " instalado (antes: ") + before + ").");
                    return true;
                }
                if (code == 0)
                {
                    lines.Add(Lang.T("Installeur terminé sans erreur, mais Windows rapporte encore le pilote ", "Installer finished without error, but Windows still reports driver ",
                                     "El instalador terminó sin error, pero Windows aún indica el controlador ") + after
                        + Lang.T(" : redémarrez le poste pour charger le ", ": restart the machine to load ", ": reinicie el equipo para cargar el ") + version + ".");
                    return true;
                }
                lines.Add(Lang.T("ÉCHEC : l'installeur NVIDIA s'est arrêté avec le code 0x", "FAILED: the NVIDIA installer stopped with code 0x",
                                 "FALLO: el instalador de NVIDIA se detuvo con el código 0x") + unchecked((uint)code).ToString("X8")
                    + Lang.T(" ; pilote en place : ", "; driver in place: ", "; controlador actual: ") + after
                    + Lang.T(". Journaux de l'installeur : C:\\ProgramData\\NVIDIA Corporation\\Installer2.", ". Installer logs: C:\\ProgramData\\NVIDIA Corporation\\Installer2.",
                             ". Registros del instalador: C:\\ProgramData\\NVIDIA Corporation\\Installer2."));
                return false;
            }
            catch (Exception e)
            {
                lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + e.Message.Trim());
                return false;
            }
            finally
            {
                try { File.Delete(file); } catch (Exception) { }
                // L'installeur s'extrait dans C:\NVIDIA\DisplayDriver\<version> et l'y laisse (plus d'un gigaoctet).
                try
                {
                    string extracted = Path.Combine(drive, "NVIDIA", "DisplayDriver", version);
                    if (Directory.Exists(extracted)) Directory.Delete(extracted, true);
                }
                catch (Exception) { }
            }
        }

        // Téléchargement refusé ou coupé pendant une installation. Le proxy WinHTTP posé par loco vaut pour tout le
        // poste (WinHTTP ne sait viser ni un domaine ni un fichier PAC) : si sa portée est « Windows Update », le
        // proxy refuse les serveurs des éditeurs et winget ne peut plus rien télécharger. Codes rencontrés en vrai :
        // 0x80190193 (HTTP 403 du proxy), 0x80072EFF (liaison réinitialisée), 0x80072F19, 0x80072EFE, 0x80072EE2,
        // 0x80072EE7 (nom introuvable).
        static bool DownloadRefused(int code)
        {
            switch (unchecked((uint)code))
            {
                case 0x80190193: case 0x80072EFF: case 0x80072F19:
                case 0x80072EFE: case 0x80072EE2: case 0x80072EE7: return true;
                default: return false;
            }
        }

        // Ce que le proxy de loco relaie (« all », « wu »), lu dans la réponse du serveur à chaque contact ; « off » sans
        // proxy, vide avec un serveur d'avant la 2.217.1 qui ne le disait pas.
        static volatile string wuProxyMode = "";

        static void RememberProxyMode(Dictionary<string, object> answer)
        {
            object v;
            if (!answer.TryGetValue("wu_proxy", out v)) return;
            var d = v as Dictionary<string, object>;
            wuProxyMode = d == null ? "off" : Str(d, "mode");
        }

        // Serveur d'où winget télécharge, lu dans sa sortie (« Downloading https://… », « Téléchargement en cours
        // https://… ») ; à défaut, la dernière adresse qu'elle cite.
        static readonly Regex DownloadUrl = new Regex(@"https?://([A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+)", RegexOptions.IgnoreCase);
        static readonly Regex DownloadWord = new Regex(@"download|t[ée]l[ée]charg|descarg|herunterge", RegexOptions.IgnoreCase);

        static string DownloadHost(string output)
        {
            string host = "", any = "";
            foreach (string line in (output ?? "").Split('\n'))
            {
                var m = DownloadUrl.Match(line);
                if (!m.Success) continue;
                any = m.Groups[1].Value;
                if (DownloadWord.IsMatch(line)) host = any;
            }
            return (host != "" ? host : any).ToLowerInvariant();
        }

        // Le nom se résout-il depuis le poste ? Borné : un DNS qui ne répond pas fait attendre une dizaine de secondes.
        static bool Resolves(string host)
        {
            try
            {
                var pending = Dns.BeginGetHostAddresses(host, null, null);
                if (!pending.AsyncWaitHandle.WaitOne(15000)) return false;
                return Dns.EndGetHostAddresses(pending).Length > 0;
            }
            catch (Exception) { return false; }
        }

        // Pourquoi le téléchargement a échoué, avec le serveur en cause. Vu chez un collègue : le DNS de son réseau ne
        // répondait pas pour le site d'un VPN (filtrage), winget rendait 0x80072EE7, et loco accusait le proxy… qui
        // relayait déjà tout et n'avait même pas vu passer la demande.
        static string DownloadHint(int code, string output)
        {
            if (!DownloadRefused(code)) return "";
            string host = DownloadHost(output);
            if (unchecked((uint)code) == 0x80072EE7)          // nom introuvable : la résolution se fait sur le poste
            {
                if (host == "")
                    return Lang.T(" — nom du serveur de téléchargement introuvable : DNS du poste à vérifier",
                                  " — download server name not found: check this machine's DNS",
                                  " — nombre del servidor de descarga no encontrado: compruebe el DNS del equipo");
                if (!Resolves(host))
                    return Lang.T(" — " + host + " introuvable depuis ce poste : son DNS ne résout pas ce nom (site filtré par le réseau, ou DNS en panne)",
                                  " — " + host + " not found from this machine: its DNS does not resolve this name (site filtered by the network, or DNS down)",
                                  " — " + host + " no encontrado desde este equipo: su DNS no resuelve este nombre (sitio filtrado por la red, o DNS caído)");
                return Lang.T(" — " + host + " était introuvable pendant le téléchargement : coupure passagère du DNS du poste",
                              " — " + host + " could not be found during the download: brief outage of this machine's DNS",
                              " — " + host + " no se encontraba durante la descarga: corte pasajero del DNS del equipo");
            }
            bool locoProxy = File.Exists(WuProxyMarker);
            // Le proxy ne relaie que Windows Update (ou serveur trop ancien pour le dire) : c'est lui qui refuse les éditeurs.
            if (locoProxy && (wuProxyMode == "wu" || wuProxyMode == ""))
                return Lang.T(" — téléchargement refusé par le proxy du poste : sur la page Windows Update, « Ce que le proxy relaie » doit être « Tout le trafic »",
                              " — download refused by this machine's proxy: on the Windows Update page, \"What the proxy relays\" must be \"All traffic\"",
                              " — descarga rechazada por el proxy del equipo: en la página Windows Update, «Lo que retransmite el proxy» debe ser «Todo el tráfico»");
            string from = host != "" ? host : Lang.T("le serveur de l'éditeur", "the publisher's server", "el servidor del editor");
            if (locoProxy)
                return Lang.T(" — téléchargement depuis " + from + " impossible : accès Internet du poste ou du serveur loco (son proxy relaie tout) à vérifier — pare-feu, filtrage",
                              " — download from " + from + " impossible: check the Internet access of this machine or of the loco server (its proxy relays everything) — firewall, filtering",
                              " — descarga desde " + from + " imposible: compruebe el acceso a Internet del equipo o del servidor loco (su proxy lo retransmite todo) — cortafuegos, filtrado");
            return Lang.T(" — téléchargement depuis " + from + " impossible : accès Internet du poste à vérifier (pare-feu, filtrage)",
                          " — download from " + from + " impossible: check this machine's Internet access (firewall, filtering)",
                          " — descarga desde " + from + " imposible: compruebe el acceso a Internet del equipo (cortafuegos, filtrado)");
        }

        // Fichier du logiciel encore tenu par un processus (0x80070020, 0x80070021) : l'installeur ne peut pas le
        // remplacer. La panne n'est pas dans le logiciel — il sera repris, et un redémarrage du poste libère le fichier.
        static bool FileLocked(int code)
        {
            uint r = unchecked((uint)code);
            return r == 0x80070020 || r == 0x80070021;
        }

        static string LockedFileHint(int code)
        {
            if (!FileLocked(code)) return "";
            return Lang.T(" — un fichier du logiciel est encore utilisé sur ce poste : il sera repris, un redémarrage le libère",
                          " — a file of this software is still in use on the machine: it will be retried, a reboot releases it",
                          " — un archivo del programa sigue en uso en el equipo: se reintentará, un reinicio lo libera");
        }

        // Échecs dont la cause est ailleurs que dans le logiciel : ils ne comptent pas dans les trois essais qui mettent
        // un logiciel de côté, sinon un proxy mal réglé ou un poste occupé le feraient disparaître de la liste.
        static bool Elsewhere(int code)
        {
            return DownloadRefused(code) || FileLocked(code);
        }

        // Windows Installer déjà occupé. Le code de winget ne suffit pas : quand c'est l'installeur lancé par winget
        // qui renvoie 1618, winget rend « échec de l'installeur » (0x8A150006) et met le vrai code dans sa sortie.
        static readonly Regex MsiBusyOutput = new Regex(@"exit code:?\s*(?:1618|-2147023278|0x80070652)\b", RegexOptions.IgnoreCase);

        static bool MsiBusy(int code, string output = null)
        {
            uint result = unchecked((uint)code);
            if (result == 1618 || result == 0x80070652 || result == 0x8A150102) return true;
            return output != null && MsiBusyOutput.IsMatch(output);
        }

        // Attente maximale du verrou de Windows Installer, avant chaque logiciel et entre deux tentatives.
        const int MsiWaitSeconds = 600;

        // Windows Installer reste pris : la série s'arrête et le dit une seule fois, en nommant ce qui le tient. Les
        // logiciels non traités ne sont pas comptés en échec — ils n'ont même pas été essayés.
        static void MsiStopsSeries(int done, List<string> lines)
        {
            string holders = MsiHolders();
            lines.Add(Lang.T("Logiciels : arrêt après ", "Software: stopped after ", "Programas: detenido tras ")
                + done + Lang.T(" logiciel(s) — Windows Installer reste occupé", " software item(s) — Windows Installer is still busy", " programa(s) — Windows Installer sigue ocupado")
                + (holders == "" ? "" : " (" + holders + ")") + ". "
                + Lang.T("Les suivants seront repris à la prochaine mise à jour ; un redémarrage du poste libère le verrou.",
                         "The rest will be picked up at the next update; rebooting the machine releases the lock.",
                         "El resto se retomará en la próxima actualización; reiniciar el equipo libera el bloqueo."));
        }

        static int RunWingetUpgrade(string winget, string arguments, string libraries, List<string> lines, out string output)
        {
            int code = RunCapture(winget, arguments, InstallerTimeout, out output, libraries, InstallerStallSeconds);
            // Occupé (1618) : ce qui occupe Windows Installer est arrêté, puis l'installation est relancée.
            for (int attempt = 0; attempt < 2 && MsiBusy(code, output); attempt++)
            {
                if (!ReleaseInstaller(lines)) break;
                code = RunCapture(winget, arguments, InstallerTimeout, out output, libraries, InstallerStallSeconds);
            }
            return code;
        }

        // ---- Réinstallation d'un logiciel que winget ne peut pas mettre à niveau -----------------------------------
        // « The install technology is different from the current version installed » (0x8A15008E) : l'éditeur a changé
        // d'installeur entre deux versions (Audacity, passé d'un EXE à un autre type), et winget refuse de poser la
        // nouvelle par-dessus l'ancienne. La seule voie est de désinstaller puis de réinstaller.

        // Réparations déjà tentées : { identifiant : version installée à ce moment-là }. Une réparation qui n'aboutit pas
        // n'est pas rejouée à chaque mise à jour du poste ; une demande explicite depuis loco la rejoue quand même.
        static readonly string WingetRepairPath = Path.Combine(Root, "winget-repair.json");

        static Dictionary<string, string> LoadWingetRepairs()
        {
            var tried = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            try
            {
                var data = File.Exists(WingetRepairPath)
                    ? new JavaScriptSerializer().DeserializeObject(File.ReadAllText(WingetRepairPath)) as Dictionary<string, object> : null;
                if (data != null) foreach (var pair in data) tried[pair.Key] = Convert.ToString(pair.Value);
            }
            catch (Exception e) { Log("winget-repair.json : " + e.Message); }
            return tried;
        }

        static bool RepairAlreadyTried(string pid)
        {
            string done, seen;
            if (!LoadWingetRepairs().TryGetValue(pid, out done)) return false;
            lastExport.TryGetValue(pid, out seen);
            return done == (seen ?? "");            // même version installée : la réparation a déjà eu sa chance
        }

        // Oublie qu'une réparation a été tentée : une demande explicite depuis loco rend sa chance au logiciel.
        static void ForgetRepair(string pid)
        {
            var tried = LoadWingetRepairs();
            if (!tried.Remove(pid)) return;
            try { SaveJson(WingetRepairPath, tried); }
            catch (Exception e) { Log("winget-repair.json : " + e.Message); }
        }

        static void RememberRepair(string pid)
        {
            var tried = LoadWingetRepairs();
            string seen;
            lastExport.TryGetValue(pid, out seen);
            tried[pid] = seen ?? "";
            try { SaveJson(WingetRepairPath, tried); }
            catch (Exception e) { Log("winget-repair.json : " + e.Message); }
        }

        // Logiciels qu'une réparation a désinstallés et pas encore reposés : { identifiant : essais }. Un poste qui
        // s'arrête entre la désinstallation et l'installation ne doit pas perdre son logiciel : la pose est reprise à la
        // mise à jour suivante, trois fois au plus.
        static readonly string WingetMissingPath = Path.Combine(Root, "winget-missing.json");

        static Dictionary<string, string> LoadMissing()
        {
            var missing = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            try
            {
                var data = File.Exists(WingetMissingPath)
                    ? new JavaScriptSerializer().DeserializeObject(File.ReadAllText(WingetMissingPath)) as Dictionary<string, object> : null;
                if (data != null) foreach (var pair in data) missing[pair.Key] = Convert.ToString(pair.Value);
            }
            catch (Exception e) { Log("winget-missing.json : " + e.Message); }
            return missing;
        }

        static void SaveMissing(Dictionary<string, string> missing)
        {
            try
            {
                if (missing.Count == 0) File.Delete(WingetMissingPath);
                else SaveJson(WingetMissingPath, missing);
            }
            catch (Exception e) { Log("winget-missing.json : " + e.Message); }
        }

        static void SetMissing(string pid, string tries)
        {
            var missing = LoadMissing();
            missing[pid] = tries;
            SaveMissing(missing);
        }

        static void ClearMissing(string pid)
        {
            var missing = LoadMissing();
            if (missing.Remove(pid)) SaveMissing(missing);
        }

        static readonly string WingetInstallArgs = " --exact --source winget --silent --accept-package-agreements --accept-source-agreements --disable-interactivity";

        // Repose ce qu'une réparation a laissé désinstallé (poste arrêté au mauvais moment, installation refusée).
        static void RestoreMissing(string winget, string libraries, List<string> lines, Action<string, string> markPkg)
        {
            var missing = LoadMissing();
            if (missing.Count == 0) return;
            foreach (string pid in missing.Keys.ToList())
            {
                int tries;
                if (!int.TryParse(missing[pid], out tries) || tries >= 3) continue;    // on n'insiste pas sans fin
                lines.Add(Lang.T("  ", "  ", "  ") + pid
                    + Lang.T(" est absent depuis une réinstallation interrompue : nouvelle pose",
                             " has been missing since an interrupted reinstallation: installing it again",
                             " falta desde una reinstalación interrumpida: se vuelve a instalar"));
                if (markPkg != null) markPkg(pid, "running");
                string outp;
                int code = RunCapture(winget, "install --id \"" + pid + "\"" + WingetInstallArgs,
                                      InstallerTimeout, out outp, libraries, InstallerStallSeconds);
                if (Installed(code))
                {
                    missing.Remove(pid);
                    lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + pid + Lang.T(" réinstallé", " reinstalled", " reinstalado"));
                    if (markPkg != null) markPkg(pid, "ok");
                }
                else
                {
                    missing[pid] = (tries + 1).ToString();
                    lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : "
                        + Lang.T("réinstallation impossible : ", "reinstallation impossible: ", "reinstalación imposible: ")
                        + WingetMessage(outp, code));
                    if (markPkg != null) markPkg(pid, "failed");
                }
            }
            SaveMissing(missing);
        }

        // Dossier contenant un manifeste téléchargé (fichiers .yaml), pour réinstaller sans redemander le réseau.
        static string ManifestDir(string root)
        {
            try
            {
                foreach (string yaml in Directory.GetFiles(root, "*.yaml", SearchOption.AllDirectories))
                    return Path.GetDirectoryName(yaml);
            }
            catch (Exception) { }
            return "";
        }

        // Désinstalle puis réinstalle. L'installeur est TÉLÉCHARGÉ D'ABORD : si le téléchargement échoue, rien n'est
        // désinstallé et le poste garde son logiciel. La réinstallation se fait depuis le manifeste téléchargé quand
        // winget en a déposé un (plus de réseau à ce moment-là), sinon depuis la source winget.
        static bool Reinstall(string pid, string winget, string libraries, List<string> lines, Action<string, string> markPkg, bool forced)
        {
            string dir = Path.Combine(Path.GetTempPath(), "loco-reinstall-" + Guid.NewGuid().ToString("N"));
            const string common = " --exact --disable-interactivity --accept-source-agreements";
            try
            {
                Directory.CreateDirectory(dir);
                string outp;
                int dl = RunCapture(winget, "download --id \"" + pid + "\" --source winget --download-directory \"" + dir + "\""
                                    + common + " --accept-package-agreements", InstallerTimeout, out outp, libraries);
                // winget d'avant 1.6 ne connaît pas « download » : sans ce garde-fou, on ne désinstalle rien de soi-même.
                bool noDownloadCommand = (outp ?? "").IndexOf("Unrecognized command", StringComparison.OrdinalIgnoreCase) >= 0
                                      || (outp ?? "").IndexOf("Commande non reconnue", StringComparison.OrdinalIgnoreCase) >= 0;
                if (dl != 0 && !(noDownloadCommand && forced))
                {
                    lines.Add(Lang.T("  réinstallation abandonnée : l'installeur n'a pas pu être téléchargé (",
                                     "  reinstallation abandoned: the installer could not be downloaded (",
                                     "  reinstalación abandonada: no se pudo descargar el instalador (")
                        + WingetMessage(outp, dl) + Lang.T(") — rien n'a été désinstallé", ") — nothing was uninstalled", ") — no se desinstaló nada"));
                    return false;
                }
                if (!ReleaseInstaller(lines))
                {
                    lines.Add(Lang.T("  réinstallation reportée : Windows Installer reste occupé — rien n'a été désinstallé",
                                     "  reinstallation postponed: Windows Installer is still busy — nothing was uninstalled",
                                     "  reinstalación postergada: Windows Installer sigue ocupado — no se desinstaló nada"));
                    return false;
                }
                string unOut;
                int un = RunCapture(winget, "uninstall --id \"" + pid + "\"" + common + " --silent",
                                    InstallerTimeout, out unOut, libraries, InstallerStallSeconds);
                uint ur = unchecked((uint)un);
                if (un != 0 && ur != 0x8A150014 && ur != 0x8A150103)      // introuvable / déjà absent : la suite peut se faire
                {
                    lines.Add(Lang.T("  réinstallation abandonnée : la désinstallation a échoué (",
                                     "  reinstallation abandoned: the uninstall failed (",
                                     "  reinstalación abandonada: la desinstalación falló (")
                        + WingetMessage(unOut, un) + Lang.T(") — le logiciel est resté en place", ") — the software is still in place", ") — el programa sigue instalado"));
                    return false;
                }
                // Désinstallé : à partir d'ici, le poste n'a plus ce logiciel. Le marqueur garantit qu'il sera reposé,
                // même si le poste s'arrête avant la fin de l'installation.
                SetMissing(pid, "0");
                string manifest = ManifestDir(dir), inOut = "";
                int ins = 0;
                bool posed = false;
                if (manifest != "")
                {
                    // Posé depuis ce qui vient d'être téléchargé : plus rien à demander au réseau à cette étape.
                    ins = RunCapture(winget, "install --manifest \"" + manifest + "\"" + common + " --silent --accept-package-agreements",
                                     InstallerTimeout, out inOut, libraries, InstallerStallSeconds);
                    posed = Installed(ins);
                }
                if (!posed)                                               // manifeste absent ou refusé : par la source
                {
                    ins = RunCapture(winget, "install --id \"" + pid + "\"" + WingetInstallArgs,
                                     InstallerTimeout, out inOut, libraries, InstallerStallSeconds);
                    posed = Installed(ins);
                }
                if (posed)
                {
                    lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + pid
                        + Lang.T(" réinstallé (désinstallé puis reposé dans sa dernière version)",
                                 " reinstalled (uninstalled, then put back in its latest version)",
                                 " reinstalado (desinstalado y vuelto a poner en su última versión)")
                        + (unchecked((uint)ins) == 0x8A150109 || unchecked((uint)ins) == 0x8A15010B
                            ? Lang.T(" — redémarrage nécessaire", " — reboot required", " — reinicio necesario") : ""));
                    ForgetFailure(pid);
                    ClearMissing(pid);
                    if (markPkg != null) markPkg(pid, "ok");
                    return true;
                }
                lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : "
                    + Lang.T("désinstallé, mais la réinstallation a échoué : ", "uninstalled, but the reinstallation failed: ",
                             "desinstalado, pero la reinstalación falló: ") + WingetMessage(inOut, ins)
                    + Lang.T(" — à réinstaller depuis loco ou sur le poste", " — reinstall it from loco or on the machine",
                             " — reinstálelo desde loco o en el equipo"));
                if (markPkg != null) markPkg(pid, "failed");
                return false;
            }
            catch (Exception e)
            {
                lines.Add(Lang.T("  réinstallation : ", "  reinstallation: ", "  reinstalación: ") + e.Message);
                return false;
            }
            finally
            {
                try { Directory.Delete(dir, true); } catch (Exception) { }
            }
        }

        // Codes de winget qui veulent dire « c'est posé » : succès, déjà à jour, ou posé en attendant un redémarrage.
        static bool Installed(int code)
        {
            uint r = unchecked((uint)code);
            return code == 0 || r == 0x8A15010D || r == 0x8A150109 || r == 0x8A15010B;
        }

        // Logiciels hors catalogue choisis dans loco : mis à jour un à un par winget, en silence, au compte SYSTEM.
        // Codes de winget : 0x8A150014 (introuvable pour la mise à jour) et 0x8A15002B (rien d'applicable) : mis de côté,
        // sans échec ; 0x8A15010D (déjà installé) ; 0x8A150109 et 0x8A15010B : installé, un redémarrage termine l'installation.
        static bool UpgradeSoftware(object idsValue, Dictionary<string, object> fallback, List<string> lines, Progress progress = null, Action<string, string> markPkg = null)
        {
            var ids = new List<string>();
            if (idsValue is IEnumerable && !(idsValue is string))
                foreach (object one in (IEnumerable)idsValue)
                {
                    string pid = Convert.ToString(one);
                    if (WingetIdRe.IsMatch(pid) && !ids.Contains(pid)) ids.Add(pid);
                }
            string libraries;
            string winget = WingetPath(out libraries);
            if (winget == null)
            {
                if (ids.Count == 0) return true;
                lines.Add(Lang.T("Logiciels : winget absent du poste, rien n'est mis à jour.", "Software: winget is not on this machine, nothing updated.", "Programas: winget no está en el equipo, nada actualizado."));
                return false;
            }
            // D'abord reposer ce qu'une réparation précédente a laissé désinstallé : un logiciel ne reste jamais absent.
            RestoreMissing(winget, libraries, lines, markPkg);
            if (ids.Count == 0) return true;
            bool ok = true;
            int rank = 0;
            foreach (string pid in ids)
            {
                if (YieldToAgentUpdate(lines)) return ok;
                rank++;
                // Windows Installer occupé : une installation récente est attendue, une installation figée arrêtée. S'il
                // reste pris, la série s'arrête ici en disant qui le tient — enchaîner dix installations en 1618 n'aide personne.
                int at = rank;
                if (!ReleaseInstaller(lines, MsiWaitSeconds, () => { if (progress != null) progress("msi_wait", pid, at, ids.Count, -1); }))
                {
                    MsiStopsSeries(rank - 1, lines);
                    return false;
                }
                if (progress != null) progress("install", pid, rank, ids.Count, -1);
                if (markPkg != null) markPkg(pid, "running");

                string googleApp;
                if (GoogleUpdaterApps.TryGetValue(pid, out googleApp) && Type.GetTypeFromProgID(GoogleUpdaterProgId) != null)
                {
                    int index = rank;
                    if (!GoogleUpdaterUpgrade(pid, googleApp, lines, markPkg, p => { if (progress != null) progress("install", pid, index, ids.Count, p); })) ok = false;
                    continue;
                }

                // Repli fourni par le serveur : winget ne peut pas mettre ce logiciel à jour sur ce poste (fichier du
                // manifeste retiré par l'éditeur, ex. HWiNFO) → installeur officiel téléchargé et vérifié par signature.
                object descObj;
                if (fallback != null && fallback.TryGetValue(pid, out descObj) && descObj is Dictionary<string, object>)
                {
                    if (!DirectInstall(pid, (Dictionary<string, object>)descObj, lines, markPkg)) ok = false;
                    continue;
                }

                string output;
                string arguments = "upgrade --id \"" + pid + "\" --exact --source winget --silent --accept-package-agreements --accept-source-agreements --disable-interactivity";
                int code = RunWingetUpgrade(winget, arguments, libraries, lines, out output);
                uint result = unchecked((uint)code);
                if (result == 0x8A15002B)
                {
                    // Sur un Windows qui n'est pas en anglais, winget écarte les installeurs « en-US » quand il ne connaît pas la
                    // langue de la version installée (« Installer locale does not match … Preferred Locales: [fr-FR] ») et ne
                    // trouve rien d'applicable. Un second essai les accepte ; un logiciel publié dans la langue du poste a, lui,
                    // déjà été mis à jour au premier.
                    string again;
                    int retry = RunWingetUpgrade(winget, arguments + " --locale en-US", libraries, lines, out again);
                    if (unchecked((uint)retry) != 0x8A15002B) { code = retry; output = again; result = unchecked((uint)retry); }
                }
                if (result == 0x8A150014 || result == 0x8A15002B || result == 0x80190194)
                {
                    // Introuvable pour winget, rien d'applicable, ou installeur retiré par l'éditeur (404, 0x80190194,
                    // sans repli disponible) : mis de côté avec sa raison plutôt que de rester en échec sans fin.
                    SetAside(pid, WingetMessage(output, code), lines, markPkg);
                    continue;
                }
                if (result == 0x8A15008E)
                {
                    // « Technologie d'installation différente de celle du paquet installé » : winget ne peut pas mettre
                    // à niveau par-dessus (Audacity passé d'un installeur à un autre), et réessayer n'y changera rien.
                    // loco le répare lui-même, une fois par version : télécharger, désinstaller, réinstaller. Si la
                    // réparation n'aboutit pas, le logiciel part de côté avec sa raison et le bouton « Réinstaller ».
                    if (!RepairAlreadyTried(pid))
                    {
                        lines.Add(Lang.T("  l'installeur a changé de technologie : réinstallation (désinstallation puis pose de la nouvelle version)",
                                         "  the installer technology changed: reinstalling (uninstall, then install the new version)",
                                         "  el instalador cambió de tecnología: reinstalación (desinstalar y poner la nueva versión)"));
                        RememberRepair(pid);
                        if (!Reinstall(pid, winget, libraries, lines, markPkg, false)) ok = false;
                        continue;
                    }
                    SetAside(pid, Lang.T("l'installeur a changé de technologie et la réinstallation n'a pas abouti : à relancer avec « Réinstaller » dans loco",
                                         "the installer technology changed and the reinstallation did not succeed: run \"Reinstall\" from loco",
                                         "el instalador cambió de tecnología y la reinstalación no funcionó: use «Reinstalar» en loco"), lines, markPkg);
                    continue;
                }
                // Téléchargement impossible : l'installeur n'a jamais tourné. Ni ALLUSERS=1 ni la fermeture du logiciel n'y
                // changent rien — et fermer le logiciel coupait pour rien l'utilisateur (son VPN, vu en vrai).
                bool notDownloaded = DownloadRefused(code);
                if (!notDownloaded && !MsiBusy(code, output) && !(code == 0 || result == 0x8A15010D || result == 0x8A150109 || result == 0x8A15010B))
                {
                    // Le logiciel est installé « pour tout le monde » (ALLUSERS=1) mais winget lance l'installeur pour le profil
                    // par défaut : le MSI refuse (1603, « already installed for everyone, pass ALLUSERS=1 to msiexec »). On réessaie
                    // en passant ALLUSERS=1 à l'installeur (--custom), ce qui met bien à jour la copie « pour tout le monde ».
                    string again;
                    int retry = RunWingetUpgrade(winget, arguments + " --custom ALLUSERS=1", libraries, lines, out again);
                    uint r = unchecked((uint)retry);
                    if (r == 0 || r == 0x8A15010D || r == 0x8A150109 || r == 0x8A15010B || MsiBusy(retry, again))
                    { code = retry; output = again; result = r; }
                }
                if (!notDownloaded && !MsiBusy(code, output) && !(code == 0 || result == 0x8A15010D || result == 0x8A150109 || result == 0x8A15010B))
                {
                    // L'installeur a échoué, le plus souvent parce que le logiciel était ouvert (fichiers verrouillés). On ferme
                    // ses processus SANS confirmation et on réessaie une fois ; l'agent est en SYSTEM, aucune session ouverte requise.
                    int closed = CloseApp(InstallDir(pid, winget, libraries));
                    if (closed > 0)
                    {
                        lines.Add(Lang.T("  logiciel fermé (" + closed + " processus), nouvel essai", "  software closed (" + closed + " processes), retrying", "  programa cerrado (" + closed + " procesos), reintentando"));
                        code = RunWingetUpgrade(winget, arguments, libraries, lines, out output);
                        result = unchecked((uint)code);
                    }
                }
                bool needsDesktop = code == InstallerStalled, retriedInSession = false;
                if (!(code == 0 || result == 0x8A15010D || result == 0x8A150109 || result == 0x8A15010B)
                    && (needsDesktop || InteractiveInstaller.IsMatch(output ?? "")
                        || (output != null && (output.IndexOf("exit code: 3221", StringComparison.OrdinalIgnoreCase) >= 0 || output.IndexOf("C00004", StringComparison.OrdinalIgnoreCase) >= 0))))
                {
                    // Trois installeurs qui n'aboutissent jamais depuis un service : celui qui se termine brutalement en
                    // session 0 (Corsair iCUE, « exit code: 3221226505 » = 0xC0000409), celui qui reste planté sans
                    // rien écrire parce qu'il attend une fenêtre (Epic Online Services ouvre une page d'interface dans
                    // sa désinstallation, invisible en session 0, et tient le verrou de Windows Installer tant qu'elle
                    // n'est pas fermée), et celui qui se dit « annulé » faute d'interface (1602/1601, Microsoft VSTOR).
                    // Tous sont rejoués en SYSTEM dans la session console active, où la fenêtre existe vraiment. Sans
                    // personne de connecté, reporté ; le résultat de la relance est classé normalement.
                    if (needsDesktop)
                        lines.Add(Lang.T("  installeur bloqué (il attend une fenêtre) : arrêté, nouvel essai dans la session ouverte",
                                         "  installer stuck (waiting for a window): stopped, retrying in the signed-in session",
                                         "  instalador bloqueado (espera una ventana): detenido, nuevo intento en la sesión abierta"));
                    string outFile = Path.Combine(Path.GetTempPath(), "loco-session-" + Guid.NewGuid().ToString("N") + ".txt");
                    string bat = Path.ChangeExtension(outFile, ".bat");
                    try
                    {
                        File.WriteAllText(bat, "@echo off\r\nset \"PATH=" + libraries + ";%PATH%\"\r\n\"" + winget + "\" " + arguments + " > \"" + outFile + "\" 2>&1\r\n", Encoding.Default);
                        int? sc = RunInActiveSession("cmd.exe /c \"\"" + bat + "\"\"", InstallerTimeout * 1000);
                        if (sc.HasValue)        // la relance a eu lieu : on prend le code de winget tel quel (succès ou échec de l'éditeur)
                        {
                            try { output = File.ReadAllText(outFile); } catch (Exception) { }
                            code = sc.Value; result = unchecked((uint)code); retriedInSession = true;
                            lines.Add(Lang.T("  rejoué dans la session de l'utilisateur connecté", "  retried in the signed-in user's session", "  reintentado en la sesión del usuario conectado"));
                        }
                        else
                            lines.Add(Lang.T("  installeur à relancer quand un utilisateur sera connecté", "  installer to retry when a user is signed in", "  instalador a reintentar cuando haya un usuario conectado"));
                    }
                    catch (Exception) { }
                    finally { try { File.Delete(bat); } catch (Exception) { } try { File.Delete(outFile); } catch (Exception) { } }
                }
                if (code == 0 || result == 0x8A15010D || result == 0x8A150109 || result == 0x8A15010B)
                {
                    // Faux positif : winget signale une réussite mais la version installée n'a pas bougé → l'éditeur gère
                    // lui-même ses versions ; déjà à jour, inutile de le reproposer indéfiniment.
                    if (code == 0)
                    {
                        string before;
                        lastExport.TryGetValue(pid, out before);
                        if (!string.IsNullOrEmpty(before) && before == InstalledWingetVersion(pid, winget, libraries))
                        {
                            SetAside(pid, Lang.T("déjà à jour (l'éditeur gère lui-même ses versions)", "already up to date (the publisher manages its own versions)", "ya actualizado (el editor gestiona sus propias versiones)"), lines, markPkg);
                            continue;
                        }
                    }
                    if (result == 0x8A150109 || result == 0x8A15010B)
                        lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + pid + Lang.T(" (redémarrage nécessaire)", " (reboot required)", " (reinicio necesario)"));
                    else
                        lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + pid + (code == 0 ? "" : Lang.T(" (déjà à jour)", " (already up to date)", " (ya actualizado)")));
                    ForgetFailure(pid);
                }
                else if (code == InstallerStalled && retriedInSession)
                {
                    // Même dans une session ouverte il reste planté : winget ne le mettra jamais à jour sur ce poste.
                    SetAside(pid, Lang.T("son installeur reste bloqué, même dans la session de l'utilisateur : à mettre à jour par son propre programme",
                                         "its installer stays stuck, even in the signed-in session: update it with its own program",
                                         "su instalador sigue bloqueado, incluso en la sesión del usuario: actualícelo con su propio programa"), lines, markPkg, true);
                    continue;
                }
                else if (InteractiveInstaller.IsMatch(output ?? ""))
                {
                    if (!retriedInSession)
                    {
                        // L'installeur s'est arrêté en attendant quelqu'un (1602 : annulé) et personne n'était connecté :
                        // il aboutira dans une session ouverte. Repris tel quel, et cet échec ne compte pas dans les
                        // trois essais : ce n'est pas le logiciel qui est en faute, c'est le poste qui était vide.
                        ok = false;
                        lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : "
                            + Lang.T("son installeur demande une confirmation : repris quand un utilisateur sera connecté",
                                     "its installer asks for a confirmation: retried when a user is signed in",
                                     "su instalador pide una confirmación: se reintentará cuando haya un usuario conectado"));
                        if (markPkg != null) markPkg(pid, "failed");
                        continue;
                    }
                    // Rejoué dans la session de l'utilisateur et il demande toujours une confirmation : au compte
                    // SYSTEM il n'aboutira jamais seul. Mis de côté avec la raison, pas réessayé en boucle.
                    SetAside(pid, Lang.T("l'installeur demande une confirmation, même dans la session ouverte : installation manuelle nécessaire",
                                         "the installer asks for a confirmation, even in the signed-in session: manual installation needed",
                                         "el instalador pide una confirmación, incluso en la sesión abierta: instalación manual necesaria"), lines, markPkg, true);
                    continue;
                }
                else if (MsiBusy(code, output))
                {
                    // Le verrou de Windows Installer a tenu tout du long : les logiciels suivants échoueraient tous de
                    // la même façon. On arrête la série ici, une seule fois, au lieu d'une cascade de « MSI 1618 ».
                    MsiStopsSeries(rank - 1, lines);
                    return false;
                }
                else
                {
                    // Le logiciel reste éligible à la prochaine mise à jour, mais celle-ci doit signaler son échec.
                    // Même échec trois fois de suite sur la même version : mis de côté jusqu'au changement de version,
                    // pour ne pas repasser une demi-heure dessus à chaque mise à jour du poste.
                    string reason = WingetMessage(output, code) + DownloadHint(code, output) + LockedFileHint(code);
                    // Téléchargement refusé, fichier verrouillé, session absente : la panne n'est pas dans le logiciel
                    // (proxy, poste occupé, personne de connecté). On ne le met pas de côté, sinon un réglage de passage
                    // fait disparaître des logiciels de la liste pour toujours.
                    if (!Elsewhere(code) && RememberFailure(pid, code) >= 3)
                    {
                        SetAside(pid, reason + Lang.T(" — en échec trois fois de suite", " — failed three times in a row",
                                                      " — falló tres veces seguidas"), lines, markPkg);
                        continue;
                    }
                    ok = false;
                    lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + pid + " : " + reason
                        + Lang.T(" (réessayé à la prochaine mise à jour)", " (will be retried at the next update)", " (se reintentará en la próxima actualización)"));
                    if (markPkg != null) markPkg(pid, "failed");
                    continue;
                }
                if (markPkg != null) markPkg(pid, "ok");
            }
            return ok;
        }

        // ------------------------------------------------------------ actions

        // Pile de maintenance (servicing stack) d'abord, comme le fait Windows Update : une mise à jour cumulative peut l'exiger.
        static readonly Regex ServicingStack = new Regex("servicing stack|pile de maintenance|pila de servicio", RegexOptions.IgnoreCase);

        // Où regarder quand une mise à jour Windows échoue : le rapport donne la piste, pas seulement « ÉCHEC ».
        static string UpdateHint(int hresult)
        {
            switch (unchecked((uint)hresult))
            {
                case 0x800F081F:
                case 0x800F0831:
                    return Lang.T("fichiers de Windows manquants ou abîmés sur ce poste : DISM /Online /Cleanup-Image /RestoreHealth puis sfc /scannow, et relancer.",
                                  "Windows files missing or damaged on this machine: DISM /Online /Cleanup-Image /RestoreHealth then sfc /scannow, then retry.",
                                  "archivos de Windows ausentes o dañados en este equipo: DISM /Online /Cleanup-Image /RestoreHealth y luego sfc /scannow, y reintentar.");
                case 0x80073712:
                    return Lang.T("magasin de composants Windows abîmé : DISM /Online /Cleanup-Image /RestoreHealth, puis relancer.",
                                  "Windows component store damaged: DISM /Online /Cleanup-Image /RestoreHealth, then retry.",
                                  "almacén de componentes de Windows dañado: DISM /Online /Cleanup-Image /RestoreHealth, y reintentar.");
                case 0x80070070:
                    return Lang.T("plus assez de place sur le disque système.", "not enough space left on the system disk.", "no queda espacio suficiente en el disco del sistema.");
                case 0x80240034:
                case 0x8024200D:
                    return Lang.T("téléchargement incomplet : vider le cache Windows Update de loco (objets incomplets) puis relancer.",
                                  "incomplete download: clear loco's Windows Update cache (incomplete objects) then retry.",
                                  "descarga incompleta: vaciar la caché de Windows Update de loco (objetos incompletos) y reintentar.");
                default:
                    // Liaison coupée (0x80072EFE et parents) : même remède que partout ailleurs, sans texte en double.
                    return UpdateLinkDown(hresult)
                        ? Lang.T("liaison coupée pendant le téléchargement", "connection dropped during the download",
                                 "conexión cortada durante la descarga") + LinkHint()
                        : "";
            }
        }

        // Mises à jour Windows une par une (téléchargement puis installation), toutes ou seulement celles choisies dans
        // loco (identifiants Windows Update) ; l'avancement part au serveur à chaque étape.
        static bool InstallWindowsUpdates(List<string> lines, HashSet<string> only = null, Progress progress = null, Action<string, string> markPkg = null)
        {
            dynamic session = NewSession();
            if (progress != null) progress("updates", "", 0, 0, -1, "prepare");
            dynamic found = SearchUpdates(session.CreateUpdateSearcher());
            var chosen = new List<object>();
            foreach (dynamic u in found.Updates)
            {
                if (only != null && !only.Contains(Convert.ToString(u.Identity.UpdateID))) continue;
                if (IsBlocked(u)) { lines.Add(Lang.T("Bloquée dans loco, non installée : ", "Blocked in loco, not installed: ", "Bloqueada en loco, no instalada: ") + Convert.ToString(u.Title)); HideUpdate(u); continue; }
                if (IsUpgrade(u)) continue;             // nouvelle version de Windows : seulement sur demande (InstallWindowsUpgrade)
                if ((bool)u.InstallationBehavior.CanRequestUserInput) { lines.Add(Lang.T("Ignorée (interactive) : ", "Skipped (interactive): ", "Omitida (interactiva): ") + u.Title); continue; }
                if (AwaitsReboot(u)) { lines.Add(Lang.T("Déjà installée, en attente du redémarrage : ", "Already installed, waiting for the restart: ", "Ya instalada, a la espera del reinicio: ") + Convert.ToString(u.Title)); continue; }
                if (!(bool)u.EulaAccepted) u.AcceptEula();
                chosen.Add(u);
            }
            chosen = chosen.OrderBy(u => ServicingStack.IsMatch(Convert.ToString(((dynamic)u).Title)) ? 0 : 1).ToList();
            if (chosen.Count == 0) { lines.Add(Lang.T("Windows Update : aucune mise à jour.", "Windows Update: no updates.", "Windows Update: sin actualizaciones.")); return true; }
            lines.Add(Lang.T("Windows Update, mises à jour à installer : ", "Windows Update, updates to install: ", "Windows Update, actualizaciones por instalar: ") + chosen.Count + ".");
            bool ok = true, reboot = false;
            for (int i = 0; i < chosen.Count; i++)
            {
                if (YieldToAgentUpdate(lines)) return ok;
                dynamic u = chosen[i];
                string title = Convert.ToString(u.Title);
                if (markPkg != null) markPkg(title, "running");
                try
                {
                    dynamic coll = Activator.CreateInstance(Type.GetTypeFromProgID("Microsoft.Update.UpdateColl"));
                    coll.Add(u);
                    if (!(bool)u.IsDownloaded)
                    {
                        if (progress != null) progress("updates", title, i + 1, chosen.Count, 100 * i / chosen.Count, "download");
                        dynamic downloader = session.CreateUpdateDownloader();
                        downloader.Updates = coll;
                        downloader.Download();
                    }
                    if (progress != null) progress("updates", title, i + 1, chosen.Count, (100 * i + 40) / chosen.Count, "install");
                    dynamic installer = session.CreateUpdateInstaller();
                    installer.Updates = coll;
                    dynamic result = installer.Install();
                    dynamic r = result.GetUpdateResult(0);
                    int code = (int)r.ResultCode;
                    string state = code == 2 ? "OK" : code == 3 ? Lang.T("OK avec erreurs", "OK with errors", "OK con errores") : code == 4 ? Lang.T("ÉCHEC", "FAILED", "FALLO") : code == 5 ? Lang.T("ANNULÉE", "CANCELLED", "CANCELADA") : "code " + code;
                    if (code >= 4) ok = false;
                    if (markPkg != null) markPkg(title, code >= 4 ? "failed" : "ok");
                    try { if ((code == 2 || code == 3) && ((bool)r.RebootRequired || (bool)result.RebootRequired)) RememberAwaitingReboot(Convert.ToString(u.Identity.UpdateID)); }
                    catch (Exception) { }
                    int hr = (int)r.HResult;
                    lines.Add("  " + state + (hr != 0 ? string.Format(" (0x{0:X8})", hr) : "") + " : " + title);
                    string hint = code >= 4 ? UpdateHint(hr) : "";
                    if (hint != "") lines.Add("  → " + hint);
                    if ((bool)result.RebootRequired) reboot = true;
                }
                catch (Exception e)
                {
                    ok = false;                          // une mise à jour en échec n'empêche pas les suivantes
                    if (markPkg != null) markPkg(title, "failed");
                    lines.Add("  " + Lang.T("ÉCHEC", "FAILED", "FALLO") + " (" + e.Message.Trim() + ") : " + title);
                }
            }
            if (reboot) lines.Add(Lang.T("Redémarrage nécessaire pour terminer.", "Reboot required to finish.", "Reinicio necesario para terminar."));
            if (progress != null && markPkg != null) progress("updates", "", chosen.Count, chosen.Count, 100, "");   // état final des mises à jour
            return ok;
        }

        // Nouvelle version de Windows choisie dans loco (identifiant Windows Update d'une mise à jour « Upgrades ») :
        // téléchargée puis installée ; Windows la termine au redémarrage qui suit. Vrai si elle est installée.
        static bool InstallWindowsUpgrade(string id, List<string> lines, Progress progress, out bool reboot)
        {
            reboot = false;
            dynamic session = NewSession();
            if (progress != null) progress("updates", "", 0, 0, -1, "prepare");
            dynamic target = null;
            foreach (dynamic u in SearchUpdates(session.CreateUpdateSearcher()).Updates)
                if (string.Equals(Convert.ToString(u.Identity.UpdateID), id, StringComparison.OrdinalIgnoreCase) && IsUpgrade(u)) { target = u; break; }
            if (target == null) { lines.Add(Lang.T("Windows Update ne propose plus cette nouvelle version : rien n'a été installé.", "Windows Update no longer offers this new version: nothing was installed.", "Windows Update ya no ofrece esta nueva versión: no se instaló nada.")); return false; }
            string title = Convert.ToString(target.Title);
            if (IsBlocked(target)) { lines.Add(Lang.T("Bloquée dans loco, non installée : ", "Blocked in loco, not installed: ", "Bloqueada en loco, no instalada: ") + title); return false; }
            if (!(bool)target.EulaAccepted) target.AcceptEula();
            dynamic coll = Activator.CreateInstance(Type.GetTypeFromProgID("Microsoft.Update.UpdateColl"));
            coll.Add(target);
            try
            {
                if (!(bool)target.IsDownloaded)
                {
                    if (progress != null) progress("updates", title, 1, 1, 5, "download");
                    dynamic downloader = session.CreateUpdateDownloader();
                    downloader.Updates = coll;
                    downloader.Download();
                }
                if (progress != null) progress("updates", title, 1, 1, 50, "install");
                dynamic installer = session.CreateUpdateInstaller();
                installer.Updates = coll;
                dynamic result = installer.Install();
                dynamic r = result.GetUpdateResult(0);
                int code = (int)r.ResultCode, hr = (int)r.HResult;
                reboot = (bool)result.RebootRequired;
                if (code == 2 || code == 3)
                {
                    lines.Add(Lang.T("Windows Update : nouvelle version installée : ", "Windows Update: new version installed: ", "Windows Update: nueva versión instalada: ") + title + ".");
                    return true;
                }
                lines.Add(Lang.T("ÉCHEC", "FAILED", "FALLO") + " (code " + code + (hr != 0 ? string.Format(", 0x{0:X8}", hr) : "") + ") : " + title);
            }
            catch (Exception e) { lines.Add(Lang.T("ÉCHEC", "FAILED", "FALLO") + " (" + e.Message.Trim() + ") : " + title); }
            return false;
        }

        // Script de la bibliothèque loco : contenu vérifié par son empreinte, exécuté en SYSTEM par PowerShell.
        static int RunScript(Dictionary<string, object> cmd, out string output)
        {
            var script = cmd.ContainsKey("script") ? cmd["script"] as Dictionary<string, object> : null;
            string content = script == null ? "" : Str(script, "content");
            string platform = script == null ? "" : Str(script, "platform");
            bool python = platform == "python";
            if (script == null || (platform != "windows" && !python)) { output = Lang.T("Script destiné à un autre système.", "Script intended for another system.", "Script destinado a otro sistema."); return 1; }
            using (var sha = SHA256.Create())
                if (BitConverter.ToString(sha.ComputeHash(Encoding.UTF8.GetBytes(content))).Replace("-", "").ToLowerInvariant()
                    != Str(script, "sha256").ToLowerInvariant()) { output = Lang.T("Empreinte du script invalide : non exécuté.", "Invalid script fingerprint: not run.", "Huella del script no válida: no ejecutado."); return 1; }
            string python_exe = python ? FindPython() : null;
            if (python && python_exe == null) { output = Lang.T("Python introuvable sur ce poste.", "Python not found on this machine.", "Python no se encuentra en este equipo."); return 1; }
            string dir = Path.Combine(Path.GetTempPath(), "loco-script-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(dir);
            try
            {
                if (python)
                {
                    string file = Path.Combine(dir, "script.py");
                    File.WriteAllText(file, content, new UTF8Encoding(false));
                    // -X utf8 : Python écrit sa sortie en UTF-8 quelle que soit la page de code du poste.
                    return RunCapture(python_exe, "-X utf8 \"" + file + "\"", InstallerTimeout, out output);
                }
                string ps1 = Path.Combine(dir, "script.ps1");
                File.WriteAllText(ps1, content, new UTF8Encoding(true));          // BOM : PowerShell 5.1 lit alors l'UTF-8
                string arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command \"[Console]::OutputEncoding = " +
                                   "[Text.Encoding]::UTF8; & '" + ps1.Replace("'", "''") + "'; exit $LASTEXITCODE\"";
                return RunCapture("powershell.exe", arguments, InstallerTimeout, out output);
            }
            finally { try { Directory.Delete(dir, true); } catch (Exception) { } }
        }

        // Interpréteur Python du poste : le lanceur « py », puis python / python3 dans le PATH. null si aucun.
        static string FindPython()
        {
            foreach (var name in new[] { "py.exe", "python.exe", "python3.exe" })
            {
                string o;
                if (RunCapture("where", name, 10, out o) == 0)
                {
                    string line = (o ?? "").Split('\n')[0].Trim();
                    if (line != "") return line;
                }
            }
            return null;
        }

        // Installeur qui n'écrit plus rien : il attend quelque chose qui n'arrivera jamais depuis un service (une
        // fenêtre, une confirmation). Code rendu par RunCapture dans ce cas, distinct d'un simple dépassement de délai.
        const int InstallerStalled = -2;
        const int InstallerStallSeconds = 600;

        static int RunCapture(string file, string arguments, int timeoutSeconds, out string output, string pathPrefix = null,
                              int stallSeconds = 0)
        {
            var psi = new ProcessStartInfo(file, arguments)
            {
                UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            if (pathPrefix != null)
            {
                psi.EnvironmentVariables["PATH"] = pathPrefix + ";" + (Environment.GetEnvironmentVariable("PATH") ?? "");
                psi.WorkingDirectory = Path.GetDirectoryName(file);
            }
            var text = new StringBuilder();
            var lastLine = new long[] { DateTime.UtcNow.Ticks };       // instant de la dernière ligne lue
            DataReceivedEventHandler collect = (sender, e) =>
            {
                if (e.Data == null) return;
                Interlocked.Exchange(ref lastLine[0], DateTime.UtcNow.Ticks);
                lock (text) if (text.Length < OutputLimit * 2) text.AppendLine(e.Data);
            };
            var started = DateTime.Now;                       // horloge locale, comme CreationDate de Win32_Process
            using (var group = new ProcessGroup())
            using (var p = new Process { StartInfo = psi })
            {
                p.OutputDataReceived += collect; p.ErrorDataReceived += collect;
                p.Start(); group.Add(p); p.BeginOutputReadLine(); p.BeginErrorReadLine();
                bool stalled = false;
                var deadline = DateTime.UtcNow.AddSeconds(timeoutSeconds);
                // Un installeur bloqué ne dit plus rien ET ne fait plus rien. Les deux conditions sont nécessaires :
                // une grosse installation silencieuse consomme du processeur et écrit sur le disque, et on ne doit
                // surtout pas la tuer. Sans groupe mesurable, on ne juge pas : seul le délai global s'applique.
                long activity = group.Activity();
                var quietSince = DateTime.UtcNow;
                while (!p.WaitForExit(2000))
                {
                    if (DateTime.UtcNow >= deadline) break;
                    if (stallSeconds <= 0 || !group.Measurable) continue;
                    long now = group.Activity();
                    if (now < 0) continue;            // compteurs illisibles : on ne juge pas, le délai global suffit
                    if (now != activity || Interlocked.Read(ref lastLine[0]) > quietSince.Ticks)
                    {
                        activity = now;
                        quietSince = DateTime.UtcNow;
                        continue;
                    }
                    if ((DateTime.UtcNow - quietSince).TotalSeconds < stallSeconds) continue;
                    stalled = true;        // ni sortie ni activité depuis dix minutes : il attend quelque chose
                    break;
                }
                if (stalled || !p.HasExited)
                {
                    // Avec ses enfants : un msiexec laissé derrière garderait le verrou de Windows Installer.
                    group.KillTree(p);
                    // Et ce qui tourne dans le service Windows Installer pour lui : sinon l'installation reste ouverte
                    // et toutes les suivantes échouent en 1618 (seulement pour un installeur : stallSeconds > 0).
                    var closed = new List<string>();
                    bool orphan = stallSeconds > 0 && EndOrphanInstallation(started, closed);
                    lock (text) output = text + (stalled
                        ? Lang.T("\nArrêté : plus rien écrit depuis ", "\nStopped: nothing written for ", "\nDetenido: nada escrito desde hace ") + (stallSeconds / 60)
                          + Lang.T(" min (installeur en attente d'une fenêtre ?).", " min (installer waiting for a window?).", " min (¿instalador esperando una ventana?).")
                        : Lang.T("\nArrêté : pas terminé après ", "\nStopped: not finished after ", "\nDetenido: no terminó tras ") + timeoutSeconds + " s.")
                        + (closed.Count > 0 ? "\n" + string.Join("\n", closed.Select(l => l.Trim()).ToArray()) : "");
                    // Une action personnalisée encore en vie au bout du délai attendait quelque chose (une fenêtre,
                    // le plus souvent) : traité comme un installeur bloqué, donc rejoué dans la session ouverte.
                    return stalled || orphan ? InstallerStalled : -1;
                }
                p.WaitForExit();                              // fin de la lecture asynchrone des sorties
                lock (text) output = text.ToString().TrimEnd();
                if (output.Length == 0) output = Lang.T("(aucune sortie)", "(no output)", "(sin salida)");
                return p.ExitCode;
            }
        }

        static int RunInstaller(string file, string arguments)
        {
            var psi = new ProcessStartInfo(file, arguments ?? "") { UseShellExecute = false, CreateNoWindow = true };
            using (var group = new ProcessGroup())
            using (var p = Process.Start(psi))
            {
                group.Add(p);
                if (!p.WaitForExit(InstallerTimeout * 1000))
                {
                    group.KillTree(p);              // avec ses enfants, pour libérer Windows Installer
                    throw new Exception(Lang.T("pas terminé après ", "not finished after ", "no terminó tras ") + InstallerTimeout + Lang.T(" s (options silencieuses à vérifier)", " s (check the silent options)", " s (comprobar las opciones silenciosas)"));
                }
                return p.ExitCode;
            }
        }

        // Étape remontée au serveur (fiche du poste, page du déploiement) : étape, élément, rang, nombre, pourcentage et,
        // pour les mises à jour du système, la phase (préparation, téléchargement, installation).
        internal delegate void Progress(string step, string app, int index, int total, int percent, string phase = "");

        static bool InstallCatalogApps(string server, object appsValue, List<string> lines, Progress progress = null)
        {
            var apps = appsValue as ArrayList ?? new ArrayList();
            if (apps.Count == 0) { lines.Add(Lang.T("Logiciels du catalogue : rien à mettre à jour.", "Catalog software: nothing to update.", "Programas del catálogo: nada que actualizar.")); return true; }
            bool ok = true;
            string dir = Path.Combine(Path.GetTempPath(), "loco-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(dir);
            try
            {
                int index = 0;
                foreach (Dictionary<string, object> a in apps)
                {
                    if (YieldToAgentUpdate(lines)) break;
                    string name = Str(a, "name") + " " + Str(a, "version");
                    int rank = ++index;
                    try
                    {
                        string dest = Path.Combine(dir, Path.GetFileName(Str(a, "file")));
                        if (progress != null) progress("download", Str(a, "name"), rank, apps.Count, 0);
                        Download(server + Str(a, "url"), dest, null,
                                 progress == null ? (Action<int>)null : p => progress("download", Str(a, "name"), rank, apps.Count, p));
                        if (progress != null) progress("verify", Str(a, "name"), rank, apps.Count, -1);
                        if (Sha256File(dest) != Str(a, "sha256").ToLowerInvariant()) throw new Exception(Lang.T("somme SHA-256 invalide", "invalid SHA-256 checksum", "suma SHA-256 no válida"));
                        if (progress != null) progress("install", Str(a, "name"), rank, apps.Count, -1);
                        string args = Str(a, "args");
                        int code;
                        switch (Str(a, "kind"))
                        {
                            case "msi": code = RunInstaller("msiexec.exe", "/i \"" + dest + "\" " + args); break;
                            case "msu": code = RunInstaller("wusa.exe", "\"" + dest + "\" " + args); break;
                            case "ps1": code = RunInstaller("powershell.exe", "-NoProfile -ExecutionPolicy Bypass -File \"" + dest + "\" " + args); break;
                            case "exe": code = RunInstaller(dest, args); break;
                            default:
                                File.Copy(dest, Path.Combine(Environment.GetEnvironmentVariable("PUBLIC") ?? @"C:\Users\Public", "Downloads", Path.GetFileName(dest)), true);
                                code = 0;
                                break;
                        }
                        if (code == 0 || code == 1638 || code == 2359302) lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + name);
                        else if (code == 3010 || code == 1641) lines.Add(Lang.T("OK : ", "OK: ", "OK: ") + name + Lang.T(" (redémarrage nécessaire)", " (reboot required)", " (reinicio necesario)"));
                        else throw new Exception(Lang.T("code de sortie ", "exit code ", "código de salida ") + code);
                    }
                    catch (Exception e) { ok = false; lines.Add(Lang.T("ÉCHEC : ", "FAILED: ", "FALLO: ") + name + " : " + e.Message); }
                }
            }
            finally { try { Directory.Delete(dir, true); } catch (Exception) { } }
            return ok;
        }

        // ------------------------------------------------------------ agent Wazuh (fonctionnalité facultative de loco)

        const string WazuhService = "WazuhSvc";

        // Entrée « Wazuh Agent » des programmes installés : (code produit pour msiexec, version).
        static KeyValuePair<string, string> WazuhProduct()
        {
            foreach (var view in new[] { RegistryView.Registry64, RegistryView.Registry32 })
            {
                try
                {
                    using (var root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, view).OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"))
                    {
                        if (root == null) continue;
                        foreach (string name in root.GetSubKeyNames())
                            using (var k = root.OpenSubKey(name))
                            {
                                var display = k == null ? null : k.GetValue("DisplayName") as string;
                                if (display != null && display.StartsWith("Wazuh Agent", StringComparison.OrdinalIgnoreCase))
                                    return new KeyValuePair<string, string>(name, Convert.ToString(k.GetValue("DisplayVersion") ?? ""));
                            }
                    }
                }
                catch (Exception) { }
            }
            return new KeyValuePair<string, string>("", "");
        }

        static bool WazuhRunning()
        {
            try { using (var service = new ServiceController(WazuhService)) return service.Status == ServiceControllerStatus.Running; }
            catch (Exception) { return false; }
        }

        internal static Dictionary<string, object> WazuhInfo()
        {
            try
            {
                string home = WazuhState.Home();
                return WazuhState.Read(home, home != null && WazuhRunning(), home == null ? "" : WazuhProduct().Value);
            }
            catch (Exception) { return new Dictionary<string, object> { { "installed", false } }; }
        }

        static void WazuhRestart()
        {
            using (var service = new ServiceController(WazuhService))
            {
                if (service.Status != ServiceControllerStatus.Stopped && service.Status != ServiceControllerStatus.StopPending)
                {
                    service.Stop();
                    service.WaitForStatus(ServiceControllerStatus.Stopped, TimeSpan.FromSeconds(60));
                }
                service.Start();
                service.WaitForStatus(ServiceControllerStatus.Running, TimeSpan.FromSeconds(60));
            }
        }

        // Mot de passe d'enrôlement : dans le fichier que lit l'agent Wazuh, lisible de SYSTEM et des administrateurs
        // seulement — posé vide avec ses droits, rempli ensuite. Jamais en argument d'une commande ni dans un journal.
        static void WazuhPassword(string home, string secret)
        {
            string target = Path.Combine(home, "authd.pass"), tmp = target + ".loco";
            File.WriteAllText(tmp, "");
            var security = new FileSecurity();
            security.SetAccessRuleProtection(true, false);
            security.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null), FileSystemRights.FullControl, AccessControlType.Allow));
            security.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null), FileSystemRights.FullControl, AccessControlType.Allow));
            File.SetAccessControl(tmp, security);
            File.WriteAllText(tmp, secret + "\n", new UTF8Encoding(false));
            if (File.Exists(target)) File.Delete(target);
            File.Move(tmp, target);
        }

        // Installe l'agent Wazuh remis par loco (MSI vérifié par son empreinte), réglé pour le manager, ou le retire.
        static bool WazuhApply(string server, Dictionary<string, object> cmd, out string output)
        {
            var lines = new List<string>();
            object value;
            var spec = cmd.TryGetValue("wazuh", out value) ? value as Dictionary<string, object> : null;
            string op = Str(spec, "op");
            try
            {
                if (op == "remove")
                {
                    var product = WazuhProduct();
                    if (product.Key == "") { output = Lang.T("L'agent Wazuh n'est pas installé sur ce poste.", "The Wazuh agent is not installed on this machine.", "El agente Wazuh no está instalado en este equipo."); return true; }
                    int removed = RunInstaller("msiexec.exe", "/x " + product.Key + " /qn /norestart");
                    if (removed != 0 && removed != 3010 && removed != 1641 && removed != 1605) throw new Exception(Lang.T("code de sortie ", "exit code ", "código de salida ") + removed);
                    output = Lang.T("Agent Wazuh retiré du poste.", "Wazuh agent removed from the machine.", "Agente Wazuh retirado del equipo.");
                    return true;
                }
                var package = spec != null && spec.TryGetValue("package", out value) ? value as Dictionary<string, object> : null;
                string manager = Str(spec, "manager"), group = Str(spec, "group"), file = Path.GetFileName(Str(package, "file")), url = Str(package, "url");
                if (op != "install" || !WazuhState.Manager.IsMatch(manager) || !WazuhState.Group.IsMatch(group) || !WazuhState.Package.IsMatch(file) || !url.StartsWith("/agent/wazuh/"))
                    throw new Exception(Lang.T("Commande Wazuh incomplète.", "Incomplete Wazuh command.", "Orden Wazuh incompleta."));
                bool already = WazuhState.Home() != null;
                string dir = Path.Combine(Path.GetTempPath(), "loco-" + Guid.NewGuid().ToString("N"));
                Directory.CreateDirectory(dir);
                try
                {
                    string dest = Path.Combine(dir, file);
                    Download(server + url, dest);
                    if (Sha256File(dest) != Str(package, "sha256").ToLowerInvariant()) throw new Exception(Lang.T("somme SHA-256 invalide", "invalid SHA-256 checksum", "suma SHA-256 no válida"));
                    // Propriétés de déploiement de Wazuh : lues par l'installeur à la première installation (manager, groupes).
                    string args = "/i \"" + dest + "\" /qn /norestart WAZUH_MANAGER=\"" + manager + "\"" + (group == "" ? "" : " WAZUH_AGENT_GROUP=\"" + group + "\"");
                    int code = RunInstaller("msiexec.exe", args);
                    if (code != 0 && code != 3010 && code != 1641) throw new Exception(Lang.T("code de sortie ", "exit code ", "código de salida ") + code);
                }
                finally { try { Directory.Delete(dir, true); } catch (Exception) { } }
                string home = WazuhState.Home();
                if (home == null) throw new Exception(Lang.T("agent Wazuh introuvable après l'installation", "Wazuh agent not found after the installation", "agente Wazuh no encontrado tras la instalación"));
                if (already)
                {
                    string conf = Path.Combine(home, "ossec.conf"), text = File.ReadAllText(conf), changed = WazuhState.WithManager(text, manager);
                    if (changed != text)
                    {
                        File.WriteAllText(conf, changed, new UTF8Encoding(false));
                        lines.Add(Lang.T("Adresse du manager mise à jour : ", "Manager address updated: ", "Dirección del manager actualizada: ") + manager);
                    }
                }
                string secret = Str(spec, "password");
                if (secret != "")
                {
                    WazuhPassword(home, secret);
                    lines.Add(Lang.T("Mot de passe d'enrôlement posé pour l'agent Wazuh.", "Enrollment password set for the Wazuh agent.", "Contraseña de inscripción puesta para el agente Wazuh."));
                }
                else if (File.Exists(Path.Combine(home, "authd.pass")))
                {
                    // Aucun mot de passe réglé dans loco : l'agent Wazuh ne doit plus en envoyer (sinon un manager qui
                    // n'en attend pas refuse l'enrôlement : « Invalid request for new agent »).
                    File.Delete(Path.Combine(home, "authd.pass"));
                    lines.Add(Lang.T("Mot de passe d'enrôlement retiré du poste : l'agent Wazuh s'enrôle sans.", "Enrollment password removed from the machine: the Wazuh agent enrolls without one.",
                                     "Contraseña de inscripción retirada del equipo: el agente Wazuh se inscribe sin ella."));
                }
                WazuhRestart();
                var state = WazuhInfo();
                for (int i = 0; i < 15 && Str(state, "status") != "connected"; i++) { Thread.Sleep(2000); state = WazuhInfo(); }
                string version = Str(state, "version");
                if (Str(state, "status") == "connected")
                    lines.Add(Lang.T("Agent Wazuh " + version + " installé et connecté au manager " + manager + ".",
                                     "Wazuh agent " + version + " installed and connected to manager " + manager + ".",
                                     "Agente Wazuh " + version + " instalado y conectado al manager " + manager + "."));
                else
                    lines.Add(Lang.T("Agent Wazuh " + version + " installé et démarré ; pas encore connecté au manager " + manager + " (ports 1514 et 1515 à vérifier, mot de passe d'enrôlement, groupe).",
                                     "Wazuh agent " + version + " installed and started; not connected to manager " + manager + " yet (check ports 1514 and 1515, the enrollment password, the group).",
                                     "Agente Wazuh " + version + " instalado e iniciado; aún no conectado al manager " + manager + " (compruebe los puertos 1514 y 1515, la contraseña de inscripción, el grupo)."));
                if (Str(state, "status") != "connected")
                    foreach (string line in WazuhState.LastErrors(home, 2))
                        lines.Add(Lang.T("Journal de l'agent Wazuh : ", "Wazuh agent log: ", "Registro del agente Wazuh: ") + line);
                output = string.Join("\n", lines);
                return true;
            }
            catch (Exception e)
            {
                lines.Add(Lang.T("ÉCHEC : agent Wazuh : ", "FAILED: Wazuh agent: ", "FALLO: agente Wazuh: ") + e.Message);
                output = string.Join("\n", lines);
                return false;
            }
        }

        static void Report(Dictionary<string, object> conf, object id, string state, string output, int? code, object inventory, object wazuh = null)
        {
            if (output.Length > OutputLimit) output = output.Substring(output.Length - OutputLimit);
            var data = new Dictionary<string, object> { { "id", id }, { "state", state }, { "output", output }, { "exit_code", code } };
            if (inventory != null) data["inventory"] = inventory;
            if (wazuh != null) data["wazuh"] = wazuh;
            bool final = state != "running";
            try
            {
                var answer = Post(Str(conf, "server"), "/agent/api/result", data, Str(conf, "token"));
                NoteOffer(answer);
                PublishIndicator(answer);
            }
            catch (Exception e)
            {
                Log(Lang.T("résultat non transmis : ", "result not sent: ", "resultado no transmitido: ") + e.Message);
                // Compte rendu final gardé et rendu au contact suivant : sans lui, loco concluait à une action « interrompue »
                // alors qu'elle avait abouti (vu chez un collègue : réseau coupé juste à la fin d'une mise à jour).
                var refused = e as LocoHttpException;
                if (final && (refused == null || refused.Status >= 500)) KeepResult(data);
            }
            if (final) ActionDone(id);
        }

        static ArrayList SavedResults()
        {
            var saved = ReadJson(ResultsPath);
            object list;
            return saved != null && saved.TryGetValue("results", out list) && list is ArrayList ? (ArrayList)list : new ArrayList();
        }

        static void KeepResult(Dictionary<string, object> data)
        {
            lock (resultsLock)
            {
                try
                {
                    var list = SavedResults();
                    string id = Convert.ToString(data["id"]);
                    for (int i = list.Count - 1; i >= 0; i--)
                    {
                        var one = list[i] as Dictionary<string, object>;
                        if (one == null || Convert.ToString(one["id"]) == id) list.RemoveAt(i);
                    }
                    list.Add(data);
                    while (list.Count > 20) list.RemoveAt(0);
                    SaveJson(ResultsPath, new Dictionary<string, object> { { "results", list } });
                }
                catch (Exception e) { Log(Lang.T("compte rendu non gardé : ", "result not kept: ", "resultado no guardado: ") + e.Message); }
            }
        }

        // Comptes rendus restés sur le disque : remis à loco avant le contact. Rend les actions dont le compte rendu attend
        // encore (déclarées tenues, pour que loco ne les prenne pas pour des actions perdues).
        static ArrayList FlushResults(Dictionary<string, object> conf)
        {
            var still = new ArrayList();
            lock (resultsLock)
            {
                var list = SavedResults();
                if (list.Count == 0) return still;
                var keep = new ArrayList();
                foreach (object item in list)
                {
                    var data = item as Dictionary<string, object>;
                    if (data == null) continue;
                    try
                    {
                        Post(Str(conf, "server"), "/agent/api/result", data, Str(conf, "token"));
                        Log(Lang.T("compte rendu remis : action ", "result delivered: action ", "resultado entregado: acción ") + Convert.ToString(data["id"]));
                    }
                    catch (LocoHttpException e) when (e.Status < 500) { }      // action inconnue ou refusée : rien à rendre
                    catch (Exception) { keep.Add(data); still.Add(data["id"]); }
                }
                try
                {
                    if (keep.Count == 0) File.Delete(ResultsPath);
                    else SaveJson(ResultsPath, new Dictionary<string, object> { { "results", keep } });
                }
                catch (Exception) { }
            }
            return still;
        }

        static long UnixNow() { return (long)(DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds; }

        static void ActionStarted(object id, string action)
        {
            try
            {
                SaveJson(CurrentPath, new Dictionary<string, object> { { "id", id }, { "action", action }, { "started", UnixNow() },
                    { "boot", BootTime() }, { "agent", Version } });
            }
            catch (Exception) { }
        }

        static void ActionDone(object id)
        {
            try
            {
                var current = ReadJson(CurrentPath);
                if (current != null && Convert.ToString(current["id"]) == Convert.ToString(id)) File.Delete(CurrentPath);
            }
            catch (Exception) { }
        }

        // Action restée « en cours » sur le disque au début d'un contact : ce processus ne l'a pas finie (les actions
        // tournent sous runLock), l'agent ou le poste s'est donc arrêté pendant qu'elle tournait. loco reçoit la cause
        // trouvée — redémarrage prévu (Windows Update, quelqu'un) ou brutal (journal Système), mise à jour ou arrêt de
        // l'agent — et relance seul une mise à jour coupée par une cause prévue.
        static void ReportInterrupted(Dictionary<string, object> conf)
        {
            var current = ReadJson(CurrentPath);
            if (current == null) return;
            long started = 0, bootThen = 0;
            object v;
            if (current.TryGetValue("started", out v)) long.TryParse(Convert.ToString(v), out started);
            if (current.TryGetValue("boot", out v)) long.TryParse(Convert.ToString(v), out bootThen);
            long bootNow = BootTime();
            string before = Str(current, "agent"), why;
            bool planned;
            if (bootThen > 0 && Math.Abs(bootNow - bootThen) > 90)
                why = Lang.T("Le poste a redémarré pendant l'action", "The machine restarted during the action", "El equipo se reinició durante la acción")
                      + ShutdownCause(started, out planned) + ".";
            else if (before != "" && before != Version)
            {
                why = Lang.T("L'agent s'est mis à jour pendant l'action (" + before + " → " + Version + ").",
                             "The agent updated itself during the action (" + before + " → " + Version + ").",
                             "El agente se actualizó durante la acción (" + before + " → " + Version + ").");
                planned = true;
            }
            else
            {
                why = Lang.T("L'agent s'est arrêté pendant l'action (service arrêté ou plantage) : voir loco-client.log.",
                             "The agent stopped during the action (service stopped or crash): see loco-client.log.",
                             "El agente se detuvo durante la acción (servicio detenido o fallo): ver loco-client.log.");
                planned = false;
            }
            var data = new Dictionary<string, object> { { "id", current["id"] }, { "state", "interrupted" }, { "output", why },
                { "exit_code", null }, { "planned", planned } };
            Log("action " + Convert.ToString(current["id"]) + " : " + why);
            try { Post(Str(conf, "server"), "/agent/api/result", data, Str(conf, "token")); }
            catch (LocoHttpException e) when (e.Status < 500) { }
            catch (Exception) { KeepResult(data); }
            try { File.Delete(CurrentPath); } catch (Exception) { }
        }

        // Ce que dit le journal Système de l'arrêt du poste depuis le début de l'action : 1074 (arrêt demandé, par quel
        // programme et pourquoi), 6008 et 41 (arrêt brutal : coupure de courant, plantage).
        static string ShutdownCause(long since, out bool planned)
        {
            planned = false;
            try
            {
                string from = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc).AddSeconds(since - 60).ToString("yyyy-MM-ddTHH:mm:ss.000Z");
                string xpath = "*[System[(EventID=1074 or EventID=6008 or EventID=41) and TimeCreated[@SystemTime>='" + from + "']]]";
                string cause = "";
                using (var reader = new EventLogReader(new EventLogQuery("System", PathType.LogName, xpath)))
                {
                    for (EventRecord e = reader.ReadEvent(); e != null; e = reader.ReadEvent())
                        using (e)
                        {
                            string at = e.TimeCreated.HasValue ? e.TimeCreated.Value.ToString("HH:mm") : "";
                            if (e.Id == 1074 && e.Properties.Count > 0)
                            {
                                // « C:\Windows\uus\AMD64\MoUsoCoreWorker.exe (PC-COMPTA) » : le programme, sans le nom du poste.
                                string program = Path.GetFileName(Regex.Replace(Convert.ToString(e.Properties[0].Value), @"\s*\([^)]*\)\s*$", ""));
                                string user = e.Properties.Count > 6 ? Convert.ToString(e.Properties[6].Value) : "";
                                bool update = Regex.IsMatch(program, "^(MoUsoCoreWorker|UsoClient|TrustedInstaller|wuauclt)\\.exe$", RegexOptions.IgnoreCase);
                                planned = true;
                                cause = Lang.T(" (redémarrage demandé à " + at + " par " + (update ? "Windows Update, " : "") + program + (user != "" && !update ? ", " + user : "") + ")",
                                               " (restart requested at " + at + " by " + (update ? "Windows Update, " : "") + program + (user != "" && !update ? ", " + user : "") + ")",
                                               " (reinicio solicitado a las " + at + " por " + (update ? "Windows Update, " : "") + program + (user != "" && !update ? ", " + user : "") + ")");
                            }
                            else if (e.Id == 6008 || e.Id == 41)
                            {
                                planned = false;
                                return Lang.T(" : arrêt brutal (coupure de courant ou plantage, journal Système à " + at + ")",
                                              ": abrupt shutdown (power cut or crash, System log at " + at + ")",
                                              ": apagado brusco (corte de corriente o fallo, registro del sistema a las " + at + ")");
                            }
                        }
                }
                return cause;
            }
            catch (Exception) { return ""; }
        }

        // Série arrêtée pour laisser l'agent se mettre à jour : le serveur remet l'action en file (« deferred ») et la
        // renvoie au nouvel agent ; le contact suivant part tout de suite, il apporte le MSI à installer.
        static void YieldReport(Dictionary<string, object> conf, object id, List<string> lines)
        {
            Report(conf, id, "deferred", string.Join("\n", lines), null, null);
            yielded = false;
            yieldingCommand = null;
            RemoteControl.Checkin.Set();
        }

        static void PublishIndicator(Dictionary<string, object> answer)
        {
            object value;
            var indicator = answer.TryGetValue("indicator", out value) ? value as Dictionary<string, object> : null;
            if (indicator == null) { DesktopIndicator.Unavailable(Lang.T("État du poste indisponible sur le serveur", "Machine status unavailable on the server", "Estado del equipo no disponible en el servidor")); return; }
            DesktopIndicator.Publish(Str(indicator, "color"), Str(indicator, "reason"));
        }

        internal static void Detached(string file, string args)
        {
            Process.Start(new ProcessStartInfo(file, args) { UseShellExecute = false, CreateNoWindow = true });
        }

        static string ProductCode()
        {
            foreach (var view in new[] { RegistryView.Registry64, RegistryView.Registry32 })
                using (var root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, view).OpenSubKey(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"))
                    if (root != null)
                        foreach (string name in root.GetSubKeyNames())
                            using (var k = root.OpenSubKey(name))
                                if (k != null && Convert.ToString(k.GetValue("DisplayName")) == "loco-client" && name.StartsWith("{")) return name;
            return "";
        }

        // Retrait poussé depuis loco : réglages effacés, puis désinstallation du MSI (qui arrête ce service).
        static void Uninstall()
        {
            DesktopIndicator.StopSessions();
            try { ReleaseHiddenUpdates(); } catch (Exception) { }     // plus d'agent pour les démasquer : les rendre à Windows
            try { File.Delete(BlocksPath); } catch (Exception) { }
            try { File.Delete(DesktopStatus.FilePath); } catch (Exception) { }
            try { if (File.Exists(WuProxyMarker)) { string o; RunCapture("netsh", "winhttp reset proxy", 20, out o); File.Delete(WuProxyMarker); } } catch (Exception) { }
            try { if (File.Exists(WuBlockMarker)) { using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(WuPolicyKey, true)) if (k != null && k.GetValue("NoAutoUpdate") != null) k.DeleteValue("NoAutoUpdate", false); File.Delete(WuBlockMarker); } } catch (Exception) { }
            foreach (var f in new[] { ConfigPath, StatePath, CaPath, CurrentPath, ResultsPath }) try { File.Delete(f); } catch (Exception) { }
            string code = ProductCode();
            if (code != "") Detached("msiexec.exe", "/x " + code + " /qn /norestart");
            else Log(Lang.T("produit loco-client introuvable : désinstallation à faire à la main", "loco-client product not found: uninstall manually", "producto loco-client no encontrado: desinstalación manual necesaria"));
        }

        // Proxy WinHTTP du poste dirigé vers le cache Windows Update de loco (sans DNS), piloté par le portail.
        // On ne touche au proxy que si loco l'a posé (marqueur local) : pas de collision avec un proxy d'entreprise.
        static readonly string WuProxyMarker = Path.Combine(Root, "winhttp-proxy");

        static void ApplyWuProxy(Dictionary<string, object> answer)
        {
            object v;
            if (!answer.TryGetValue("wu_proxy", out v)) return;   // serveur plus ancien : ne rien changer
            string marker = null;
            try { if (File.Exists(WuProxyMarker)) marker = File.ReadAllText(WuProxyMarker).Trim(); } catch (Exception) { }
            if (v is Dictionary<string, object> && WuProxyBypassed())
            {
                ClearWuProxy(Lang.T("mis de côté : il coupait Windows Update", "set aside: it was cutting Windows Update off", "apartado: cortaba Windows Update"));
                return;
            }
            if (v is Dictionary<string, object>)
            {
                var d = (Dictionary<string, object>)v;
                string target = Str(d, "host") + ":" + Convert.ToString(d["port"]);
                string bypass = Str(d, "bypass");
                string desired = target + "|" + bypass;
                string output;
                // Lu dans le registre, pas par « netsh winhttp show proxy » : lancé à chaque contact, netsh remplissait le
                // journal Système de Windows 11 (« Configuration-Change-Monitor », un événement toutes les 30 s).
                if (!(marker == desired && string.Equals(WinHttpProxy(), target, StringComparison.OrdinalIgnoreCase)))   // sinon déjà en place
                {
                    if (RunCapture("netsh", "winhttp set proxy proxy-server=\"" + target + "\" bypass-list=\"" + bypass + "\"", 20, out output) == 0)
                    {
                        try { File.WriteAllText(WuProxyMarker, desired); } catch (Exception) { }
                        Log(Lang.T("proxy WinHTTP dirigé vers ", "WinHTTP proxy pointed at ", "proxy WinHTTP dirigido a ") + target + Lang.T(" (cache Windows Update)", " (Windows Update cache)", " (caché de Windows Update)"));
                    }
                    else Log(Lang.T("proxy WinHTTP : échec du réglage (", "WinHTTP proxy: failed to set (", "proxy WinHTTP: fallo al configurar (") + output.Replace("\n", " ").Trim() + ")");
                }
                ApplyWuPac(Str(d, "pac"));
            }
            else ClearWuProxy(Lang.T("cache Windows Update par proxy désactivé", "Windows Update proxy cache disabled", "caché de Windows Update por proxy desactivada"));
        }

        // ---- Proxy automatique (PAC) de Windows Update
        // Vu en vrai (Windows 11 25H2, moteur de Windows Update 1511) : Windows Update cherche ses services (SLS,
        // tas02.sls.update.microsoft.com) par le proxy AUTOMATIQUE de Windows et ignore le proxy WinHTTP de netsh ;
        // derrière un pare-feu qui coupe Windows Update en direct, toute recherche échouait en 0x80072EFE (capture :
        // connexions directes refusées, aucune vers le proxy). Ce chemin ne lit que le réglage « machine » (netsh winhttp
        // set advproxy setting-scope=machine) — celui du compte SYSTEM ne suffit pas (essayé) —, et ce réglage vaut pour
        // tous les comptes. loco y pose donc un PAC (servi par le serveur) qui n'envoie au proxy QUE Windows Update, avec
        // repli direct, et laisse tout le reste — la navigation — en direct. Hors du réseau de loco le PAC est
        // injoignable : Windows sort en direct, un portable en déplacement se met à jour chez Microsoft (vérifié).
        static readonly string WuPacMarker = Path.Combine(Root, "wu-pac");
        const string InetConnections = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Internet Settings\Connections";
        const string InetPolicy = @"SOFTWARE\Policies\Microsoft\Windows\CurrentVersion\Internet Settings";
        static readonly Regex PacUrl = new Regex(@"^http://[A-Za-z0-9.\-\[\]:]{1,255}/agent/wu\.pac$");
        static int advProxySupport = -1;           // « netsh winhttp set advproxy » (Windows 11) : -1 pas encore vu, 0 non, 1 oui
        // Pourquoi le PAC n'est pas posé alors que Windows Update en aurait besoin : dit par le rapport d'échec.
        static volatile string wuPacNote = "";

        static bool AdvProxySupported()
        {
            if (advProxySupport < 0)
            {
                string output;
                advProxySupport = RunCapture("netsh", "winhttp show advproxy", 20, out output) == 0 && output.Contains("{") ? 1 : 0;
            }
            return advProxySupport == 1;
        }

        // Réglage de la machine lu dans le registre (pas de netsh à chaque contact) : adresse du PAC, "" sinon.
        static string MachinePac()
        {
            try
            {
                using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(InetConnections))
                {
                    var bin = k == null ? null : k.GetValue("DefaultConnectionSettings") as byte[];
                    if (bin == null || bin.Length < 24 || (BitConverter.ToInt32(bin, 8) & 4) == 0) return "";
                    int at = 12;
                    for (int field = 0; field < 3; field++)      // proxy, exceptions, puis adresse du PAC
                    {
                        if (at + 4 > bin.Length) return "";
                        int n = BitConverter.ToInt32(bin, at);
                        if (n < 0 || at + 4 + n > bin.Length) return "";
                        if (field == 2) return Encoding.ASCII.GetString(bin, at + 4, n);
                        at += 4 + n;
                    }
                }
            }
            catch (Exception) { }
            return "";
        }

        static object MachineValue(string key, string name)
        {
            try
            {
                using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(key))
                    return k == null ? null : k.GetValue(name);
            }
            catch (Exception) { return null; }
        }

        // Un compte du poste a son propre proxy (manuel ou PAC) : le réglage de la machine l'écraserait.
        static string UserWithOwnProxy()
        {
            try
            {
                foreach (string sid in Registry.Users.GetSubKeyNames())
                {
                    if (!Regex.IsMatch(sid, @"^S-1-5-21-[\d-]+$")) continue;
                    using (var k = Registry.Users.OpenSubKey(sid + @"\Software\Microsoft\Windows\CurrentVersion\Internet Settings"))
                    {
                        if (k == null) continue;
                        object on = k.GetValue("ProxyEnable"), pac = k.GetValue("AutoConfigURL");
                        if ((on is int && (int)on == 1) || (pac is string && ((string)pac).Trim() != "")) return sid;
                    }
                }
            }
            catch (Exception) { }
            return "";
        }

        static void ApplyWuPac(string url)
        {
            if (!PacUrl.IsMatch(url ?? "") || !AdvProxySupported())
            {
                // Serveur sans accès HTTP (le PAC ne serait pas téléchargé), ou Windows sans proxy automatique réglable.
                wuPacNote = url == "" && AdvProxySupported()
                    ? Lang.T("Windows 11 cherche les services de Windows Update (SLS) sans passer par le proxy WinHTTP, et le serveur loco n'a pas d'accès HTTP pour lui servir sa configuration automatique : activez l'accès HTTP des postes",
                             "Windows 11 looks up the Windows Update services (SLS) without going through the WinHTTP proxy, and the loco server has no HTTP access to serve it its automatic configuration: turn on HTTP access for machines",
                             "Windows 11 busca los servicios de Windows Update (SLS) sin pasar por el proxy WinHTTP, y el servidor loco no tiene acceso HTTP para servirle su configuración automática: active el acceso HTTP de los equipos")
                    : "";
                ClearWuPac(Lang.T("plus de configuration automatique à poser", "no automatic configuration to set any more", "ya no hay configuración automática que poner"));
                return;
            }
            string mine = "";
            try { if (File.Exists(WuPacMarker)) mine = File.ReadAllText(WuPacMarker).Trim(); } catch (Exception) { }
            object policy = MachineValue(InetPolicy, "ProxySettingsPerUser");
            bool machineWide = policy is int && (int)policy == 0;
            if (mine == url && MachinePac() == url && machineWide) { wuPacNote = ""; return; }   // déjà en place
            // Réglage de la machine posé par quelqu'un d'autre (stratégie de l'entreprise) : loco n'y touche pas.
            if (mine == "" && (MachineValue(InetConnections, "DefaultConnectionSettings") != null || policy != null))
            {
                wuPacNote = Lang.T("Windows 11 cherche les services de Windows Update (SLS) par le proxy automatique de la machine, réglé ici par une autre configuration (stratégie de groupe ?) : loco n'y touche pas ; elle doit laisser passer Windows Update",
                                   "Windows 11 looks up the Windows Update services (SLS) through the machine's automatic proxy, set here by another configuration (group policy?): loco leaves it alone; it must let Windows Update through",
                                   "Windows 11 busca los servicios de Windows Update (SLS) por el proxy automático del equipo, configurado aquí por otra configuración (¿directiva de grupo?): loco no lo toca; debe dejar pasar Windows Update");
                return;
            }
            string owner = UserWithOwnProxy();
            if (owner != "")
            {
                wuPacNote = Lang.T("Windows 11 cherche les services de Windows Update (SLS) sans passer par le proxy WinHTTP, et loco ne pose pas son proxy automatique : un compte du poste a son propre proxy, que ce réglage écraserait",
                                   "Windows 11 looks up the Windows Update services (SLS) without going through the WinHTTP proxy, and loco does not set its automatic proxy: an account on this machine has its own proxy, which that setting would override",
                                   "Windows 11 busca los servicios de Windows Update (SLS) sin pasar por el proxy WinHTTP, y loco no pone su proxy automático: una cuenta del equipo tiene su propio proxy, que esa configuración sobrescribiría");
                return;
            }
            string file = Path.Combine(Root, "wu-pac.json"), output;
            try
            {
                File.WriteAllText(file, "{\"Proxy\":\"\",\"ProxyBypass\":\"\",\"AutoconfigUrl\":\"" + url + "\",\"AutoDetect\":false}");
                RunCapture("netsh", "winhttp set advproxy setting-scope=machine settings-file=\"" + file + "\"", 20, out output);
            }
            catch (Exception e) { output = e.Message; }
            finally { try { File.Delete(file); } catch (Exception) { } }
            if (MachinePac() == url)
            {
                try { File.WriteAllText(WuPacMarker, url); } catch (Exception) { }
                wuPacNote = "";
                Log(Lang.T("proxy automatique de Windows Update posé (", "Windows Update automatic proxy set (", "proxy automático de Windows Update configurado (") + url + Lang.T(") : Windows Update seul passe par loco, le reste en direct",
                    "): only Windows Update goes through loco, the rest goes direct", "): solo Windows Update pasa por loco, el resto en directo"));
            }
            else Log(Lang.T("proxy automatique de Windows Update : échec du réglage (", "Windows Update automatic proxy: failed to set (", "proxy automático de Windows Update: fallo al configurar (") + (output ?? "").Replace("\n", " ").Trim() + ")");
        }

        // Retire ce que loco a posé, et seulement cela (posé sur une machine où ces valeurs n'existaient pas).
        static void ClearWuPac(string reason)
        {
            if (!File.Exists(WuPacMarker)) return;
            try
            {
                using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(InetConnections, true))
                    if (k != null) { k.DeleteValue("DefaultConnectionSettings", false); k.DeleteValue("SavedLegacySettings", false); }
                using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(InetPolicy, true))
                    if (k != null) k.DeleteValue("ProxySettingsPerUser", false);
                File.Delete(WuPacMarker);
                Log(Lang.T("proxy automatique de Windows Update retiré (", "Windows Update automatic proxy removed (", "proxy automático de Windows Update retirado (") + reason + ")");
            }
            catch (Exception e) { Log(Lang.T("proxy automatique de Windows Update : échec du retrait (", "Windows Update automatic proxy: failed to remove (", "proxy automático de Windows Update: fallo al retirar (") + e.Message + ")"); }
        }

        // Le proxy de loco répond-il ? Sinon le poste est sur un autre réseau (portable en déplacement) : le proxy et le
        // PAC sont retirés tout de suite, Windows Update repart en direct chez Microsoft sans attendre trois contacts.
        static bool WuProxyReachable()
        {
            string marker = "";
            try { if (File.Exists(WuProxyMarker)) marker = File.ReadAllText(WuProxyMarker).Trim(); } catch (Exception) { }
            string host; int port;
            if (marker == "" || !SplitHostPort(marker.Split('|')[0], out host, out port)) return true;   // rien à retirer
            try
            {
                using (var client = new TcpClient())
                {
                    var connect = client.ConnectAsync(host, port);
                    return connect.Wait(3000) && client.Connected;
                }
            }
            catch (Exception) { return false; }
        }

        // Proxy de loco mis de côté sur ce poste (il coupait Windows Update) depuis moins de WuProxyBypassHours ?
        static bool WuProxyBypassed()
        {
            DateTime since;
            string cause;
            return WuProxyBypass(out since, out cause);
        }

        // Marqueur de mise de côté : instant (UTC) puis cause ; effacé une fois le délai passé.
        static bool WuProxyBypass(out DateTime since, out string cause)
        {
            since = DateTime.MinValue;
            cause = "";
            try
            {
                if (!File.Exists(WuProxyBypassMarker)) return false;
                string[] lines = File.ReadAllText(WuProxyBypassMarker).Split('\n');
                cause = lines.Length > 1 ? lines[1].Trim() : "";
                if (DateTime.TryParse(lines[0].Trim(), null, System.Globalization.DateTimeStyles.RoundtripKind, out since)
                    && (DateTime.UtcNow - since.ToUniversalTime()).TotalHours < WuProxyBypassHours)
                    return true;
                File.Delete(WuProxyBypassMarker);
            }
            catch (Exception) { }
            return false;
        }

        // Avertissement de la fiche du poste tant que le proxy de loco est mis de côté : jamais en silence.
        static string WuProxyBypassNote()
        {
            DateTime since;
            string cause;
            if (!WuProxyBypass(out since, out cause)) return "";
            string until = since.ToUniversalTime().AddHours(WuProxyBypassHours).ToLocalTime().ToString("dd/MM HH:mm");
            return Lang.T("Windows Update passe en direct jusqu'au " + until + " : le proxy de loco le coupait (" + cause + ") — à vérifier sur la page Windows Update de loco.",
                          "Windows Update goes direct until " + until + ": loco's proxy was cutting it off (" + cause + ") — check loco's Windows Update page.",
                          "Windows Update pasa a directo hasta el " + until + ": el proxy de loco lo cortaba (" + cause + ") — revise la página Windows Update de loco.");
        }

        // Retire le proxy WinHTTP seulement s'il a été posé par loco (marqueur, ou adresse du serveur loco quand le
        // marqueur s'est perdu) : Windows Update repasse en direct. Un proxy d'entreprise n'est jamais touché.
        static void ClearWuProxy(string reason)
        {
            ClearWuPac(reason);
            if (!File.Exists(WuProxyMarker) && !IsLocoProxy(WinHttpProxy())) return;
            string output;
            if (RunCapture("netsh", "winhttp reset proxy", 20, out output) == 0)
            {
                try { File.Delete(WuProxyMarker); } catch (Exception) { }
                Log(Lang.T("proxy WinHTTP retiré (", "WinHTTP proxy removed (", "proxy WinHTTP retirado (") + reason + ")");
            }
        }

        // Gel des mises à jour Windows piloté par le portail. loco pose une politique « ne pas installer tout seul »
        // (HKLM\...\WindowsUpdate\AU\NoAutoUpdate=1) et ne défait que ce qu'il a posé (marqueur local) : pas de collision
        // avec une GPO d'entreprise déjà en place quand loco ne demande rien.
        const string WuPolicyKey = @"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU";
        static readonly string WuBlockMarker = Path.Combine(Root, "windows-update-blocked");

        static void ApplyWindowsUpdatePolicy(Dictionary<string, object> answer)
        {
            object v;
            if (!answer.TryGetValue("windows_update", out v) || !(v is Dictionary<string, object>)) return;   // serveur plus ancien : ne rien changer
            bool blocked = Convert.ToBoolean(((Dictionary<string, object>)v)["blocked"]);
            bool posed = File.Exists(WuBlockMarker);
            try
            {
                if (blocked)
                {
                    using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).CreateSubKey(WuPolicyKey))
                        k.SetValue("NoAutoUpdate", 1, RegistryValueKind.DWord);
                    if (!posed)
                    {
                        try { File.WriteAllText(WuBlockMarker, "1"); } catch (Exception) { }
                        Log(Lang.T("mises à jour Windows gelées (pilotées par loco)", "Windows Update frozen (driven by loco)", "Windows Update congelado (gestionado por loco)"));
                    }
                }
                else if (posed)
                {
                    using (var k = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64).OpenSubKey(WuPolicyKey, true))
                        if (k != null && k.GetValue("NoAutoUpdate") != null) k.DeleteValue("NoAutoUpdate", false);
                    try { File.Delete(WuBlockMarker); } catch (Exception) { }
                    Log(Lang.T("mises à jour Windows rendues à Windows", "Windows Update handed back to Windows", "Windows Update devuelto a Windows"));
                }
            }
            catch (Exception e)
            {
                Log(Lang.T("politique Windows Update : échec (", "Windows Update policy: failed (", "política de Windows Update: fallo (") + e.Message + ")");
            }
        }

        // Contacts manqués d'affilée : au-delà de UnreachableLimit (~6 min), le proxy vers un loco absent est retiré
        // pour ne pas bloquer Windows Update ; il est reposé au premier contact réussi.
        static int unreachable;
        const int UnreachableLimit = 3;

        // Jeton refusé par le serveur (poste retiré du parc, en attente de réinscription) : le canal des sessions
        // distantes s'arrête tant que le contact principal n'est pas rétabli, au lieu de rappeler toutes les secondes.
        internal static volatile bool Rejected;

        // Essais de mise à jour de l'agent pour la version visée : au-delà de trois, les actions reçues ne l'attendent
        // plus (sinon un MSI qui échoue toujours empêcherait le poste de faire quoi que ce soit). Le compte est tenu
        // SUR LE DISQUE : l'installation redémarre le service, un compteur en mémoire repartirait de zéro à chaque
        // essai et l'agent réinstallerait sans fin (vu en vrai quand un antivirus bloque le binaire).
        static readonly string SelfUpdateMarker = Path.Combine(Root, "agent-update.json");
        const int SelfUpdateTriesMax = 3;
        const int SelfUpdateRetryMinutes = 60;      // après le dernier essai, on laisse passer du temps avant de réessayer
        // Refus « Windows Installer occupé » (1618) : ce n'est pas notre MSI qui échoue, l'essai ne compte pas et l'on
        // réessaie bien plus tôt — après avoir refermé, s'il le faut, l'installation restée ouverte qui bloquait.
        const int SelfUpdateBusyMinutes = 2;          // au contact suivant : un refus « occupé » ne coûte rien

        // Code rendu par msiexec lors de la dernière mise à jour de l'agent (update.log), ou -1 s'il n'est pas lisible.
        // « MainEngineThread is returning N » est la dernière ligne d'un refus immédiat (1618) comme d'une installation
        // menée à son terme ; « Installation success or error status: N » n'existe que dans le second cas.
        static readonly Regex MsiLogResult = new Regex(@"(?:MainEngineThread is returning|Installation success or error status:)\s*(\d+)", RegexOptions.IgnoreCase);

        // Journal que msiexec tient peut-être encore ouvert en écriture (/l*v!) : File.ReadAllLines le refuserait.
        static string[] ReadLinesShared(string path)
        {
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            using (var reader = new StreamReader(stream, true))
                return reader.ReadToEnd().Split(new[] { "\r\n", "\n" }, StringSplitOptions.None);
        }

        static int LastAgentMsiResult()
        {
            int code = -1;
            try
            {
                foreach (string raw in ReadLinesShared(Path.Combine(Root, "update.log")))
                {
                    var m = MsiLogResult.Match(raw);
                    if (m.Success) int.TryParse(m.Groups[1].Value, out code);
                }
            }
            catch (Exception) { }
            return code;
        }

        // Ce que l'antivirus fait au binaire fraîchement posé : le MSI rend 1920 (le service ne démarre pas) parce que
        // Windows refuse de lancer un fichier qu'il croit infecté (erreur 225). Un faux positif courant sur un exe non
        // signé ; le dire franchement vaut mieux que « l'agent est resté en 2.211.4 ».
        static readonly Regex BlockedByAntivirus = new Regex(@"\b1920\b|\b225\b|virus|potentially unwanted|logiciel potentiellement", RegexOptions.IgnoreCase);

        // Résultat de la dernière mise à jour de l'agent qui n'a pas abouti, à remonter au serveur : visible sur la
        // fiche du poste au lieu d'un agent qui reste en retard sans explication.
        static string SelfUpdateFailure()
        {
            var marker = ReadJson(SelfUpdateMarker);
            if (marker == null) return "";
            string wanted = Str(marker, "version");
            System.Version target;
            if (System.Version.TryParse(wanted, out target) && target <= typeof(Agent).Assembly.GetName().Version)
            {
                try { File.Delete(SelfUpdateMarker); } catch (Exception) { }      // mise à jour faite
                return "";
            }
            if (SelfUpdateRunning(wanted)) return "";      // le MSI tourne encore : son résultat n'est pas encore écrit
            string detail = "";
            try
            {
                // Dernière ligne utile du journal de msiexec : le code d'erreur de l'installation.
                foreach (string raw in ReadLinesShared(Path.Combine(Root, "update.log")))
                    if (raw.IndexOf("Installation success or error status", StringComparison.OrdinalIgnoreCase) >= 0
                        || raw.IndexOf("Product: loco-client -- Error", StringComparison.OrdinalIgnoreCase) >= 0)
                        detail = raw.Trim();
            }
            catch (Exception) { }
            if (detail.Length > 200) detail = detail.Substring(0, 200);
            int result = LastAgentMsiResult();
            string holders = result == 1618 ? MsiHolders() : "";
            string reason = detail != "" ? detail
                : result == 1618 ? Lang.T("Windows Installer est occupé par une autre installation (1618)",
                                          "Windows Installer is busy with another installation (1618)",
                                          "Windows Installer está ocupado con otra instalación (1618)")
                    + (holders != "" ? " : " + holders : "")
                    + Lang.T(" — l'agent l'arrête et réessaie à son prochain contact",
                             " — the agent stops it and tries again at its next check-in",
                             " — el agente la detiene y lo reintenta en su próximo contacto")
                : result == 1601 ? Lang.T("le service Windows Installer ne répond plus (1601) : redémarrez le poste, l'agent réessaie ensuite tout seul",
                                          "the Windows Installer service no longer answers (1601): restart the machine, the agent then retries on its own",
                                          "el servicio Windows Installer ya no responde (1601): reinicie el equipo, el agente lo reintenta luego solo")
                : result >= 0 ? Lang.T("msiexec a rendu ", "msiexec returned ", "msiexec devolvió ") + result
                : Lang.T("msiexec n'a rien écrit", "msiexec wrote nothing", "msiexec no escribió nada");
            if (BlockedByAntivirus.IsMatch(detail))
                reason += Lang.T(" — l'antivirus du poste bloque le fichier de l'agent (faux positif sur un exe non signé) : ajoutez une exception sur C:\\Program Files\\loco-client.",
                                 " — the machine's antivirus blocks the agent file (false positive on an unsigned exe): add an exclusion for C:\\Program Files\\loco-client.",
                                 " — el antivirus del equipo bloquea el archivo del agente (falso positivo en un exe sin firmar): añada una exclusión para C:\\Program Files\\loco-client.");
            return wanted + " : " + reason;
        }

        // Un essai de mise à jour vers « wanted » peut-il partir maintenant ? Essais déjà faits pour cette version, relus
        // du disque (le service a pu redémarrer entre-temps), et délai depuis le dernier.
        static bool SelfUpdateReady(string wanted, out int tries)
        {
            var marker = ReadJson(SelfUpdateMarker);
            tries = 0;
            double lastTry = 0;
            if (marker != null && Str(marker, "version") == wanted)
            {
                object v;
                if (marker.TryGetValue("tries", out v)) int.TryParse(Convert.ToString(v), out tries);
                if (marker.TryGetValue("at", out v)) double.TryParse(Convert.ToString(v), System.Globalization.NumberStyles.Any, System.Globalization.CultureInfo.InvariantCulture, out lastTry);
            }
            double now = (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
            if (SelfUpdateRunning(wanted)) return false;       // le MSI de cette version tourne encore : il finit d'abord
            // Poste redémarré depuis le dernier essai : ce qui bloquait (Windows Installer inaccessible en 1601, verrou
            // figé) est d'ordinaire guéri ; les essais repartent de zéro au lieu d'attendre une nouvelle version de loco.
            if (tries > 0 && lastTry > 0 && BootTime() > lastTry) tries = 0;
            // Dernier essai refusé parce que Windows Installer était occupé (1618) : il ne compte pas, et l'on n'attend
            // pas une heure — le refus vient d'une autre installation, pas de notre MSI.
            bool lastWasBusy = tries > 0 && LastAgentMsiResult() == 1618;
            if (lastWasBusy) tries--;
            if (tries >= SelfUpdateTriesMax) return false;
            if (lastTry > 0 && now - lastTry < (lastWasBusy ? SelfUpdateBusyMinutes : SelfUpdateRetryMinutes) * 60
                && (tries > 0 || lastWasBusy))
                return false;          // un essai vient d'avoir lieu : on ne réinstalle pas en boucle toutes les minutes
            return true;
        }

        // Le msiexec qui installe la version « wanted » de l'agent tourne-t-il encore ? Tant qu'il tourne, son journal
        // n'a pas de résultat : ce n'est pas un échec (avant la 2.216.0, l'agent disait « msiexec n'a rien écrit » et
        // le serveur cessait d'attendre le nouvel agent).
        static bool SelfUpdateRunning(string wanted)
        {
            string name = "loco-client-" + wanted + ".msi";
            foreach (var p in MsiProcesses())
                if (p.Line.IndexOf(name, StringComparison.OrdinalIgnoreCase) >= 0) return true;
            return false;
        }

        // Version de loco que le serveur propose d'installer (« agent_msi »), relevée à chaque échange : contact, mais
        // aussi avancement et résultat d'une action. Une mise à jour de loco faite PENDANT une longue série
        // d'installations est ainsi vue tout de suite, et l'agent se met à jour avant la suite de la série.
        static volatile string offeredVersion = "";
        // Action en cours qu'une mise à jour de l'agent peut interrompre (mise à jour du poste, installation de
        // logiciels) ; une même action ne cède sa place qu'une fois, pour ne jamais tourner en rond.
        static string yieldingCommand;
        static readonly HashSet<string> yieldedCommands = new HashSet<string>();
        static bool yielded;

        static void NoteOffer(Dictionary<string, object> answer)
        {
            object v;
            if (answer == null || !answer.TryGetValue("agent_msi", out v) || !(v is Dictionary<string, object>)) return;
            string wanted = Str((Dictionary<string, object>)v, "version");
            System.Version target;
            if (System.Version.TryParse(wanted, out target)) offeredVersion = wanted;
        }

        // Appelé avant chaque élément d'une série (mise à jour Windows, logiciel) : vrai s'il faut s'arrêter là pour que
        // l'agent se mette à jour d'abord. Ce qui est installé reste installé ; le serveur remet l'action en file et le
        // nouvel agent reprend la suite, avec ses corrections. Sans rien de proposé, ou si l'essai ne peut pas partir
        // maintenant (essais épuisés, MSI déjà en cours), la série continue comme avant.
        static bool YieldToAgentUpdate(List<string> lines)
        {
            if (yielded) return true;
            string wanted = offeredVersion;
            System.Version target;
            int tries;
            if (yieldingCommand == null || yieldedCommands.Contains(yieldingCommand)
                || !System.Version.TryParse(wanted, out target) || target <= typeof(Agent).Assembly.GetName().Version
                || !SelfUpdateReady(wanted, out tries))
                return false;
            yieldedCommands.Add(yieldingCommand);
            yielded = true;
            lines.Add(Lang.T("Mise à jour de l'agent d'abord (" + Version + " → " + wanted + ") : la suite reprend avec le nouvel agent.",
                             "Agent update first (" + Version + " → " + wanted + "): the rest resumes with the new agent.",
                             "Primero la actualización del agente (" + Version + " → " + wanted + "): el resto continúa con el nuevo agente."));
            Log(Lang.T("action ", "action ", "acción ") + yieldingCommand + Lang.T(" interrompue : mise à jour de l'agent vers ", " paused: agent update to ", " interrumpida: actualización del agente a ") + wanted);
            return true;
        }

        // Nouvelle version de loco : l'agent installe le MSI servi par le serveur (empreinte vérifiée). Vrai si
        // l'installation vient d'être lancée : les actions reçues attendent le nouvel agent.
        static bool SelfUpdate(Dictionary<string, object> conf, Dictionary<string, object> answer)
        {
            object msi;
            if (!answer.TryGetValue("agent_msi", out msi) || !(msi is Dictionary<string, object>)) return false;
            var info = (Dictionary<string, object>)msi;
            string wanted = Str(info, "version"), sha = Str(info, "sha256").ToLowerInvariant();
            System.Version target;
            if (!System.Version.TryParse(wanted, out target) || target <= typeof(Agent).Assembly.GetName().Version || sha.Length != 64) return false;
            // Essais déjà faits pour cette version, relus du disque : le service a pu redémarrer entre-temps.
            int tries;
            if (!SelfUpdateReady(wanted, out tries)) return false;
            double now = (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
            string path = Path.Combine(Root, "loco-client-" + wanted + ".msi");
            try
            {
                // Windows Installer occupé (verrou pris, ou installation restée ouverte dans le service) : msiexec
                // refuserait en 1618. Ce qui l'occupe est arrêté tout de suite, et la mise à jour part.
                var released = new List<string>();
                bool free = ReleaseInstaller(released, 0);      // pas d'attente pendant le contact : réessai deux minutes plus tard
                foreach (string line in released) Log(line.Trim());
                if (!free)
                {
                    Log(Lang.T("mise à jour de l'agent reportée : Windows Installer reste occupé", "agent update postponed: Windows Installer is still busy",
                               "actualización del agente aplazada: Windows Installer sigue ocupado"));
                    return false;
                }
                Download(Str(conf, "server") + "/agent/files/loco-client.msi", path);
                if (Sha256File(path) != sha) { File.Delete(path); throw new Exception(Lang.T("empreinte du MSI incorrecte", "incorrect MSI fingerprint", "huella del MSI incorrecta")); }
                Log(Lang.T("mise à jour de l'agent : ", "agent update: ", "actualización del agente: ") + Version + " -> " + wanted);
                SaveJson(SelfUpdateMarker, new Dictionary<string, object> {
                    { "version", wanted }, { "tries", tries + 1 },
                    { "at", now.ToString("F0", System.Globalization.CultureInfo.InvariantCulture) } });
                // Journal écrit ligne à ligne (« ! ») : lisible même après une coupure en pleine mise à jour.
                Detached("msiexec.exe", "/i \"" + path + "\" /qn /norestart /l*v! \"" + Path.Combine(Root, "update.log") + "\"");
                return true;
            }
            catch (Exception e) { Log(Lang.T("mise à jour de l'agent impossible : ", "agent update failed: ", "no se pudo actualizar el agente: ") + e.Message); }
            return false;
        }

        static void Restart(string reason)
        {
            Detached("shutdown.exe", "/r /t 60 /c \"loco : " + reason + "\"");
        }

        // « Redémarrer » demandé depuis loco : tout de suite. /f ferme les applications sans attendre (c'est déjà ce que
        // faisait le délai d'une minute, qui l'impose) : sans lui, une application ouverte pourrait bloquer le
        // redémarrage. Le résultat de l'action est rendu au serveur avant.
        static void RestartNow(string reason)
        {
            Detached("shutdown.exe", "/r /f /t 0 /d p:4:1 /c \"loco : " + reason + "\"");
        }

        public static bool RunOnce(WaitHandle stopping)
        {
            if (!Monitor.TryEnter(runLock)) return true;
            try
            {
                ServicePointManager.SecurityProtocol |= SecurityProtocolType.Tls12;
                var conf = ReadJson(ConfigPath);
                if (Str(conf, "token") == "")
                {
                    DesktopIndicator.Unavailable(Lang.T("Inscription du poste en attente", "Machine enrollment pending", "Inscripción del equipo pendiente"));
                    try { conf = Enroll(conf); }
                    catch (LocoHttpException e) { Log(e.Status == 403 ? Lang.T("clé d'inscription refusée", "enrollment key refused", "clave de inscripción rechazada") : Lang.T("inscription refusée : ", "enrollment refused: ", "inscripción rechazada: ") + e.Message); return false; }
                    catch (Exception e) { Log(Lang.T("inscription impossible : ", "enrollment failed: ", "inscripción imposible: ") + e.Message); return false; }
                    if (conf == null) { Log(Lang.T("poste non inscrit : adresse du serveur et clé absentes (installeur ou GPO)", "machine not enrolled: server address and key missing (installer or GPO)", "equipo no inscrito: dirección del servidor y clave ausentes (instalador o GPO)")); return false; }
                }
                LoadCa();
                agentServer = Str(conf, "server");
                var state = ReadJson(StatePath) ?? new Dictionary<string, object>();
                double lastScan = 0; int scanHours = 6; bool rescan = true;
                object v;
                if (state.TryGetValue("last_scan", out v)) lastScan = Convert.ToDouble(v);
                if (state.TryGetValue("scan_hours", out v)) scanHours = Math.Max(1, Convert.ToInt32(v));
                if (state.TryGetValue("rescan", out v)) rescan = Convert.ToBoolean(v);
                double now = (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
                var data = Identity();
                data["metrics"] = Metrics();
                // Actions reçues que l'agent traite encore : aucune. Il exécute toutes les actions d'une réponse avant le
                // contact suivant (runLock). Le serveur sait ainsi qu'une action notée « transmise » n'a jamais démarré
                // (réponse perdue, service ou poste arrêté avant de la lire) et la transmet de nouveau. D'abord : l'action
                // coupée par un arrêt (dite avec sa cause) et les comptes rendus restés sur le disque, rendus avant ; ceux qui
                // attendent encore sont déclarés tenus.
                ReportInterrupted(conf);
                data["holding"] = FlushResults(conf);
                string selfUpdateFailed = SelfUpdateFailure();
                if (selfUpdateFailed != "") data["agent_update"] = selfUpdateFailed;   // serveurs 2.212.0 et plus
                if (rescan || firstRun || now - lastScan > scanHours * 3600)
                {
                    data["inventory"] = Inventory();
                    lastScan = now;
                    rescan = false;
                }
                Dictionary<string, object> answer;
                try
                {
                    answer = Checkin(conf, data);
                    offeredVersion = "";
                    NoteOffer(answer);
                    if (firstRun) ClearInstallerKey();
                    firstRun = false;
                    unreachable = 0;
                    Rejected = false;
                    PublishIndicator(answer);
                }
                catch (LocoHttpException e)
                {
                    DesktopIndicator.Unavailable(Lang.T("Contact avec loco refusé", "Contact with loco refused", "Contacto con loco rechazado"));
                    if (e.Status == 401)
                    {
                        // Le canal des sessions distantes s'arrête tant que le contact principal n'est pas rétabli :
                        // sinon il rappellerait le serveur toutes les quelques secondes pour se faire refuser.
                        Rejected = true;
                        // Un MSI d'enrôlement peut avoir été installé sur un service encore présent.
                        // Seule une clé locale fournie par l'installateur autorise ce nouvel enrôlement.
                        if (Setting("Key", true) != "")
                        {
                            try
                            {
                                if (Enroll(conf, true) != null)
                                {
                                    DesktopIndicator.Unavailable(Lang.T("Inscription du poste en cours", "Machine enrollment in progress", "Inscripción del equipo en curso"));
                                    return true;
                                }
                            }
                            catch (Exception enrollment)
                            {
                                Log(Lang.T("réinscription impossible : ", "re-enrollment failed: ", "no se pudo volver a inscribir: ") + enrollment.Message);
                            }
                        }
                        Log(Lang.T("jeton refusé par le serveur (poste retiré du parc ?) : réinstallez l'agent pour le réinscrire", "token refused by the server (machine removed from the fleet?): reinstall the agent to re-enroll it", "token rechazado por el servidor (¿equipo retirado del parque?): reinstale el agente para volver a inscribirlo"));
                        ClearWuProxy(Lang.T("poste refusé par loco", "machine refused by loco", "equipo rechazado por loco"));
                    }
                    else Log(Lang.T("serveur : ", "server: ", "servidor: ") + e.Message);
                    return false;
                }
                catch (Exception e)
                {
                    DesktopIndicator.Unavailable(Lang.T("Serveur loco injoignable", "loco server unreachable", "Servidor loco inaccesible"));
                    Log(Lang.T("serveur injoignable : ", "server unreachable: ", "servidor inaccesible: ") + e.Message);
                    if (++unreachable >= UnreachableLimit) ClearWuProxy(Lang.T("loco injoignable depuis ", "loco unreachable for ", "loco inaccesible desde hace ") + unreachable + Lang.T(" contacts", " check-ins", " contactos"));
                    else if (unreachable == 1 && !WuProxyReachable())
                        ClearWuProxy(Lang.T("proxy de loco injoignable : poste sur un autre réseau, Windows Update en direct", "loco's proxy unreachable: machine on another network, Windows Update goes direct", "proxy de loco inaccesible: equipo en otra red, Windows Update en directo"));
                    if (data.ContainsKey("inventory")) rescan = true;
                    SaveState(lastScan, scanHours, rescan);
                    return false;
                }
                if (answer.TryGetValue("interval", out v)) Interval = Math.Max(30, Convert.ToInt32(v));
                if (answer.TryGetValue("scan_hours", out v)) scanHours = Math.Max(1, Convert.ToInt32(v));
                RememberProxyMode(answer);       // avant les actions : leurs messages de téléchargement en dépendent
                // L'agent se met à jour AVANT d'exécuter ce qu'il a reçu : un poste rallumé après une mise à jour de
                // loco ne doit pas rejouer une action en attente avec l'ancien code (et ses défauts déjà corrigés).
                // Le reste de la réponse sera appliqué par le nouvel agent, au contact suivant.
                if (SelfUpdate(conf, answer))
                {
                    SaveState(lastScan, scanHours, rescan);
                    return true;
                }
                if (ApplyUpdateBlocks(answer)) rescan = true;
                try { ForwardLogs(conf, answer, stopping); }
                catch (Exception e) when (!(e is OutOfMemoryException))     // serveur syslog absent (503), journal illisible : au prochain contact
                {
                    if (!(e is LocoHttpException)) Log(Lang.T("journaux non remontés : ", "logs not forwarded: ", "registros no enviados: ") + e.Message);
                }
                foreach (Dictionary<string, object> cmd in (answer["commands"] as ArrayList) ?? new ArrayList())
                {
                    if (stopping != null && stopping.WaitOne(0)) break;
                    object id = cmd["id"];
                    string action = Str(cmd, "action");
                    Log("action " + id + " : " + action);
                    yieldingCommand = null;
                    yielded = false;
                    Report(conf, id, "running", "", null, null);
                    ActionStarted(id, action);
                    if (action == "scan")
                    {
                        var inv = Inventory();
                        lastScan = now;
                        string err = Str(inv, "error");
                        Report(conf, id, err == "" ? "success" : "failed", err == "" ? "Inventaire transmis." : err, 0, inv);
                    }
                    else if (action == "update" || action == "install-app" || action == "os-upgrade")
                    {
                        var lines = new List<string>();
                        bool ok = true;
                        // Avancement : au plus une remontée par seconde pour une même étape, immédiate à chaque changement.
                        string lastStep = ""; var lastSent = DateTime.MinValue;
                        // Suivi mise à jour par mise à jour (installée, en cours, en échec), pour l'affichage en direct.
                        var pkgOrder = new List<string>();
                        var pkgState = new Dictionary<string, string>();
                        Action<string, string> markPkg = (name, st) =>
                        {
                            if (string.IsNullOrEmpty(name)) return;
                            if (!pkgState.ContainsKey(name)) pkgOrder.Add(name);
                            else if (pkgState[name] == "failed" && st != "failed") return;
                            pkgState[name] = st;
                        };
                        Progress progress = (step, app, index, total, percent, phase) =>
                        {
                            string key = step + "|" + phase + "|" + app + "|" + index;
                            if (key == lastStep && (DateTime.UtcNow - lastSent).TotalSeconds < 1) return;
                            lastStep = key; lastSent = DateTime.UtcNow;
                            var detail = new Dictionary<string, object> { { "step", step }, { "app", app } };
                            if (index > 0 && total > 0) { detail["index"] = index; detail["total"] = total; }
                            if (percent >= 0) detail["percent"] = percent;
                            if (!string.IsNullOrEmpty(phase)) detail["phase"] = phase;
                            if (pkgOrder.Count > 0)
                            {
                                var items = new List<object>();
                                int nOk = 0, nFailed = 0, nRunning = 0;
                                foreach (var n in pkgOrder)
                                {
                                    string s = pkgState[n];
                                    items.Add(new Dictionary<string, object> { { "name", n }, { "state", s } });
                                    if (s == "ok") nOk++; else if (s == "failed") nFailed++; else if (s == "running") nRunning++;
                                }
                                detail["items"] = items;
                                detail["counts"] = new Dictionary<string, object> { { "ok", nOk }, { "failed", nFailed }, { "running", nRunning }, { "total", pkgOrder.Count } };
                            }
                            var report = new Dictionary<string, object> { { "id", id }, { "state", "running" }, { "output", "" }, { "exit_code", null }, { "progress", detail } };
                            try { NoteOffer(Post(Str(conf, "server"), "/agent/api/result", report, Str(conf, "token"))); }
                            catch (Exception) { }
                        };
                        yieldingCommand = Convert.ToString(id);
                        yielded = false;
                        if (action == "os-upgrade")
                        {
                            // Nouvelle version de Windows : elle seule, puis le redémarrage qui la termine.
                            var target = cmd.ContainsKey("target") ? cmd["target"] as Dictionary<string, object> : null;
                            bool restart = false;
                            if (YieldToAgentUpdate(lines)) { YieldReport(conf, id, lines); SaveState(lastScan, scanHours, rescan); return true; }
                            try { ok = target != null && InstallWindowsUpgrade(Str(target, "id"), lines, progress, out restart); }
                            catch (Exception e) { ok = false; lines.Add(UpdateFailure(e)); }
                            if (target == null) lines.Add(Lang.T("Nouvelle version non précisée.", "New version not specified.", "Nueva versión no indicada."));
                            var after = Inventory();
                            lastScan = now;
                            if (ok) lines.Add(Lang.T("Redémarrage dans une minute : Windows termine l'installation pendant ce redémarrage (jusqu'à une heure).", "Rebooting in one minute: Windows finishes the installation during this restart (up to an hour).", "Reinicio en un minuto: Windows termina la instalación durante este reinicio (hasta una hora)."));
                            Report(conf, id, ok ? "success" : "failed", string.Join("\n", lines), ok ? 0 : 1, after);
                            if (ok) { SaveState(lastScan, scanHours, true); Restart(Lang.T("redémarrage pour la nouvelle version de Windows", "reboot for the new Windows version", "reinicio para la nueva versión de Windows")); return true; }
                            continue;
                        }
                        bool selection = false;
                        if (action == "update")
                        {
                            // Sélection faite dans loco (« only ») : seulement ces mises à jour Windows, sans les logiciels du catalogue.
                            HashSet<string> only = null;
                            object onlyValue;
                            if (cmd.TryGetValue("only", out onlyValue) && onlyValue is Dictionary<string, object>)
                            {
                                only = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                                selection = true;
                                object ids;
                                if (((Dictionary<string, object>)onlyValue).TryGetValue("updates", out ids) && ids is System.Collections.IEnumerable)
                                    foreach (object one in (System.Collections.IEnumerable)ids) only.Add(Convert.ToString(one));
                            }
                            // Sélection sans mise à jour Windows (seulement des logiciels) : Windows Update n'est pas consulté.
                            if (only == null || only.Count > 0)
                            {
                                try { ok = InstallWindowsUpdates(lines, only, progress, markPkg); }
                                catch (Exception e) { ok = false; lines.Add(UpdateFailure(e)); }
                            }
                        }
                        object apps;
                        cmd.TryGetValue("apps", out apps);
                        if (!selection && !yielded && !InstallCatalogApps(Str(conf, "server"), apps, lines, progress)) ok = false;
                        object software, softwareFallback;
                        cmd.TryGetValue("software", out software);
                        cmd.TryGetValue("software_fallback", out softwareFallback);
                        // Redémarrage déjà en attente (mises à jour Windows qui viennent de s'installer) : certains
                        // installeurs refusent de poser leurs fichiers avant. On le dit, plutôt que de laisser croire
                        // à un échec du logiciel lui-même.
                        if (action == "update" && software != null && RebootRequired())
                            lines.Add(Lang.T("Un redémarrage est en attente : des installeurs de logiciels peuvent échouer tant qu'il n'a pas eu lieu.",
                                             "A reboot is pending: some software installers may fail until it has happened.",
                                             "Hay un reinicio pendiente: algunos instaladores pueden fallar hasta que se realice."));
                        if (action == "update" && !yielded && !UpgradeSoftware(software, softwareFallback as Dictionary<string, object>, lines, progress, markPkg)) ok = false;
                        if (yielded) { YieldReport(conf, id, lines); SaveState(lastScan, scanHours, true); return true; }
                        // Fini : loco le dit tout de suite (« Vérification de ce qui reste à mettre à jour »), et l'inventaire
                        // rapide rend l'état réel en quelques secondes.
                        progress("finish", "", 0, 0, -1);
                        var inv = Inventory(true);
                        lastScan = now;
                        bool reboot = Convert.ToBoolean(cmd.ContainsKey("reboot") ? cmd["reboot"] : false) && (bool)inv["reboot_required"] && ok;
                        if (reboot) lines.Add(Lang.T("Redémarrage dans une minute.", "Rebooting in one minute.", "Reinicio en un minuto."));
                        Report(conf, id, ok ? "success" : "failed", string.Join("\n", lines), ok ? 0 : 1, inv);
                        if (reboot) { SaveState(lastScan, scanHours, false); Restart(Lang.T("redémarrage après mise à jour", "reboot after update", "reinicio tras la actualización")); return true; }
                    }
                    else if (action == "gpu-driver")
                    {
                        // Pilote graphique NVIDIA : téléchargement (avec son avancement), signature, installation silencieuse.
                        var lines = new List<string>();
                        string app = "NVIDIA " + Str(cmd, "version"), lastKey = "";
                        var lastSent = DateTime.MinValue;
                        Action<string, int> step = (stage, percent) =>
                        {
                            string key = stage + "|" + percent;
                            if (key == lastKey || (stage == "download" && (DateTime.UtcNow - lastSent).TotalSeconds < 1)) return;
                            lastKey = key; lastSent = DateTime.UtcNow;
                            var detail = new Dictionary<string, object> { { "step", stage }, { "app", app } };
                            if (percent >= 0) detail["percent"] = percent;
                            var report = new Dictionary<string, object> { { "id", id }, { "state", "running" }, { "output", "" }, { "exit_code", null }, { "progress", detail } };
                            try { Post(Str(conf, "server"), "/agent/api/result", report, Str(conf, "token")); }
                            catch (Exception) { }
                        };
                        bool ok = InstallGpuDriver(cmd, lines, step);
                        var inv = Inventory();
                        lastScan = now;
                        Report(conf, id, ok ? "success" : "failed", string.Join("\n", lines), ok ? 0 : 1, inv);
                    }
                    else if (action == "run-script")
                    {
                        string output; int code = RunScript(cmd, out output);
                        Report(conf, id, code == 0 ? "success" : "failed", output, code, null);
                    }
                    else if (action == "wazuh")
                    {
                        string output; bool done = WazuhApply(Str(conf, "server"), cmd, out output);
                        Report(conf, id, done ? "success" : "failed", output, done ? 0 : 1, null, WazuhInfo());
                    }
                    else if (action == "wake-relay")
                    {
                        string output; bool sent = RelayWake(cmd, out output);
                        Report(conf, id, sent ? "success" : "failed", output, sent ? 0 : 1, null);
                    }
                    else if (action == "reboot")
                    {
                        Report(conf, id, "success", Lang.T("Redémarrage du poste.", "Rebooting the machine.", "Reiniciando el equipo."), 0, null);
                        SaveState(lastScan, scanHours, true);
                        RestartNow(Lang.T("redémarrage demandé", "reboot requested", "reinicio solicitado"));
                        return true;
                    }
                    else if (action == "uninstall")
                    {
                        Report(conf, id, "success", Lang.T("Agent retiré du poste.", "Agent removed from the machine.", "Agente retirado del equipo."), 0, null);
                        Log(Lang.T("retrait de l'agent demandé par le serveur", "agent removal requested by the server", "retirada del agente solicitada por el servidor"));
                        Uninstall();
                        return true;
                    }
                    else if (action == "remove-package")
                    {
                        // Désinstallation d'un logiciel suivi par winget (son identifiant winget), demandée depuis la fiche du poste.
                        var names = new List<string>();
                        object pkgs;
                        if (cmd.TryGetValue("packages", out pkgs) && pkgs is System.Collections.IEnumerable)
                            foreach (object one in (System.Collections.IEnumerable)pkgs) { string s = Convert.ToString(one); if (!string.IsNullOrEmpty(s)) names.Add(s); }
                        var lines = new List<string>();
                        bool ok = names.Count > 0;
                        if (names.Count == 0) lines.Add(Lang.T("Aucun logiciel indiqué.", "No software given.", "Ningún software indicado."));
                        else
                        {
                            string libraries;
                            string winget = WingetPath(out libraries);
                            if (winget == null) { ok = false; lines.Add(Lang.T("winget absent du poste (paquet App Installer de Microsoft).", "winget is not on this machine (Microsoft App Installer package).", "winget no está en el equipo (paquete App Installer de Microsoft).")); }
                            else foreach (string pid in names)
                            {
                                string output;
                                int code = RunCapture(winget, "uninstall --id \"" + pid + "\" --exact --silent --accept-source-agreements --disable-interactivity", InstallerTimeout, out output, libraries);
                                lines.Add(pid + " : " + WingetMessage(output, code));
                                if (code != 0) ok = false;
                            }
                        }
                        var inv = Inventory(true);
                        lastScan = now;
                        Report(conf, id, ok ? "success" : "failed", string.Join("\n", lines), ok ? 0 : 1, inv);
                    }
                    else if (action == "software-repair")
                    {
                        // Demandé depuis la fiche du poste, sur un logiciel que loco a mis de côté : « Réinstaller »
                        // (désinstaller puis poser la nouvelle version) ou « Réessayer » (le remettre simplement en jeu).
                        var names = new List<string>();
                        object pkgs;
                        if (cmd.TryGetValue("software", out pkgs) && pkgs is System.Collections.IEnumerable)
                            foreach (object one in (System.Collections.IEnumerable)pkgs)
                            {
                                string one_id = Convert.ToString(one);
                                if (WingetIdRe.IsMatch(one_id) && !names.Contains(one_id)) names.Add(one_id);
                            }
                        bool retryOnly = Str(cmd, "mode") == "retry";
                        var lines = new List<string>();
                        bool ok = names.Count > 0;
                        if (names.Count == 0) lines.Add(Lang.T("Aucun logiciel indiqué.", "No software given.", "Ningún software indicado."));
                        else if (retryOnly)
                        {
                            // Remise en jeu : la mise de côté et les compteurs d'échec sont oubliés, l'inventaire qui
                            // suit le remonte comme « à mettre à jour ».
                            var skip = LoadWingetSkip();
                            foreach (string pid in names)
                            {
                                skip.Remove(pid);
                                ForgetFailure(pid);
                                ForgetRepair(pid);
                                lines.Add(pid + Lang.T(" : remis en jeu, il sera réessayé à la prochaine mise à jour",
                                                       ": given another chance, it will be retried at the next update",
                                                       ": vuelve a la lista, se reintentará en la próxima actualización"));
                            }
                            SaveWingetSkip(skip);
                        }
                        else
                        {
                            string libraries;
                            string winget = WingetPath(out libraries);
                            if (winget == null)
                            {
                                ok = false;
                                lines.Add(Lang.T("winget absent du poste (paquet App Installer de Microsoft).", "winget is not on this machine (Microsoft App Installer package).", "winget no está en el equipo (paquete App Installer de Microsoft)."));
                            }
                            else
                            {
                                var skip = LoadWingetSkip();
                                foreach (string pid in names)
                                {
                                    if (!Reinstall(pid, winget, libraries, lines, null, true)) ok = false;
                                    else { skip.Remove(pid); ForgetRepair(pid); }
                                }
                                SaveWingetSkip(skip);
                            }
                        }
                        var inv = Inventory(true);
                        lastScan = now;
                        Report(conf, id, ok ? "success" : "failed", string.Join("\n", lines), ok ? 0 : 1, inv);
                    }
                    else Report(conf, id, "failed", Lang.T("Action non prise en charge : ", "Action not supported: ", "Acción no admitida: ") + action, 1, null);
                }
                SaveState(lastScan, scanHours, rescan);
                ApplyTrust(answer);
                ApplyWuProxy(answer);
                ApplyWindowsUpdatePolicy(answer);
                ApplyWake(answer);
                return true;
            }
            finally { Monitor.Exit(runLock); }
        }

        // ------------------------------------------------------------ journaux du poste vers syslog (par loco)

        const int LogLines = 300;                       // événements par journal et par contact
        const int LogMessage = 4000;
        const long AuditFailure = 0x10000000000000L;    // mot-clé Windows : échec d'audit

        static long NewestRecord(string channel)
        {
            var query = new EventLogQuery(channel, PathType.LogName) { ReverseDirection = true };
            using (var reader = new EventLogReader(query))
            using (var record = reader.ReadEvent())
                return record != null && record.RecordId.HasValue ? record.RecordId.Value : 0;
        }

        // Filtre XPath de l'événement : gravité minimale, ou journal Sécurité (niveaux sans objet : échecs d'audit, et aussi
        // les réussites à partir du niveau Informations).
        static string LogFilter(string channel, int minimum)
        {
            if (channel == "Security") return minimum >= 6 ? "" : " and band(Keywords," + AuditFailure + ")";
            if (minimum <= 3) return " and (Level=1 or Level=2)";
            if (minimum == 4) return " and (Level=1 or Level=2 or Level=3)";
            return " and (Level=0 or Level=1 or Level=2 or Level=3 or Level=4)";
        }

        static Dictionary<string, object> LogEntry(EventRecord record, string channel)
        {
            int level = record.Level.HasValue ? record.Level.Value : 4;
            int severity = level == 1 ? 2 : level == 2 ? 3 : level == 3 ? 4 : level == 5 ? 7 : 6;
            if (channel == "Security") severity = record.Keywords.HasValue && (record.Keywords.Value & AuditFailure) != 0 ? 4 : 6;
            string text = null;
            try { text = record.FormatDescription(); }
            catch (Exception) { }                       // description du fournisseur absente ou illisible
            if (string.IsNullOrWhiteSpace(text)) text = Lang.T("Événement ", "Event ", "Evento ") + record.Id;
            if (text.Length > LogMessage) text = text.Substring(0, LogMessage);
            DateTime when = (record.TimeCreated ?? DateTime.Now).ToUniversalTime();
            return new Dictionary<string, object> {
                { "t", (when - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds }, { "p", severity },
                { "f", channel == "Security" ? 4 : channel == "System" ? 3 : 1 }, { "a", record.ProviderName ?? "-" },
                { "i", record.ProcessId.HasValue ? record.ProcessId.Value.ToString() : "-" }, { "n", record.Id.ToString() },
                { "c", channel }, { "m", text } };
        }

        // Remonte à loco les journaux d'événements, si la consigne du serveur le demande. Position avancée seulement quand
        // loco a relayé : si le serveur syslog est absent (503), les événements repartent au prochain contact.
        static void ForwardLogs(Dictionary<string, object> conf, Dictionary<string, object> answer, WaitHandle stopping)
        {
            object value;
            var settings = answer.TryGetValue("syslog", out value) ? value as Dictionary<string, object> : null;
            if (settings == null)
            {
                if (File.Exists(LogStatePath)) File.Delete(LogStatePath);   // envoi coupé : à la reprise, on repart de ce moment
                return;
            }
            int minimum = settings.TryGetValue("min", out value) ? Convert.ToInt32(value) : 4;
            bool security = settings.TryGetValue("security", out value) && Convert.ToBoolean(value);
            var positions = ReadJson(LogStatePath) ?? new Dictionary<string, object>();
            var channels = security ? new[] { "System", "Application", "Security" } : new[] { "System", "Application" };
            var watch = Stopwatch.StartNew();
            foreach (string channel in channels)
            {
                if (stopping.WaitOne(0) || watch.Elapsed.TotalSeconds > 30) return;
                long newest = NewestRecord(channel);
                if (!positions.ContainsKey(channel))    // à partir de maintenant, pas tout l'historique
                {
                    positions[channel] = newest;
                    SaveJson(LogStatePath, positions);
                    continue;
                }
                long position = Convert.ToInt64(positions[channel]);
                if (newest < position) position = 0;    // journal vidé : numéros repartis de zéro
                if (newest <= position) continue;
                string xpath = "*[System[EventRecordID>" + position + " and EventRecordID<=" + newest + LogFilter(channel, minimum) + "]]";
                var entries = new List<object>();
                long last = position;
                using (var reader = new EventLogReader(new EventLogQuery(channel, PathType.LogName, xpath)))
                {
                    EventRecord record;
                    while (entries.Count < LogLines && (record = reader.ReadEvent()) != null)
                        using (record)
                        {
                            entries.Add(LogEntry(record, channel));
                            if (record.RecordId.HasValue) last = record.RecordId.Value;
                        }
                }
                if (entries.Count > 0)
                {
                    var reply = Post(Str(conf, "server"), "/agent/api/logs", new Dictionary<string, object> { { "entries", entries } }, Str(conf, "token"), 30000);
                    if (reply.ContainsKey("off")) return;
                }
                positions[channel] = entries.Count >= LogLines ? last : newest;
                SaveJson(LogStatePath, positions);
            }
        }

        static void SaveState(double lastScan, int scanHours, bool rescan)
        {
            try
            {
                SaveJson(StatePath, new Dictionary<string, object> { { "last_scan", lastScan }, { "scan_hours", scanHours }, { "rescan", rescan } });
            }
            catch (Exception e) { Log(Lang.T("état non enregistré : ", "status not saved: ", "estado no guardado: ") + e.Message); }
        }

        public static void PrintStatus()
        {
            var conf = ReadJson(ConfigPath);
            string server = conf != null ? Str(conf, "server") : Lang.T("non inscrit (", "not enrolled (", "no inscrito (") + Setting("Server") + ")";
            var rows = new System.Collections.Generic.List<string[]> {
                new[] { Lang.T("Agent", "Agent", "Agente"), "loco-client " + Version },
                new[] { Lang.T("Serveur", "Server", "Servidor"), server },
                new[] { Lang.T("Identifiant", "ID", "Identificador"), conf != null ? Str(conf, "uid") : "-" } };
            if (conf != null && KnownServers(conf).Count > 1)
                rows.Add(new[] { Lang.T("De secours", "Fallback", "De reserva"), string.Join(" ", KnownServers(conf).Skip(1)) });
            int width = 0; foreach (var r in rows) if (r[0].Length > width) width = r[0].Length;
            foreach (var r in rows) Console.WriteLine(r[0].PadRight(width) + " : " + r[1]);
        }
    }
}
