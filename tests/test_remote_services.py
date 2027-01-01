"""Services des postes Windows : onglet de la fiche (version, système, droit), contrôle par le serveur de chaque demande du
navigateur (droit de gérer, réservation, journal, réécriture), outils MCP et REST face à un agent simulé (mêmes trames
que l'agent C#), compte et récupération (droits supplémentaires, mot de passe jamais journalisé), et garde-fous du code de l'agent (services protégés, requête WMI, dépendants)."""

import base64
import json
import os
import struct
import unittest

import test_permissions
from test_fleet import Agent, FleetTest, LINUX, WINDOWS, device
from test_mcp import Client, McpTest, create
from test_remote_events import WindowsEventsAgent, frame
from loco import config, fleet, mcp_remote, permissions, winservices
from loco.db import transaction

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CURRENT = dict(WINDOWS, agent_version=config.VERSION, hostname="thomas2")
SPOOLER = {"name": "Spooler", "display": "Spouleur d'impression", "description": "Gère les impressions.", "state": "running",
           "startup": "auto", "trigger": False, "account": "LocalSystem", "protected": False}
FAX = {"name": "Fax", "display": "Télécopie", "description": "", "state": "stopped", "startup": "manual", "trigger": False,
       "account": "NT AUTHORITY\\NetworkService", "protected": False}


def packet(*headers):
    return base64.b64encode(b"".join(frame(h) for h in headers)).decode()


def journal(prefix="parc.service."):
    with transaction() as conn:
        return [(r["action"], r["detail"]) for r in conn.execute(
            "SELECT action, detail FROM audit WHERE action LIKE ? ORDER BY id", (prefix + "%",))]


class ServicesAgent(WindowsEventsAgent):
    """Ce que fait l'agent Windows (RemoteServices.cs) : list, detail, control, startup."""
    kind = "services"

    def answer(self, header):
        self.queries.append(header)
        op, name = header.get("op"), header.get("service")
        if op == "list":
            return {"ok": True, "count": 2, "partial": False}, json.dumps([SPOOLER, FAX]).encode()
        if name == "RpcSs":
            return {"ok": False, "error": "service protégé"}, b""
        one = dict(SPOOLER)
        if op == "detail":
            one.update(path="C:\\Windows\\System32\\spoolsv.exe", pid=1234, exit_code=0, dependents=[],
                       depends_on=[{"name": "RPCSS", "display": "RPC", "running": True}])
        elif op == "control":
            one["state"] = "stopped" if header["action"] == "stop" else "running"
        elif op == "startup":
            one["startup"] = header["mode"]
        return {"ok": True}, json.dumps(one).encode()


class ServicesTest(FleetTest):
    def setUp(self):
        super().setUp()
        with transaction() as conn:
            conn.execute("DELETE FROM remote_sessions")
            conn.execute("DELETE FROM audit WHERE action LIKE 'parc.service.%'")
        self.agent = Agent(CURRENT, "192.168.43.80")
        self.agent.enroll()
        self.dev_id = device(self.agent.uid)["id"]
        self.addCleanup(test_permissions.TestPermissions.cleanup_accounts, self)

    def account(self, name, grants):
        return test_permissions.TestPermissions.browser(self, name, test_permissions.TestPermissions.profile(self, name, grants))

    def page(self, browser=None, dev_id=None):
        return (browser or self.admin).c.get(f"/fleet/{dev_id or self.dev_id}").get_data(as_text=True)

    def open(self, browser=None, dev_id=None, page="/"):
        return (browser or self.admin).post(f"/fleet/{dev_id or self.dev_id}/session", {"kind": "services"}, page=page)

    def send(self, info, seq, data, browser=None, page="/"):
        return (browser or self.admin).post(info["io"], {"seq": str(seq), "ack": "0", "data": data}, page=page)

    def queued(self, info):
        with transaction() as conn:
            data = b"".join(r[0] for r in conn.execute(
                "SELECT data FROM remote_packets WHERE session_id=? AND direction='in' ORDER BY seq", (info["sid"],)))
        return winservices.frames(data)


