// Observateur d'événements de l'agent Windows : lit les journaux d'événements à la demande, en lecture seule, sur une
// session du canal distant (comme les fichiers). Même trame que FileRelay : [u32 longueur en-tête][u32 longueur données]
// + en-tête JSON + données ; les événements partent en JSON dans les données (bornées à ~900 Ko par réponse).
// Opérations : « hello » (journaux disponibles), « query » (événements filtrés, du plus récent au plus ancien, par pages),
// « detail » (message complet et XML d'un événement). Rien n'est jamais écrit ni effacé dans les journaux.
using System;
using System.Collections.Generic;
using System.Diagnostics.Eventing.Reader;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;

namespace Loco
{
    internal sealed class EventRelay : IDisposable
    {
        const int HeaderMax = 64 * 1024, DataMax = 64 * 1024;
        const int PageMax = 200;                    // événements par page, au plus
        const int MessageMax = 2000;                // message d'un événement dans une page (le détail donne la suite)
        const int DetailMax = 32 * 1024;            // message complet et XML d'un événement
        const int ReplyBudget = 900 * 1024;         // octets d'événements par réponse (le relais borne la trame à 1 Mo)
        const int ScanMax = 20000;                  // événements parcourus au plus pour une page (recherche de texte)
        const double TimeBudget = 8.0;              // secondes de lecture au plus pour une page : la suite reste à demander
        const long AuditFailure = 0x10000000000000L, AuditSuccess = 0x20000000000000L;
        // Journaux proposés d'abord (s'ils existent sur le poste) ; les autres restent accessibles par leur nom.
        static readonly string[] Preferred = {
            "System", "Application", "Security", "Setup",
            "Microsoft-Windows-WindowsUpdateClient/Operational", "Microsoft-Windows-Windows Defender/Operational",
            "Microsoft-Windows-Bits-Client/Operational", "Microsoft-Windows-TaskScheduler/Operational",
            "Microsoft-Windows-GroupPolicy/Operational", "Microsoft-Windows-PowerShell/Operational",
            "Microsoft-Windows-TerminalServices-LocalSessionManager/Operational", "Microsoft-Windows-Kernel-PnP/Configuration" };
        // Nom de fournisseur : rien qui puisse sortir de la chaîne XPath (ni guillemet, ni crochet).
        static readonly Regex SourceRe = new Regex(@"^[\w .\-/()]{1,200}$");

        readonly AnonymousPipeServerStream requestOut;
        readonly AnonymousPipeClientStream requestIn;
        readonly AnonymousPipeServerStream responseOut;
        readonly AnonymousPipeClientStream responseIn;
        readonly Thread worker;
        readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 4 * 1024 * 1024 };
        HashSet<string> known;
        bool disposed;

