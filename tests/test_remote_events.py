"""Observateur d'événements des postes Windows : onglet de la fiche (version, système, droit), ouverture de la session
« events », relais vers l'agent, outil MCP read_event_log face à un agent Windows simulé (mêmes trames que l'agent C#),
et garde-fous du code de l'agent (lecture seule, aucune injection XPath, réponses bornées)."""

import base64
import json
import os
import struct
import threading
import time
import unittest

import test_permissions
from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from test_mcp import Client, McpTest, create
from loco import config, fleet, mcp_remote, permissions
from loco.db import transaction

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CURRENT = dict(WINDOWS, agent_version=config.VERSION, hostname="thomas2")


def frame(header, data=b""):
    blob = json.dumps(header).encode()
    return struct.pack(">II", len(blob), len(data)) + blob + data


EVENTS = [
    {"record": 9003, "time": 1796200000, "level": 2, "audit": "", "source": "Service Control Manager", "id": 7031,
     "message": "Le service Windows Update s'est arrêté de façon inattendue.", "long": False},
    {"record": 9002, "time": 1796199000, "level": 3, "audit": "", "source": "Microsoft-Windows-WindowsUpdateClient", "id": 20,
     "message": "Échec de l'installation : 0x80072EFE.", "long": False},
    {"record": 9001, "time": 1796198000, "level": 4, "audit": "", "source": "EventLog", "id": 6013, "message": "Durée de fonctionnement.", "long": False},
]


class WindowsEventsAgent(threading.Thread):
    """Ce que fait l'agent Windows (RemoteEvents.cs) pour une session « events » : hello, query, detail."""
    kind = "events"

    def __init__(self, agent):
        super().__init__(daemon=True)
        self.agent, self.stopping, self.queries = agent, threading.Event(), []
        self.state = {}                                   # sid -> {ack, seq, buffer}

    def answer(self, header):
        op = header.get("op")
        if op == "hello":
            return {"ok": True, "logs": [{"name": "System", "records": 3, "enabled": True},
                                         {"name": "Security", "records": 0, "enabled": True}]}, b""
        if op == "query":
            self.queries.append(header)
            levels = set(header.get("levels") or [1, 2, 3, 4, 5])
            found = [e for e in EVENTS if e["level"] in levels and (not header.get("before") or e["record"] < header["before"])]
            page = found[:header.get("max", 100)]
            return {"ok": True, "count": len(page), "scanned": len(found), "more": len(found) > len(page),
                    "next": page[-1]["record"] if page else 0, "partial": False}, json.dumps(page).encode()
        if op == "detail":
            return {"ok": True}, json.dumps({"message": "Message complet.", "xml": "<Event/>", "task": "", "user": "SYSTEM",
                                             "computer": "thomas2", "process": 4}).encode()
        return {"ok": False, "error": "opération inconnue"}, b""

    def run(self):
        while not self.stopping.is_set():
            updates = []
            for sid, s in self.state.items():
                item = {"id": sid, "ack": s["ack"], "state": "active"}
                if s["out"]:
                    s["seq"] += 1
                    item.update(seq=s["seq"], data=base64.b64encode(bytes(s["out"])).decode())
                    s["out"].clear()
                updates.append(item)
            reply = self.agent.post("/agent/api/remote", {"sessions": updates}, self.agent.token).get_json() or {"sessions": []}
            for d in reply.get("sessions", []):
                if d["kind"] != self.kind or d["state"] not in ("waiting", "active"):
                    continue
                s = self.state.setdefault(d["id"], {"ack": 0, "seq": 0, "buffer": bytearray(), "out": bytearray()})
                for p in d.get("packets") or []:
                    if p["seq"] <= s["ack"]:
                        continue
                    s["buffer"] += base64.b64decode(p["data"])
                    s["ack"] = p["seq"]
                while len(s["buffer"]) >= 8:
                    hlen, dlen = struct.unpack(">II", bytes(s["buffer"][:8]))
                    if len(s["buffer"]) < 8 + hlen + dlen:
                        break
                    header = json.loads(bytes(s["buffer"][8:8 + hlen]))
                    del s["buffer"][:8 + hlen + dlen]
                    reply_header, payload = self.answer(header)
                    reply_header["id"] = header.get("id")
                    s["out"] += frame(reply_header, payload)
            time.sleep(0.02)