class TestServicesTab(ServicesTest):
    def test_a_windows_device_gets_the_tab_and_a_json_session(self):
        page = self.page()
        for expected in ('data-tab="services"', 'id="service-manager"', 'data-manage="1"', "services.js?v="):
            self.assertIn(expected, page)
        body = self.open().get_json()
        self.assertEqual(body["io"], f"/fleet/session/{body['sid']}/io")
        self.assertEqual((body["manage"], body["reserved_by"]), (True, ""))
        self.assertEqual(body["recovery"], ["none", "restart", "run", "reboot"])

    def test_only_recent_windows_agents_and_only_with_the_right(self):
        old = Agent(dict(WINDOWS, agent_version="2.235.0", hostname="vieux"), "192.168.43.81")
        old.enroll()
        old_id = device(old.uid)["id"]
        self.assertNotIn('data-tab="services"', self.page(dev_id=old_id))
        self.assertEqual(self.open(dev_id=old_id).status_code, 409)
        linux = Agent(dict(LINUX, agent_version=config.VERSION), "192.168.43.82")
        linux.enroll()
        linux_id = device(linux.uid)["id"]
        self.assertNotIn('data-tab="services"', self.page(dev_id=linux_id))
        self.assertEqual(self.open(dev_id=linux_id).status_code, 400)
        viewer = self.account("noservices", {"fleet.view", "remote.events"})
        self.assertNotIn('data-tab="services"', self.page(viewer))
        self.assertEqual(self.open(viewer, page="/account").status_code, 403)

    def test_the_rights_and_who_has_them_by_default(self):
        for right in ("remote.services", "remote.services_manage"):
            self.assertTrue(permissions.PERMISSIONS[right]["sensitive"])
        self.assertEqual(permissions.PERMISSIONS["remote.services_manage"]["requires"], ("fleet.view", "remote.services"))
        for role in ("operator", "auditor"):
            self.assertIn("remote.services", permissions.DEFAULTS[role][2])
            self.assertNotIn("remote.services_manage", permissions.DEFAULTS[role][2])
        self.assertNotIn("remote.services", permissions.DEFAULTS["viewer"][2])


