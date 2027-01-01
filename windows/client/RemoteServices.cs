// Services Windows de l'agent : ce que propose le gestionnaire de Windows (services.msc), sur une session du canal distant. Même trame que FileRelay et EventRelay : [u32 longueur en-tête][u32 longueur données] + en-tête JSON +
// données. Opérations : « list », « detail » (lecture), « control » (start, stop, restart, pause, resume), « startup »
// (auto, delayed, manual, disabled), « logon » (compte du service) et « recovery » (que faire s'il échoue). Le serveur contrôle le droit et inscrit chaque action au journal avant de la transmettre ; l'agent,
// lui, refuse toujours d'arrêter ou de reconfigurer ce dont dépendent Windows et sa propre liaison avec loco.
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Management;
using System.Runtime.InteropServices;
using System.Security.Principal;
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
                case "control": return Control(Name(h), Str(h, "action"), Str(h, "dependents") == "True", Strings(h, "args"));
                case "startup": return Startup(Name(h), Str(h, "mode"));
                case "logon": return Logon(Name(h), Str(h, "account"), Str(h, "password"), Str(h, "interact") == "True");
                case "recovery": return Recovery(Name(h), h);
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
                { "can_stop", Text(one, "AcceptStop") == "True" }, { "can_pause", Text(one, "AcceptPause") == "True" },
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
                full["interact"] = Text(one, "DesktopInteract") == "True";
                try { full["recovery"] = ReadRecovery(name); } catch (Exception) { }     // illisible : la page ne le propose pas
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

        byte[] Control(string name, string action, bool withDependents, string[] args)
        {
            if (Array.IndexOf(new[] { "start", "stop", "restart", "pause", "resume" }, action) < 0)
                throw new InvalidDataException(Lang.T("action inconnue", "unknown action", "acción desconocida"));
            using (var one = Find(name)) name = Text(one, "Name");      // nom exact, tel que Windows l'écrit
            var watch = Stopwatch.StartNew();
            using (var service = new ServiceController(name))
            {
                if (action == "start") Start(service, watch, args);
                else if (action == "pause")
                {
                    Allowed(name);
                    if (service.Status != ServiceControllerStatus.Paused) { service.Pause(); Wait(service, ServiceControllerStatus.Paused, watch); }
                }
                else if (action == "resume") Start(service, watch);
                else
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

        static void Start(ServiceController service, Stopwatch watch, string[] args = null)
        {
            service.Refresh();
            if (service.Status == ServiceControllerStatus.Running) return;
            if (service.Status == ServiceControllerStatus.Paused) service.Continue();
            else if (service.Status != ServiceControllerStatus.StartPending) service.Start(args ?? new string[0]);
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
            Open(name, 0x0002, handle =>                                         // SERVICE_CHANGE_CONFIG
            {
                Check(ChangeServiceConfig(handle, NoChange, type, NoChange, null, null, IntPtr.Zero, null, null, null, null));
                if (type != 2) return;
                int delayed = mode == "delayed" ? 1 : 0;
                Check(ChangeServiceConfig2(handle, 3, ref delayed));             // SERVICE_CONFIG_DELAYED_AUTO_START_INFO
            });
            return Current(name);
        }

        static void Open(string name, uint access, Action<IntPtr> work)
        {
            IntPtr manager = OpenSCManager(null, null, 0x0001);                  // SC_MANAGER_CONNECT
            Check(manager != IntPtr.Zero);
            try
            {
                IntPtr handle = OpenService(manager, name, access);
                Check(handle != IntPtr.Zero);
                try { work(handle); } finally { CloseServiceHandle(handle); }
            }
            finally { CloseServiceHandle(manager); }
        }

        static void Check(bool done) { if (!done) throw new Win32Exception(Marshal.GetLastWin32Error()); }

        // ------------------------------------------------------------------ connexion
        // Compte sous lequel le service tourne. Le mot de passe va droit au gestionnaire de services de Windows, qui le
        // garde ; l'agent ne l'écrit nulle part. Comme services.msc, le compte reçoit le droit « ouvrir une session en
        // tant que service », sans lequel le service ne démarrerait pas.
        byte[] Logon(string name, string account, string password, bool interact)
        {
            uint type;
            using (var one = Find(name)) name = Text(one, "Name");
            Allowed(name);
            using (var service = new ServiceController(name)) type = (uint)service.ServiceType;
            bool system = string.Equals(account, "LocalSystem", StringComparison.OrdinalIgnoreCase);
            bool builtin = system || account.StartsWith(@"NT AUTHORITY\", StringComparison.OrdinalIgnoreCase);
            SecurityIdentifier sid = null;
            if (!builtin)
            {
                if (account.IndexOf('\\') < 0 && account.IndexOf('@') < 0) account = @".\" + account;      // compte du poste
                string full = account.StartsWith(@".\") ? Environment.MachineName + account.Substring(1) : account;
                try { sid = (SecurityIdentifier)new NTAccount(full).Translate(typeof(SecurityIdentifier)); }
                catch (Exception) { throw new InvalidOperationException(Lang.T("compte introuvable : ", "account not found: ", "cuenta no encontrada: ") + account); }
            }
            uint wanted = system && interact ? type | 0x100u : type & ~0x100u;       // SERVICE_INTERACTIVE_PROCESS
            Open(name, 0x0002, handle => Check(ChangeServiceConfig(handle, wanted == type ? NoChange : wanted, NoChange, NoChange, null, null,
                IntPtr.Zero, null, account, account.EndsWith("$") ? null : password, null)));      // compte de service géré : sans mot de passe
            if (sid != null) AllowServiceLogon(sid);
            return Current(name);
        }

        static void AllowServiceLogon(SecurityIdentifier sid)
        {
            const string right = "SeServiceLogonRight";
            var attributes = new LsaAttributes { Length = (uint)Marshal.SizeOf(typeof(LsaAttributes)) };
            IntPtr policy, text = Marshal.StringToHGlobalUni(right);
            try
            {
                uint status = LsaOpenPolicy(IntPtr.Zero, ref attributes, 0x0810, out policy);      // POLICY_CREATE_ACCOUNT | POLICY_LOOKUP_NAMES
                if (status != 0) throw new Win32Exception((int)LsaNtStatusToWinError(status));
                try
                {
                    byte[] raw = new byte[sid.BinaryLength];
                    sid.GetBinaryForm(raw, 0);
                    var rights = new[] { new LsaString { Length = (ushort)(right.Length * 2), Maximum = (ushort)(right.Length * 2 + 2), Buffer = text } };
                    status = LsaAddAccountRights(policy, raw, rights, 1);
                    if (status != 0) throw new Win32Exception((int)LsaNtStatusToWinError(status));
                }
                finally { LsaClose(policy); }
            }
            finally { Marshal.FreeHGlobal(text); }
        }

        // ------------------------------------------------------------------ récupération
        static readonly string[] Kinds = { "none", "restart", "reboot", "run" };     // SC_ACTION_TYPE, dans l'ordre de Windows

        static Dictionary<string, object> ReadRecovery(string name)
        {
            var found = new Dictionary<string, object>();
            Open(name, 0x0001, handle =>                                         // SERVICE_QUERY_CONFIG
            {
                uint needed;
                QueryServiceConfig2(handle, 2, IntPtr.Zero, 0, out needed);      // SERVICE_CONFIG_FAILURE_ACTIONS
                IntPtr buffer = Marshal.AllocHGlobal((int)Math.Max(needed, 64));
                try
                {
                    Check(QueryServiceConfig2(handle, 2, buffer, Math.Max(needed, 64), out needed));
                    var info = (FailureActions)Marshal.PtrToStructure(buffer, typeof(FailureActions));
                    var actions = new List<string>();
                    long restart = -1, reboot = -1;
                    for (int i = 0; i < Math.Min((int)info.Count, 3); i++)
                    {
                        int kind = Marshal.ReadInt32(info.Actions, i * 8);
                        long delay = (uint)Marshal.ReadInt32(info.Actions, i * 8 + 4) / 1000;
                        actions.Add(kind >= 0 && kind < Kinds.Length ? Kinds[kind] : "none");
                        if (kind == 1 && restart < 0) restart = delay;
                        if (kind == 2 && reboot < 0) reboot = delay;
                    }
                    while (actions.Count < 3) actions.Add(actions.Count == 0 ? "none" : actions[actions.Count - 1]);   // Windows répète la dernière
                    found["actions"] = actions;
                    found["reset"] = info.Reset == NoChange ? -1L : (long)info.Reset;
                    found["restart_delay"] = restart < 0 ? 60 : restart;
                    found["reboot_delay"] = reboot < 0 ? 60 : reboot;
                    found["command"] = Marshal.PtrToStringUni(info.Command) ?? "";
                    found["message"] = Marshal.PtrToStringUni(info.Message) ?? "";
                    found["on_error"] = QueryServiceConfig2(handle, 4, buffer, 64, out needed) && Marshal.ReadInt32(buffer) != 0;   // arrêts avec erreur
                }
                finally { Marshal.FreeHGlobal(buffer); }
            });
            return found;
        }

        byte[] Recovery(string name, Dictionary<string, object> h)
        {
            string[] wanted = Strings(h, "actions");
            if (wanted.Length != 3) throw new InvalidDataException(Lang.T("actions de récupération invalides", "invalid recovery actions", "acciones de recuperación no válidas"));
            using (var one = Find(name)) name = Text(one, "Name");
            Allowed(name);
            IntPtr actions = Marshal.AllocHGlobal(24), message = IntPtr.Zero, command = IntPtr.Zero, info = IntPtr.Zero;
            try
            {
                bool any = false;
                for (int i = 0; i < 3; i++)
                {
                    int kind = Array.IndexOf(Kinds, wanted[i]);
                    if (kind < 0) throw new InvalidDataException(Lang.T("action de récupération inconnue", "unknown recovery action", "acción de recuperación desconocida"));
                    any |= kind != 0;
                    if (kind == 2) AllowShutdown();                              // exigé par Windows pour programmer un redémarrage
                    long delay = kind == 1 ? Number(h, "restart_delay") : kind == 2 ? Number(h, "reboot_delay") : 0;
                    Marshal.WriteInt32(actions, i * 8, kind);
                    Marshal.WriteInt32(actions, i * 8 + 4, (int)(Math.Max(0, Math.Min(delay, 86400)) * 1000));
                }
                message = Marshal.StringToHGlobalUni(Str(h, "message"));
                command = Marshal.StringToHGlobalUni(Str(h, "command"));
                long reset = Number(h, "reset");
                var full = new FailureActions { Reset = reset < 0 ? NoChange : (uint)Math.Min(reset, 0x7FFFFFFF), Message = message, Command = command,
                    Count = any ? 3u : 0u, Actions = actions };
                info = Marshal.AllocHGlobal(Marshal.SizeOf(typeof(FailureActions)));
                Marshal.StructureToPtr(full, info, false);
                int onError = Str(h, "on_error") == "True" ? 1 : 0;
                Open(name, 0x0012, handle =>                                     // SERVICE_CHANGE_CONFIG | SERVICE_START
                {
                    Check(ChangeServiceConfig2(handle, 2, info));
                    Check(ChangeServiceConfig2(handle, 4, ref onError));
                });
            }
            finally
            {
                Marshal.FreeHGlobal(actions);
                if (message != IntPtr.Zero) Marshal.FreeHGlobal(message);
                if (command != IntPtr.Zero) Marshal.FreeHGlobal(command);
                if (info != IntPtr.Zero) Marshal.FreeHGlobal(info);
            }
            return Current(name);
        }

        static void AllowShutdown()
        {
            IntPtr token;
            Check(OpenProcessToken(GetCurrentProcess(), 0x0028, out token));     // TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY
            try
            {
                var privilege = new Privilege { Count = 1, Attributes = 2 };     // SE_PRIVILEGE_ENABLED
                Check(LookupPrivilegeValue(null, "SeShutdownPrivilege", out privilege.Luid));
                Check(AdjustTokenPrivileges(token, false, ref privilege, 0, IntPtr.Zero, IntPtr.Zero));
            }
            finally { CloseHandle(token); }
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
        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool ChangeServiceConfig2(IntPtr service, uint level, IntPtr info);
        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool QueryServiceConfig2(IntPtr service, uint level, IntPtr buffer, uint size, out uint needed);
        [StructLayout(LayoutKind.Sequential)]
        struct FailureActions { public uint Reset; public IntPtr Message, Command; public uint Count; public IntPtr Actions; }

        [StructLayout(LayoutKind.Sequential)]
        struct LsaAttributes { public uint Length; public IntPtr Root, Name; public uint Attributes; public IntPtr Descriptor, Quality; }
        [StructLayout(LayoutKind.Sequential)]
        struct LsaString { public ushort Length, Maximum; public IntPtr Buffer; }
        [DllImport("advapi32.dll")]
        static extern uint LsaOpenPolicy(IntPtr system, ref LsaAttributes attributes, uint access, out IntPtr policy);
        [DllImport("advapi32.dll")]
        static extern uint LsaAddAccountRights(IntPtr policy, byte[] sid, LsaString[] rights, uint count);
        [DllImport("advapi32.dll")]
        static extern uint LsaClose(IntPtr policy);
        [DllImport("advapi32.dll")]
        static extern uint LsaNtStatusToWinError(uint status);

        [StructLayout(LayoutKind.Sequential, Pack = 4)]
        struct Privilege { public uint Count; public long Luid; public uint Attributes; }
        [DllImport("kernel32.dll")]
        static extern IntPtr GetCurrentProcess();
        [DllImport("kernel32.dll")]
        static extern bool CloseHandle(IntPtr handle);
        [DllImport("advapi32.dll", SetLastError = true)]
        static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
        [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool LookupPrivilegeValue(string system, string name, out long luid);
        [DllImport("advapi32.dll", SetLastError = true)]
        static extern bool AdjustTokenPrivileges(IntPtr token, bool disableAll, ref Privilege state, uint size, IntPtr previous, IntPtr needed);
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
        static string[] Strings(Dictionary<string, object> d, string key)
        {
            object v;
            var list = new List<string>();
            if (d.TryGetValue(key, out v) && v is System.Collections.IEnumerable && !(v is string))
                foreach (object one in (System.Collections.IEnumerable)v) list.Add(Convert.ToString(one) ?? "");
            return list.ToArray();
        }
        static long Number(Dictionary<string, object> d, string key) { long n; return long.TryParse(Str(d, key), out n) ? n : 0; }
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