class TestEventViewerTab(FleetTest):
    def setUp(self):
        super().setUp()
        self.agent = Agent(CURRENT, "192.168.43.70")
        self.agent.enroll()
        self.dev_id = device(self.agent.uid)["id"]

    def page(self, browser=None, dev_id=None):
        return (browser or self.admin).c.get(f"/fleet/{dev_id or self.dev_id}").get_data(as_text=True)

    def open(self, browser=None, dev_id=None, page="/"):
        return (browser or self.admin).post(f"/fleet/{dev_id or self.dev_id}/session", {"kind": "events"}, page=page)

    def test_a_windows_device_gets_the_tab_and_a_json_session(self):
        page = self.page()
        self.assertIn('data-tab="evenements"', page)
        self.assertIn('id="event-viewer"', page)
        self.assertIn("events.js", page)
        self.assertIn("relay-session.js?v=", page)            # transport versionné, jamais un ancien en cache
        self.assertIn("Observateur d'événements", __import__("html").unescape(page))
        response = self.open()
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["io"], f"/fleet/session/{body['sid']}/io")
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT kind FROM remote_sessions WHERE id=?", (body["sid"],)).fetchone()[0], "events")

    def test_only_recent_windows_agents_and_only_with_the_right(self):
        old = Agent(dict(WINDOWS, agent_version="2.216.1", hostname="vieux"), "192.168.43.71")
        old.enroll()
        old_id = device(old.uid)["id"]
        self.assertNotIn('data-tab="evenements"', self.page(dev_id=old_id))
        self.assertEqual(self.open(dev_id=old_id).status_code, 409)
        linux = Agent(dict(LINUX, agent_version=config.VERSION), "192.168.43.72")
        linux.enroll()
        linux_id = device(linux.uid)["id"]
        self.assertNotIn('data-tab="evenements"', self.page(dev_id=linux_id))
        self.assertEqual(self.open(dev_id=linux_id).status_code, 400)        # journaux Windows seulement
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)
        viewer = test_permissions.TestPermissions.browser(
            self, "noevents", test_permissions.TestPermissions.profile(self, "noevents", {"fleet.view"}))
        self.assertNotIn('data-tab="evenements"', self.page(viewer))
        self.assertEqual(self.open(viewer, page="/account").status_code, 403)

    def test_the_right_and_who_has_it_by_default(self):
        self.assertTrue(permissions.PERMISSIONS["remote.events"]["sensitive"])
        self.assertEqual(permissions.PERMISSIONS["remote.events"]["requires"], ("fleet.view",))
        for role in ("operator", "auditor"):                 # diagnostic des mises à jour, consultation
            self.assertIn("remote.events", permissions.DEFAULTS[role][2])
        self.assertNotIn("remote.events", permissions.DEFAULTS["viewer"][2])
        self.assertNotIn("events", __import__("loco.reservations", fromlist=["PROTECTED"]).PROTECTED)   # lecture seule

    def test_known_logs_are_labelled(self):
        self.assertEqual(str(fleet.EVENT_LOGS["System"]), "Système")
        self.assertIn("Microsoft-Windows-WindowsUpdateClient/Operational", fleet.EVENT_LOGS)
        self.assertIn("Microsoft-Windows-WindowsUpdateClient/Operational", self.page())   # libellés passés au script