        public EventRelay()
        {
            requestOut = new AnonymousPipeServerStream(PipeDirection.Out, HandleInheritability.None);
            requestIn = new AnonymousPipeClientStream(PipeDirection.In, requestOut.GetClientHandleAsString());
            responseOut = new AnonymousPipeServerStream(PipeDirection.Out, HandleInheritability.None);
            responseIn = new AnonymousPipeClientStream(PipeDirection.In, responseOut.GetClientHandleAsString());
            worker = new Thread(Serve) { IsBackground = true, Name = "loco-events" };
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
                    catch (Exception e) { reply.Clear(); reply["ok"] = false; reply["error"] = Trim(e.Message); }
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
                case "hello": return Hello(reply);
                case "query": return Query(h, reply);
                case "detail": return Detail(Log(h), Long(h, "record"), reply);
                default: throw new InvalidDataException(Lang.T("opération inconnue", "unknown operation", "operación desconocida"));
            }
        }

        HashSet<string> Known()
        {
            if (known == null)
                known = new HashSet<string>(EventLogSession.GlobalSession.GetLogNames(), StringComparer.OrdinalIgnoreCase);
            return known;
        }

        // Journal demandé : seulement un journal qui existe sur ce poste (son nom n'entre dans aucune requête XPath).
        string Log(Dictionary<string, object> h)
        {
            string name = Str(h, "log");
            if (name == "" || name.Length > 256 || !Known().Contains(name))
                throw new InvalidDataException(Lang.T("journal inconnu sur ce poste : ", "log not found on this machine: ", "registro desconocido en este equipo: ") + name);
            return name;
        }

        byte[] Hello(Dictionary<string, object> reply)
        {
            var logs = new List<object>();
            foreach (string name in Preferred)
            {
                if (!Known().Contains(name)) continue;
                long count = -1;
                bool enabled = true;
                try { using (var info = new EventLogConfiguration(name)) enabled = info.IsEnabled; } catch (Exception) { }
                try { var info = EventLogSession.GlobalSession.GetLogInformation(name, PathType.LogName); if (info.RecordCount.HasValue) count = info.RecordCount.Value; }
                catch (Exception) { }
                logs.Add(new Dictionary<string, object> { { "name", name }, { "records", count }, { "enabled", enabled } });
            }
            reply["logs"] = logs;
            reply["host"] = Environment.MachineName;
            return new byte[0];
        }

        // Événements du journal, du plus récent au plus ancien, filtrés par niveau, période, fournisseur et numéro ; le
        // texte est cherché dans le message. « before » reprend sous le dernier numéro d'enregistrement déjà vu.
        byte[] Query(Dictionary<string, object> h, Dictionary<string, object> reply)
        {
            string log = Log(h);
            bool security = string.Equals(log, "Security", StringComparison.OrdinalIgnoreCase);
            var parts = new List<string>();
            if (security)
            {
                string audit = Str(h, "audit");
                if (audit == "failure") parts.Add("band(Keywords," + AuditFailure + ")");
                else if (audit == "success") parts.Add("band(Keywords," + AuditSuccess + ")");
            }
            else
            {
                var levels = new List<string>();
                object raw;
                if (h.TryGetValue("levels", out raw) && raw is System.Collections.IEnumerable && !(raw is string))
                    foreach (object one in (System.Collections.IEnumerable)raw)
                    {
                        int level;
                        if (!int.TryParse(Convert.ToString(one), out level) || level < 1 || level > 5) continue;
                        levels.Add("Level=" + level);
                        if (level == 4) levels.Add("Level=0");          // « toujours journalisé » : affiché en Information
                    }
                if (levels.Count > 0 && levels.Count < 6) parts.Add("(" + string.Join(" or ", levels.ToArray()) + ")");
            }
            long hours = Long(h, "hours");
            if (hours > 0) parts.Add("TimeCreated[timediff(@SystemTime) <= " + Math.Min(hours, 24L * 3650) * 3600000L + "]");
            long eventId = Long(h, "event_id");
            if (eventId > 0) parts.Add("EventID=" + Math.Min(eventId, 65535));
            string source = Str(h, "source").Trim();
            if (source != "")
            {
                if (!SourceRe.IsMatch(source)) throw new InvalidDataException(Lang.T("nom de source invalide", "invalid source name", "nombre de origen no válido"));
                parts.Add("Provider[@Name='" + source + "']");
            }
            long before = Long(h, "before");
            if (before > 0) parts.Add("EventRecordID<" + before);
            string xpath = parts.Count == 0 ? "*" : "*[System[" + string.Join(" and ", parts.ToArray()) + "]]";
            int max = (int)Math.Max(1, Math.Min(PageMax, Long(h, "max") > 0 ? Long(h, "max") : 100));
            string text = Str(h, "text").Trim();

            var events = new List<object>();
            int scanned = 0, size = 0;
            long last = 0;
            bool more = false;
            var watch = Stopwatch.StartNew();
            using (var reader = new EventLogReader(new EventLogQuery(log, PathType.LogName, xpath) { ReverseDirection = true }))
            {
                EventRecord record;
                while ((record = reader.ReadEvent()) != null)
                    using (record)
                    {
                        scanned++;
                        if (record.RecordId.HasValue) last = record.RecordId.Value;
                        string message = Message(record);
                        if (text == "" || Matches(record, message, text))
                        {
                            var entry = Entry(record, message, security);
                            size += Encoding.UTF8.GetByteCount(json.Serialize(entry));
                            events.Add(entry);
                        }
                        if (events.Count >= max || size >= ReplyBudget || scanned >= ScanMax || watch.Elapsed.TotalSeconds >= TimeBudget)
                        {
                            var next = reader.ReadEvent();          // y en a-t-il d'autres ? (lu puis rendu aussitôt)
                            more = next != null;
                            if (next != null) next.Dispose();
                            break;
                        }
                    }
            }
            reply["count"] = events.Count;
            reply["scanned"] = scanned;
            reply["more"] = more;
            reply["next"] = last;                     // à repasser en « before » pour la suite
            reply["partial"] = more && events.Count < max;    // arrêt sur le temps ou le volume parcouru, pas sur le nombre
            return Encoding.UTF8.GetBytes(json.Serialize(events));
        }

        static bool Matches(EventRecord record, string message, string text)
        {
            var culture = System.Globalization.CultureInfo.InvariantCulture.CompareInfo;
            const System.Globalization.CompareOptions loose = System.Globalization.CompareOptions.IgnoreCase | System.Globalization.CompareOptions.IgnoreNonSpace;
            return culture.IndexOf(message, text, loose) >= 0
                || culture.IndexOf(record.ProviderName ?? "", text, loose) >= 0
                || record.Id.ToString() == text;
        }

        static string Message(EventRecord record)
        {
            string text = null;
            try { text = record.FormatDescription(); }
            catch (Exception) { }                    // description du fournisseur absente ou illisible
            if (string.IsNullOrWhiteSpace(text))
            {
                // Sans description : les données brutes de l'événement, comme l'observateur de Windows les montre alors.
                var values = new List<string>();
                try { foreach (var p in record.Properties) values.Add(Convert.ToString(p.Value)); } catch (Exception) { }
                text = values.Count > 0 ? string.Join(" · ", values.ToArray()) : "";
            }
            return text.Trim();
        }

        static Dictionary<string, object> Entry(EventRecord record, string message, bool security)
        {
            int level = record.Level.HasValue ? record.Level.Value : 4;
            string audit = "";
            if (security && record.Keywords.HasValue)
                audit = (record.Keywords.Value & AuditFailure) != 0 ? "failure" : (record.Keywords.Value & AuditSuccess) != 0 ? "success" : "";
            DateTime when = (record.TimeCreated ?? DateTime.Now).ToUniversalTime();
            return new Dictionary<string, object> {
                { "record", record.RecordId.HasValue ? record.RecordId.Value : 0 },
                { "time", (long)(when - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds },
                { "level", level == 0 ? 4 : level }, { "audit", audit },
                { "source", record.ProviderName ?? "" }, { "id", record.Id },
                { "message", message.Length > MessageMax ? message.Substring(0, MessageMax) + "…" : message },
                { "long", message.Length > MessageMax } };
        }

        byte[] Detail(string log, long recordId, Dictionary<string, object> reply)
        {
            if (recordId <= 0) throw new InvalidDataException(Lang.T("événement non précisé", "event not given", "evento no indicado"));
            using (var reader = new EventLogReader(new EventLogQuery(log, PathType.LogName, "*[System[EventRecordID=" + recordId + "]]")))
            using (var record = reader.ReadEvent())
            {
                if (record == null) throw new InvalidDataException(Lang.T("événement introuvable (journal effacé ou recyclé ?)", "event not found (log cleared or rolled over?)", "evento no encontrado (¿registro borrado o reciclado?)"));
                string message = Message(record), xml = "";
                try { xml = record.ToXml(); } catch (Exception) { }
                string task = "", user = "";
                try { task = record.TaskDisplayName ?? ""; } catch (Exception) { }
                try { if (record.UserId != null) user = record.UserId.Translate(typeof(System.Security.Principal.NTAccount)).Value; } catch (Exception) { if (record.UserId != null) user = record.UserId.Value; }
                var full = new Dictionary<string, object> {
                    { "message", message.Length > DetailMax ? message.Substring(0, DetailMax) + "…" : message },
                    { "xml", xml.Length > DetailMax ? xml.Substring(0, DetailMax) + "…" : xml },
                    { "task", task }, { "user", user }, { "computer", record.MachineName ?? "" },
                    { "process", record.ProcessId.HasValue ? record.ProcessId.Value : 0 } };
                return Encoding.UTF8.GetBytes(json.Serialize(full));
            }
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
        static string Trim(string s) { return s != null && s.Length > 300 ? s.Substring(0, 300) : (s ?? ""); }
        static string Str(Dictionary<string, object> d, string key) { object v; return d.TryGetValue(key, out v) && v != null ? v.ToString() : ""; }
        static long Long(Dictionary<string, object> d, string key)
        {
            object v;
            long n;
            return d.TryGetValue(key, out v) && v != null && long.TryParse(Convert.ToString(v, System.Globalization.CultureInfo.InvariantCulture), out n) ? n : 0;
        }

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
