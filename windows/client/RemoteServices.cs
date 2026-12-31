// Services Windows de l'agent : liste, détail, démarrage, arrêt, redémarrage et type de démarrage, sur une session du
// canal distant. Même trame que FileRelay et EventRelay : [u32 longueur en-tête][u32 longueur données] + en-tête JSON +
// données. Opérations : « list », « detail » (lecture), « control » (start, stop, restart) et « startup » (auto, delayed,
// manual, disabled). Le serveur contrôle le droit et inscrit chaque action au journal avant de la transmettre ; l'agent,
// lui, refuse toujours d'arrêter ou de reconfigurer ce dont dépendent Windows et sa propre liaison avec loco.
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Management;
using System.Runtime.InteropServices;
using System.ServiceProcess;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32;

namespace Loco
{
    internal sealed class ServiceRelay : IDisposable
    {
        const int HeaderMax = 64 * 1024, DataMax = 64 * 1024;
        const int DescriptionMax = 300;             // description dans la liste (le détail donne la suite)
        const int ReplyBudget = 900 * 1024;         // octets par réponse (le relais borne la trame à 1 Mo)
        const int WaitSeconds = 45;                 // attente d'un changement d'état, services dépendants compris
        // Un nom de service ne contient ni barre ni guillemet : rien ne peut sortir de la requête WMI.
        static readonly Regex NameRe = new Regex(@"^[^/\\'""\x00-\x1f]{1,256}$");
        // Jamais arrêtés ni reconfigurés d'ici : l'agent lui-même, ce sans quoi Windows ne tient pas debout, et le
        // réseau du poste — le couper rendrait le poste injoignable, sans moyen de revenir en arrière à distance.
        static readonly HashSet<string> Protected = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
            "loco-client", "RpcSs", "RpcEptMapper", "DcomLaunch", "LSM", "SamSs", "Netlogon", "KeyIso", "EventLog", "PlugPlay",
            "Power", "ProfSvc", "gpsvc", "Winmgmt", "BrokerInfrastructure", "SystemEventsBroker", "CoreMessagingRegistrar",
            "UserManager", "StateRepository", "Schedule", "CryptSvc", "TrustedInstaller", "BFE", "nsi", "Dhcp", "Dnscache",
            "NlaSvc", "netprofm", "WlanSvc", "NTDS", "DNS", "Kdc" };