class TestServerChecksEveryRequest(ServicesTest):
    def test_an_action_is_logged_once_and_rewritten(self):
        info = self.open().get_json()
        stop = packet({"id": 1, "op": "control", "service": "Spooler", "action": "stop", "dependents": True, "intrus": "x"})
        self.assertEqual(self.send(info, 1, stop).status_code, 200)
        self.assertEqual(self.send(info, 1, stop).status_code, 200)             # réponse perdue : le navigateur redit la même
        self.assertEqual(self.queued(info), [{"id": 1, "op": "control", "service": "Spooler", "action": "stop", "dependents": True}])
        self.send(info, 2, packet({"id": 2, "op": "startup", "service": "Spooler", "mode": "delayed"}, {"id": 3, "op": "list"}))
        self.assertEqual(journal(), [
            ("parc.service.action", "thomas2 : arrêter Spooler et les services qui en dépendent"),
            ("parc.service.demarrage", "thomas2 : Spooler en automatique (début différé)")])

    def test_start_arguments_pause_and_resume(self):
        info = self.open().get_json()
        self.send(info, 1, packet({"id": 1, "op": "control", "service": "Spooler", "action": "start", "args": ["-v", "deux mots"]},
                                  {"id": 2, "op": "control", "service": "Spooler", "action": "pause"},
                                  {"id": 3, "op": "control", "service": "Spooler", "action": "resume"}))
        self.assertEqual(self.queued(info)[0]["args"], ["-v", "deux mots"])
        self.assertEqual([d for _, d in journal()], ["thomas2 : démarrer Spooler avec -v deux mots", "thomas2 : suspendre Spooler", "thomas2 : reprendre Spooler"])
        for args in (["a"] * 33, ["x\n"], [1], "a", ["x" * 501]):
            self.assertEqual(self.send(info, 2, packet({"id": 4, "op": "control", "service": "Spooler", "action": "start", "args": args})).status_code, 400, args)
        self.assertEqual(self.send(info, 2, packet({"id": 4, "op": "control", "service": "Spooler", "action": "stop", "args": ["a"]})).status_code, 400)

    def test_the_account_is_logged_but_never_its_password(self):
        info = self.open().get_json()
        demand = {"id": 1, "op": "logon", "service": "Spooler", "account": "SOCIETE\\svc-impression", "password": "S3cret!é", "interact": False}
        self.assertEqual(self.send(info, 1, packet(dict(demand, intrus="x"))).status_code, 200)
        self.assertEqual(self.queued(info), [demand])
        self.assertEqual(journal(), [("parc.service.compte", "thomas2 : Spooler : SOCIETE\\svc-impression")])
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit WHERE detail LIKE '%S3cret%'").fetchone()[0], 0)
        for change in ({"account": ""}, {"account": "a\nb"}, {"account": 'a"b'}, {"password": None}, {"password": "x" * 257}, {"password": "a\x00b"}):
            self.assertEqual(self.send(info, 2, packet({**demand, **change})).status_code, 400, change)

    RECOVERY = {"id": 1, "op": "recovery", "service": "Spooler", "actions": ["restart", "restart", "none"], "reset": 86400, "restart_delay": 60,
                "reboot_delay": 60, "command": "", "message": "", "on_error": True}

    def test_recovery_is_checked_and_logged(self):
        info = self.open().get_json()
        self.assertEqual(self.send(info, 1, packet(self.RECOVERY)).status_code, 200)
        self.assertEqual(self.queued(info), [self.RECOVERY])
        self.send(info, 2, packet({**self.RECOVERY, "actions": ["run", "none", "none"], "command": "C:\\x.exe /fail=%1%"}))
        self.assertEqual(journal(), [
            ("parc.service.recuperation", "thomas2 : Spooler : redémarrer le service, puis redémarrer le service, puis ne rien faire"),
            ("parc.service.recuperation", "thomas2 : Spooler : lancer un programme, puis ne rien faire, puis ne rien faire (C:\\x.exe /fail=%1%)")])
        for change in ({"actions": ["restart"]}, {"actions": ["format"] * 3}, {"actions": [["run"]] * 3}, {"reset": -2}, {"reset": True}, {"restart_delay": 86401},
                       {"reboot_delay": "60"}, {"command": "a\nb"}, {"message": "x" * 1001}):
            self.assertEqual(self.send(info, 3, packet({**self.RECOVERY, **change})).status_code, 400, change)

    def test_a_program_needs_the_terminal_and_a_reboot_the_right_to_reboot(self):
        manager = self.account("gestion", {"fleet.view", "remote.services", "remote.services_manage"})
        info = self.open(manager, page="/account").get_json()
        self.assertEqual((info["manage"], info["recovery"]), (True, ["none", "restart"]))
        self.assertEqual(self.send(info, 1, packet(self.RECOVERY), manager, "/account").status_code, 200)
        for action in ("run", "reboot"):
            demand = {**self.RECOVERY, "actions": ["none", "none", action], "command": "cmd.exe"}
            self.assertEqual(self.send(info, 2, packet(demand), manager, "/account").status_code, 403, action)
        self.assertEqual(len(journal()), 1)

    def test_reading_only_never_changes_anything(self):
        reader = self.account("lecteur", {"fleet.view", "remote.services"})
        self.assertIn('data-manage="0"', self.page(reader))
        info = self.open(reader, page="/account").get_json()
        self.assertFalse(info["manage"])
        self.assertEqual(self.send(info, 1, packet({"id": 1, "op": "list"}, {"id": 2, "op": "detail", "service": "Spooler"}), reader, "/account").status_code, 200)
        for header in ({"op": "control", "service": "Spooler", "action": "stop"}, {"op": "startup", "service": "Spooler", "mode": "disabled"},
                       {"op": "logon", "service": "Spooler", "account": "LocalSystem", "password": ""}, self.RECOVERY):
            self.assertEqual(self.send(info, 2, packet({"id": 3, **header}), reader, "/account").status_code, 403)
        self.assertEqual([h["op"] for h in self.queued(info)], ["list", "detail"])
        self.assertEqual(journal(), [])

    def test_anything_unexpected_is_refused(self):
        info = self.open().get_json()
        whole = frame({"id": 1, "op": "control", "service": "Spooler", "action": "stop"})
        raw = b'{"id": 1, "op": "control", "op": "list"}'
        self.assertEqual(self.send(info, 1, base64.b64encode(struct.pack(">II", len(raw), 0) + raw).decode()).status_code, 200)
        self.assertEqual(self.queued(info), [{"id": 1, "op": "list"}])          # clé en double : ce qui a été lu est ce qui part
        bad = [base64.b64encode(whole[:-3]).decode(), base64.b64encode(whole[:5]).decode(), "pas du base64",
               base64.b64encode(frame({"id": 1, "op": "list"}, b"donnees")).decode(),
               packet({"id": 1, "op": "delete", "service": "Spooler"}), packet({"id": 1, "op": "control", "service": "Spooler", "action": "delete"}),
               packet({"id": 1, "op": "control", "service": "x' OR Name='y", "action": "stop"}),
               packet({"id": 1, "op": "startup", "service": "Spooler", "mode": "boot"}), packet({"id": 1, "op": "detail"}),
               packet({"id": 1, "op": "control", "service": "Spooler", "action": ["stop"]}), packet({"id": {}, "op": "list"})]
        for data in bad:
            self.assertEqual(self.send(info, 2, data).status_code, 400, data)
        self.assertEqual(journal(), [])

    def test_a_device_reserved_by_someone_else_is_read_only(self):
        self.assertEqual(self.admin.post(f"/fleet/{self.dev_id}/reservation", {"password": "un-mot-de-passe-long", "confirm": "un-mot-de-passe-long"}).status_code // 100 in (2, 3), True)
        with transaction() as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM device_reservations WHERE device_id=?", (self.dev_id,)).fetchone())
        other = self.account("autre", {"fleet.view", "remote.services", "remote.services_manage"})
        info = self.open(other, page="/account").get_json()
        self.assertEqual((info["manage"], bool(info["reserved_by"])), (False, True))
        self.assertEqual(self.send(info, 1, packet({"id": 1, "op": "list"}), other, "/account").status_code, 200)
        self.assertEqual(self.send(info, 2, packet({"id": 2, "op": "control", "service": "Spooler", "action": "stop"}), other, "/account").status_code, 403)
        self.assertEqual(journal(), [])


class TestServiceTools(McpTest):
    def setUp(self):
        super().setUp()
        with transaction() as conn:
            conn.execute("DELETE FROM remote_sessions")
            conn.execute("DELETE FROM audit WHERE action LIKE 'parc.service.%'")
        mcp_remote._STATE.clear()
        self.agent = Agent(CURRENT, "192.168.43.83")
        self.agent.enroll()
        self.loop = ServicesAgent(self.agent)
        self.loop.start()
        self.addCleanup(self.loop.join, 5)
        self.addCleanup(self.loop.stopping.set)
        self.token, _ = create(self.admin, "Services", ["list_services", "manage_service"])
        self.client = Client(self.token)

    def test_list_filter_and_detail(self):
        self.assertEqual([s["name"] for s in self.client.data("list_services", device="thomas2")["services"]], ["Spooler", "Fax"])
        self.assertEqual([s["name"] for s in self.client.data("list_services", device="thomas2", state="stopped")["services"]], ["Fax"])
        self.assertEqual([s["name"] for s in self.client.data("list_services", device="thomas2", text="IMPRESSION")["services"]], ["Spooler"])
        self.assertEqual(self.client.data("list_services", device="thomas2", service="Spooler")["pid"], 1234)
        self.assertEqual(journal(), [])                       # lire ne laisse que l'ouverture de session

    def test_manage_is_logged_with_the_key_name(self):
        self.assertEqual(self.client.data("manage_service", device="thomas2", service="Spooler", action="pause")["name"], "Spooler")
        with transaction() as conn:
            conn.execute("DELETE FROM audit WHERE action LIKE 'parc.service.%'")
        self.assertEqual(self.client.data("manage_service", device="thomas2", service="Spooler", action="stop")["state"], "stopped")
        self.assertEqual({k: self.loop.queries[-1][k] for k in ("op", "action", "dependents")}, {"op": "control", "action": "stop", "dependents": False})
        self.assertEqual(self.client.data("manage_service", device="thomas2", service="Spooler", action="set_startup", startup="disabled")["startup"], "disabled")
        self.assertTrue(self.client.call("manage_service", device="thomas2", service="RpcSs", action="stop")["isError"])
        self.assertTrue(self.client.call("manage_service", device="thomas2", service="Spooler", action="set_startup")["isError"])
        self.assertTrue(self.client.call("manage_service", device="thomas2", service="a'b", action="stop")["isError"])
        lines = journal()
        self.assertEqual([a for a, _ in lines], ["parc.service.action", "parc.service.demarrage", "parc.service.action"])
        self.assertIn("MCP « Services »", lines[0][1])

    def test_the_rest_api_does_the_same(self):
        http = __import__("test_portal").loco.app.test_client()
        auth = {"Authorization": "Bearer " + self.token}
        response = http.get("/api/v1/devices/thomas2/services?state=running", headers=auth)
        self.assertEqual([s["name"] for s in response.get_json()["services"]], ["Spooler"])
        response = http.post("/api/v1/devices/thomas2/services", headers=auth, json={"service": "Spooler", "action": "restart", "stop_dependents": True})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertTrue(self.loop.queries[-1]["dependents"])

    def test_rights_and_other_systems(self):
        from loco import mcp
        self.assertEqual(mcp.TOOLS["list_services"]["needs"], ("fleet.view", "remote.services"))
        self.assertEqual(mcp.TOOLS["manage_service"]["needs"], ("fleet.view", "remote.services", "remote.services_manage"))
        self.assertFalse(mcp.definition(mcp.TOOLS["manage_service"])["annotations"]["readOnlyHint"])
        Agent(dict(LINUX, agent_version=config.VERSION), "192.168.43.84").enroll()
        self.assertIn("systemctl", self.client.call("list_services", device=LINUX["hostname"])["content"][0]["text"])


class TestAgentSource(unittest.TestCase):
    """Garde-fous du code de l'agent Windows (compilé sous Windows, pas ici)."""

    @classmethod
    def setUpClass(cls):
        def read(name):
            with open(os.path.join(ROOT, "windows", "client", name), encoding="utf-8") as f:
                return f.read()
        cls.src, cls.control, cls.build = read("RemoteServices.cs"), read("RemoteControl.cs"), read("build.sh")

    def test_what_keeps_the_device_reachable_is_protected(self):
        protected = self.src.split("Protected = new HashSet", 1)[1].split("};", 1)[0]
        for name in ("loco-client", "RpcSs", "DcomLaunch", "LSM", "SamSs", "Winmgmt", "BFE", "nsi", "Dhcp", "Dnscache", "WlanSvc", "NTDS"):
            self.assertIn(f'"{name}"', protected)
        self.assertIn("StringComparer.OrdinalIgnoreCase", self.src)
        self.assertIn("foreach (string other in running) Allowed(other);", self.src)     # dépendants protégés : rien n'est arrêté
        self.assertLess(self.src.index("foreach (string other in running) Allowed(other);"), self.src.index("Stop(dependent, watch);"))

    def test_names_cannot_leave_the_wmi_query(self):
        self.assertIn('NameRe = new Regex(@"^[^/\\\\\'""\\x00-\\x1f]{1,256}$")', self.src)
        self.assertIn("if (!NameRe.IsMatch(name))", self.src)

    def test_no_service_is_created_or_deleted(self):
        for forbidden in ("CreateService", "DeleteService", "Process.Start"):
            self.assertNotIn(forbidden, self.src)

    def test_every_change_goes_through_the_protected_list(self):
        for start in ("byte[] Startup(", "byte[] Logon(", "byte[] Recovery("):
            body = self.src.split(start, 1)[1].split("\n        }\n", 1)[0]
            self.assertLess(body.index("Allowed(name);"), body.index("ChangeServiceConfig"), start)
        control = self.src.split("byte[] Control(", 1)[1].split("\n        }\n", 1)[0]
        self.assertLess(control.index("Allowed(name);"), control.index("service.Pause();"))

    def test_the_agent_serves_the_session(self):
        self.assertIn('else if (kind == "services") { services = new ServiceRelay();', self.control)
        self.assertIn("services.Dispose();", self.control)
        self.assertIn('"$HERE/RemoteServices.cs"', self.build)
        self.assertEqual(fleet.SERVICES_AGENT, (2, 236))


if __name__ == "__main__":
    unittest.main()