class TestReadEventLog(McpTest):
    def setUp(self):
        super().setUp()
        with transaction() as conn:
            conn.execute("DELETE FROM remote_sessions")
        mcp_remote._STATE.clear()
        self.agent = Agent(CURRENT, "192.168.43.73")
        self.agent.enroll()
        self.loop = WindowsEventsAgent(self.agent)
        self.loop.start()
        self.addCleanup(self.loop.join, 5)
        self.addCleanup(self.loop.stopping.set)
        token, _ = create(self.admin, "Journaux", ["read_event_log"])
        self.client = Client(token)

    def test_logs_then_events_then_one_event_in_full(self):
        logs = self.client.data("read_event_log", device="thomas2")["logs"]
        self.assertEqual([l["name"] for l in logs], ["System", "Security"])
        page = self.client.data("read_event_log", device="thomas2", log="System", max=1)
        self.assertEqual(self.loop.queries[-1]["levels"], [1, 2, 3])         # critique, erreur, avertissement par défaut
        self.assertEqual(self.loop.queries[-1]["hours"], 24)
        self.assertEqual([e["id"] for e in page["events"]], [7031])
        self.assertEqual(page["events"][0]["level"], "error")
        self.assertRegex(page["events"][0]["time"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertTrue(page["more"])
        following = self.client.data("read_event_log", device="thomas2", log="System", before=page["next"], levels=["warning"])
        self.assertEqual(self.loop.queries[-1]["before"], 9003)
        self.assertEqual([e["id"] for e in following["events"]], [20])
        full = self.client.data("read_event_log", device="thomas2", log="System", record=9003)
        self.assertEqual((full["message"], full["user"]), ("Message complet.", "SYSTEM"))

    def test_the_rest_api_reads_the_same_events(self):
        token, _ = create(self.admin, "Journaux REST", ["read_event_log"])
        response = __import__("test_portal").loco.app.test_client().get(
            "/api/v1/devices/thomas2/events?log=System&levels=error&levels=warning&hours=48", headers={"Authorization": "Bearer " + token})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual([e["id"] for e in response.get_json()["events"]], [7031, 20])
        self.assertEqual(self.loop.queries[-1]["levels"], [2, 3])
        self.assertEqual(self.loop.queries[-1]["hours"], 48)

    def test_a_linux_device_is_told_where_its_logs_are(self):
        linux = Agent(dict(LINUX, agent_version=config.VERSION), "192.168.43.74")
        linux.enroll()
        result = self.client.call("read_event_log", device=LINUX["hostname"])
        self.assertTrue(result["isError"])
        self.assertIn("journalctl", result["content"][0]["text"])

    def test_the_tool_needs_the_right(self):
        from loco import mcp
        tool = mcp.TOOLS["read_event_log"]
        self.assertEqual(tool["needs"], ("fleet.view", "remote.events"))
        self.assertTrue(mcp.definition(tool)["annotations"]["readOnlyHint"])


class TestAgentSource(unittest.TestCase):
    """Garde-fous du code de l'agent Windows (compilé sous Windows, pas ici)."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "windows", "client", "RemoteEvents.cs"), encoding="utf-8") as f:
            cls.src = f.read()

    def test_read_only_and_no_xpath_injection(self):
        for forbidden in ("ClearLog", "EventLog.Delete", "WriteEntry", "SaveLogFile"):
            self.assertNotIn(forbidden, self.src)
        self.assertIn('static readonly Regex SourceRe = new Regex(@"^[\\w .\\-/()]{1,200}$");', self.src)
        self.assertIn("if (!SourceRe.IsMatch(source))", self.src)
        self.assertIn("!Known().Contains(name)", self.src)                   # journal : seulement un journal du poste
        self.assertIn("level < 1 || level > 5", self.src)

    def test_replies_are_bounded(self):
        for bound in ("const int PageMax = 200;", "const int ReplyBudget = 900 * 1024;", "const int ScanMax = 20000;",
                      "const double TimeBudget = 8.0;", "const int DetailMax = 32 * 1024;"):
            self.assertIn(bound, self.src)
        self.assertIn("ReverseDirection = true", self.src)                   # du plus récent au plus ancien

    def test_the_agent_serves_the_events_session(self):
        with open(os.path.join(ROOT, "windows", "client", "RemoteControl.cs"), encoding="utf-8") as f:
            control = f.read()
        self.assertIn('else if (kind == "events") { events = new EventRelay();', control)
        with open(os.path.join(ROOT, "windows", "client", "build.sh"), encoding="utf-8") as f:
            self.assertIn('"$HERE/RemoteEvents.cs"', f.read())
        self.assertEqual(fleet.EVENTS_AGENT, (2, 217))


if __name__ == "__main__":
    unittest.main()