        readonly AnonymousPipeServerStream requestOut;
        readonly AnonymousPipeClientStream requestIn;
        readonly AnonymousPipeServerStream responseOut;
        readonly AnonymousPipeClientStream responseIn;
        readonly Thread worker;
        readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 4 * 1024 * 1024 };
        bool disposed;

        public ServiceRelay()
        {
            requestOut = new AnonymousPipeServerStream(PipeDirection.Out, HandleInheritability.None);
            requestIn = new AnonymousPipeClientStream(PipeDirection.In, requestOut.GetClientHandleAsString());
            responseOut = new AnonymousPipeServerStream(PipeDirection.Out, HandleInheritability.None);
            responseIn = new AnonymousPipeClientStream(PipeDirection.In, responseOut.GetClientHandleAsString());
            worker = new Thread(Serve) { IsBackground = true, Name = "loco-services" };
            worker.Start();
        }

        public Stream Reader { get { return responseIn; } }
        public Stream Writer { get { return requestOut; } }

        void Serve()
        {
            try
            {
                while (true)
                {
                    byte[] prefix = ReadExactly(requestIn, 8);
                    if (prefix == null) break;
                    int hlen = BE(prefix, 0), dlen = BE(prefix, 4);
                    if (hlen < 0 || dlen < 0 || hlen > HeaderMax || dlen > DataMax) throw new InvalidDataException("trame trop grande");
                    byte[] headerBytes = ReadExactly(requestIn, hlen), data = ReadExactly(requestIn, dlen);
                    if (headerBytes == null || data == null) throw new InvalidDataException("flux interrompu");
                    var header = json.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(headerBytes)) ?? new Dictionary<string, object>();
                    object id; header.TryGetValue("id", out id);
                    var reply = new Dictionary<string, object>();
                    byte[] payload = new byte[0];
                    try { payload = Handle(header, reply); reply["ok"] = true; }
                    catch (Exception e) { reply.Clear(); reply["ok"] = false; reply["error"] = Reason(e); }
                    reply["id"] = id;
                    WriteFrame(reply, payload);
                }
            }
            catch (Exception) { /* tube fermé ou protocole invalide : la session s'arrête */ }
            finally { try { responseOut.Dispose(); } catch (Exception) { } }
        }

        byte[] Handle(Dictionary<string, object> h, Dictionary<string, object> reply)
        {
            switch (Str(h, "op"))
            {
                case "list": return List(reply);
                case "detail": return Detail(Name(h));
                case "control": return Control(Name(h), Str(h, "action"), Str(h, "dependents") == "True");
                case "startup": return Startup(Name(h), Str(h, "mode"));
                default: throw new InvalidDataException(Lang.T("opération inconnue", "unknown operation", "operación desconocida"));
            }
        }

        static string Name(Dictionary<string, object> h)
        {
            string name = Str(h, "service");
            if (!NameRe.IsMatch(name)) throw new InvalidDataException(Lang.T("nom de service invalide", "invalid service name", "nombre de servicio no válido"));
            return name;
        }

        // ------------------------------------------------------------------ lecture
        byte[] List(Dictionary<string, object> reply)
        {
            var services = new List<object>();
            int size = 0;
            bool cut = false;
            using (var search = new ManagementObjectSearcher("SELECT * FROM Win32_Service"))
            using (var found = search.Get())
                foreach (ManagementObject one in found)
                    using (one)
                    {
                        if (cut) continue;
                        var entry = Entry(one, DescriptionMax);
                        size += Encoding.UTF8.GetByteCount(json.Serialize(entry)) + 1;
                        if (size > ReplyBudget) { cut = true; continue; }
                        services.Add(entry);
                    }
            reply["count"] = services.Count;
            reply["partial"] = cut;
            return Encoding.UTF8.GetBytes(json.Serialize(services));
        }

        static Dictionary<string, object> Entry(ManagementObject one, int descriptionMax)
        {
            string name = Text(one, "Name"), description = Text(one, "Description"), startup = Text(one, "StartMode").ToLowerInvariant();
            if (startup == "auto" && Text(one, "DelayedAutoStart") == "True") startup = "delayed";
            return new Dictionary<string, object> {
                { "name", name }, { "display", Text(one, "DisplayName") },
                { "description", description.Length > descriptionMax ? description.Substring(0, descriptionMax) + "…" : description },
                { "state", Text(one, "State").ToLowerInvariant().Replace(' ', '_') }, { "startup", startup },
                { "trigger", Triggered(name) }, { "account", Text(one, "StartName") }, { "protected", Protected.Contains(name) } };
        }

        // Service lancé par un déclencheur : « automatique » et arrêté est alors son état normal.
        static bool Triggered(string name)
        {
            try { using (var key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Services\" + name + @"\TriggerInfo")) return key != null; }
            catch (Exception) { return false; }
        }

        static ManagementObject Find(string name)
        {
            using (var search = new ManagementObjectSearcher("SELECT * FROM Win32_Service WHERE Name='" + name + "'"))
            using (var found = search.Get())
                foreach (ManagementObject one in found) return one;
            throw new InvalidDataException(Lang.T("service introuvable sur ce poste : ", "service not found on this machine: ", "servicio no encontrado en este equipo: ") + name);
        }

        byte[] Detail(string name)
        {
            using (var one = Find(name))
            using (var service = new ServiceController(name))
            {
                var full = Entry(one, 4000);
                full["path"] = Text(one, "PathName");
                full["pid"] = Number(one, "ProcessId");
                full["exit_code"] = Number(one, "ExitCode");
                full["depends_on"] = Related(service, false);
                full["dependents"] = Related(service, true);
                return Encoding.UTF8.GetBytes(json.Serialize(full));
            }
        }

        static List<object> Related(ServiceController service, bool dependents)
        {
            var list = new List<object>();
            ServiceController[] all;
            try { all = dependents ? service.DependentServices : service.ServicesDependedOn; } catch (Exception) { return list; }
            foreach (var other in all)
                using (other)
                {
                    string name = other.ServiceName, display = name;
                    bool running = false;
                    try { display = other.DisplayName; running = other.Status != ServiceControllerStatus.Stopped; } catch (Exception) { }
                    list.Add(new Dictionary<string, object> { { "name", name }, { "display", display }, { "running", running } });
                }
            return list;
        }

        // ------------------------------------------------------------------ actions
        static void Allowed(string name)
        {
            if (Protected.Contains(name))
                throw new InvalidOperationException(Lang.T("service protégé, indispensable à Windows ou à la liaison avec loco : ", "protected service, required by Windows or by the link with loco: ", "servicio protegido, indispensable para Windows o para el enlace con loco: ") + name);
        }

        byte[] Control(string name, string action, bool withDependents)
        {
            if (action != "start" && action != "stop" && action != "restart")
                throw new InvalidDataException(Lang.T("action inconnue", "unknown action", "acción desconocida"));
            using (var one = Find(name)) name = Text(one, "Name");      // nom exact, tel que Windows l'écrit
            var watch = Stopwatch.StartNew();
            using (var service = new ServiceController(name))
            {
                if (action != "start")
                {
                    Allowed(name);
                    // Windows refuse d'arrêter un service dont d'autres dépendent encore. Ils ne sont arrêtés que si la
                    // demande le dit, et aucun ne l'est si l'un d'eux est protégé.
                    var running = new List<string>();
                    foreach (var other in service.DependentServices)
                        using (other) if (other.Status != ServiceControllerStatus.Stopped) running.Add(other.ServiceName);
                    foreach (string other in running) Allowed(other);
                    if (running.Count > 0 && !withDependents)
                        throw new InvalidOperationException(Lang.T("des services en cours en dépendent : ", "running services depend on it: ", "dependen de él servicios en ejecución: ") + string.Join(", ", running.ToArray()));
                    foreach (string other in running) using (var dependent = new ServiceController(other)) Stop(dependent, watch);
                    Stop(service, watch);
                    if (action == "restart")
                    {
                        Start(service, watch);
                        running.Reverse();                             // rendus dans l'ordre inverse de leur arrêt
                        foreach (string other in running) using (var dependent = new ServiceController(other)) Start(dependent, watch);
                    }
                }
                else Start(service, watch);
            }
            return Current(name);
        }

        static void Stop(ServiceController service, Stopwatch watch)
        {
            service.Refresh();
            if (service.Status == ServiceControllerStatus.Stopped) return;
            if (service.Status != ServiceControllerStatus.StopPending) service.Stop();
            Wait(service, ServiceControllerStatus.Stopped, watch);
        }

        static void Start(ServiceController service, Stopwatch watch)
        {
            service.Refresh();
            if (service.Status == ServiceControllerStatus.Running) return;
            if (service.Status == ServiceControllerStatus.Paused) service.Continue();
            else if (service.Status != ServiceControllerStatus.StartPending) service.Start();
            Wait(service, ServiceControllerStatus.Running, watch);
        }

        static void Wait(ServiceController service, ServiceControllerStatus wanted, Stopwatch watch)
        {
            double left = Math.Max(1.0, WaitSeconds - watch.Elapsed.TotalSeconds);
            try { service.WaitForStatus(wanted, TimeSpan.FromSeconds(left)); }
            catch (System.ServiceProcess.TimeoutException)
            {
                throw new InvalidOperationException(service.ServiceName + Lang.T(" n'a pas atteint l'état demandé dans le délai : actualisez la liste pour suivre son état.", " did not reach the requested state in time: refresh the list to follow it.", " no alcanzó el estado solicitado a tiempo: actualice la lista para seguirlo."));
            }
        }

        byte[] Startup(string name, string mode)
        {
            uint type;
            switch (mode)
            {
                case "auto": case "delayed": type = 2; break;
                case "manual": type = 3; break;
                case "disabled": type = 4; break;
                default: throw new InvalidDataException(Lang.T("type de démarrage inconnu", "unknown startup type", "tipo de inicio desconocido"));
            }
            using (var one = Find(name)) name = Text(one, "Name");
            Allowed(name);
            IntPtr manager = OpenSCManager(null, null, 0x0001);                  // SC_MANAGER_CONNECT
            if (manager == IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
            try
            {
                IntPtr handle = OpenService(manager, name, 0x0002);              // SERVICE_CHANGE_CONFIG
                if (handle == IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
                try
                {
                    if (!ChangeServiceConfig(handle, NoChange, type, NoChange, null, null, IntPtr.Zero, null, null, null, null))
                        throw new Win32Exception(Marshal.GetLastWin32Error());
                    if (type == 2)
                    {
                        int delayed = mode == "delayed" ? 1 : 0;
                        if (!ChangeServiceConfig2(handle, 3, ref delayed))       // SERVICE_CONFIG_DELAYED_AUTO_START_INFO
                            throw new Win32Exception(Marshal.GetLastWin32Error());
                    }
                }
                finally { CloseServiceHandle(handle); }
            }
            finally { CloseServiceHandle(manager); }
            return Current(name);
        }

        byte[] Current(string name) { using (var one = Find(name)) return Encoding.UTF8.GetBytes(json.Serialize(Entry(one, DescriptionMax))); }

        const uint NoChange = 0xFFFFFFFF;
        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern IntPtr OpenSCManager(string machine, string database, uint access);
        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern IntPtr OpenService(IntPtr manager, string name, uint access);
        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool ChangeServiceConfig(IntPtr service, uint type, uint start, uint error, string path, string group, IntPtr tag,
            string dependencies, string account, string password, string display);
        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool ChangeServiceConfig2(IntPtr service, uint level, ref int info);
        [DllImport("advapi32.dll", SetLastError = true)]
        static extern bool CloseServiceHandle(IntPtr handle);

        // ------------------------------------------------------------------ trames
        // ServiceController enveloppe la vraie raison (« Le service ne peut pas être démarré… ») dans une phrase générale.
        static string Reason(Exception e)
        {
            var native = e as Win32Exception ?? e.InnerException as Win32Exception;
            string text = native != null ? native.Message + " (" + native.NativeErrorCode + ")" : e.Message;
            return text != null && text.Length > 600 ? text.Substring(0, 600) : (text ?? "");
        }

        void WriteFrame(Dictionary<string, object> header, byte[] data)
        {
            byte[] hb = Encoding.UTF8.GetBytes(json.Serialize(header));
            byte[] prefix = new byte[8];
            PutBE(prefix, 0, hb.Length); PutBE(prefix, 4, data.Length);
            responseOut.Write(prefix, 0, 8);
            responseOut.Write(hb, 0, hb.Length);
            if (data.Length > 0) responseOut.Write(data, 0, data.Length);
            responseOut.Flush();
        }

        static byte[] ReadExactly(Stream stream, int count)
        {
            byte[] buffer = new byte[count];
            int got = 0, n;
            while (got < count && (n = stream.Read(buffer, got, count - got)) > 0) got += n;
            return got < count ? null : buffer;
        }

        static int BE(byte[] b, int at) { return (b[at] << 24) | (b[at + 1] << 16) | (b[at + 2] << 8) | b[at + 3]; }
        static void PutBE(byte[] b, int at, int v) { b[at] = (byte)(v >> 24); b[at + 1] = (byte)(v >> 16); b[at + 2] = (byte)(v >> 8); b[at + 3] = (byte)v; }
        static string Str(Dictionary<string, object> d, string key) { object v; return d.TryGetValue(key, out v) && v != null ? v.ToString() : ""; }
        // Propriété absente de cette version de Windows, ou illisible : vide.
        static string Text(ManagementObject one, string key) { try { return Convert.ToString(one[key]) ?? ""; } catch (Exception) { return ""; } }
        static long Number(ManagementObject one, string key) { long n; return long.TryParse(Text(one, key), out n) ? n : 0; }

        public void Dispose()
        {
            if (disposed) return;
            disposed = true;
            try { requestOut.Dispose(); } catch (Exception) { }
            try { requestIn.Dispose(); } catch (Exception) { }
            try { responseIn.Dispose(); } catch (Exception) { }
            if (worker != null) worker.Join(2000);
            try { responseOut.Dispose(); } catch (Exception) { }
        }
    }
}
