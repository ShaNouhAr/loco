"""Mode code (« Code Mode ») : un script court enchaîne les outils de loco en un seul appel.

Deux moitiés : l'interpréteur (codemode.py), qui doit refuser tout ce qui n'est pas écrit chez lui — Python lui-même
n'est jamais atteignable —, et son branchement sur le serveur MCP et l'API REST, où chaque appel « loco.x() » passe par
la même vérification qu'un appel direct (outil coché, droits du compte, parc, journal)."""
import json
import unittest

from test_mcp import Client, McpTest, create
from loco import codemode, mcp
from loco.db import transaction


def run(code, functions=None, timeout=10):
    return codemode.run(code, functions or {}, timeout)


def error(code, functions=None, timeout=10):
    try:
        codemode.run(code, functions or {}, timeout)
    except codemode.ScriptError as e:
        return e
    raise AssertionError(f"pas d'erreur pour : {code!r}")


class TestLanguage(unittest.TestCase):
    def test_what_an_orchestration_script_needs(self):
        out = run("""
def score(d):
    return {'red': 2, 'orange': 1}.get(d['color'], 0)
devices = [{'name': 'a', 'color': 'red'}, {'name': 'b', 'color': 'green'}, {'name': 'c', 'color': 'orange'}]
late = sorted([d for d in devices if score(d)], key=score, reverse=True)
first, *others = [d['name'] for d in late]
counts = {}
for d in devices:
    counts[d['color']] = counts.get(d['color'], 0) + 1
print(f"{len(late)} postes", "en retard", sep=" ")
result = {'first': first, 'others': others, 'counts': counts, 'pct': f"{2 / 3:.0%}", 'msg': '%d sur %d' % (2, 3),
          'any': any(score(d) == 2 for d in devices), 'total': sum(score(d) for d in devices), 'set': {1, 2},
          'tuple': (1, 'x'), 'kinds': [isinstance(1, int), isinstance('x', (int, str)), type([]) == list]}
""")
        self.assertEqual(out["result"], {"first": "a", "others": ["c"], "counts": {"red": 1, "green": 1, "orange": 1},
                                         "pct": "67%", "msg": "2 sur 3", "any": True, "total": 3, "set": [1, 2],
                                         "tuple": [1, "x"], "kinds": [True, True, True]})
        self.assertEqual(out["output"], "2 postes en retard\n")

    def test_control_flow_and_functions(self):
        out = run("""
def fact(n, acc=1):
    while n > 1:
        acc *= n
        n -= 1
    return acc
def tally(*items, sep='-', **extra):
    return sep.join(str(i) for i in items) + str(sorted(extra))
found = None
for i in range(10):
    if i == 2:
        continue
    if i * i > 20:
        found = i
        break
else:
    found = -1
try:
    {}['nope']
except KeyError as e:
    missing = e
finally:
    cleaned = True
return [fact(6), tally(1, 2, 3, sep='+', z=1, a=2), found, missing, cleaned, (lambda x: x * 2)(21),
        [x for row in [[1, 2], [3]] for x in row if x != 2], {k: v for k, v in zip('ab', [1, 2])}, (n := 5) + n]
""")
        self.assertEqual(out["result"], [720, "1+2+3['a', 'z']", 5, "nope", True, 42, [1, 3], {"a": 1, "b": 2}, 10])

    def test_errors_tell_the_line_and_the_kind(self):
        e = error("x = 1\ny = x / 0")
        self.assertEqual((e.kind, e.line), ("ZeroDivisionError", 2))
        self.assertIn("line 2: ZeroDivisionError", e.text())
        self.assertEqual(error("raise ValueError('mauvais', 3)").message, "mauvais 3")
        self.assertEqual(error("assert 1 == 2, 'faux'").kind, "AssertionError")
        self.assertEqual(error("undefined_name").kind, "NameError")
        self.assertEqual(error("def f(a): pass\nf(1, 2)").kind, "TypeError")
        self.assertEqual(error("x = (").kind, "SyntaxError")
        self.assertEqual(error("try:\n    1/0\nexcept ZeroDivisionError:\n    raise").kind, "ZeroDivisionError")

    def test_loco_calls_and_their_failures(self):
        seen = []

        def update(args, kwargs):
            seen.append(kwargs)
            if kwargs["device"] == "réservé":
                raise codemode.ScriptError("LocoError", "Device réservé is reserved by another account.")
            return {"queued": True}
        out = run("""
failed = []
for name in ['a', 'réservé', 'b']:
    try:
        loco.update_device(device=name)
    except LocoError as e:
        failed.append(e)
result = failed
""", {"update_device": update})
        self.assertEqual(out["result"], ["Device réservé is reserved by another account."])
        self.assertEqual((out["calls"], [k["device"] for k in seen]), (3, ["a", "réservé", "b"]))
        self.assertEqual(error("loco.reboot_device(device='a')", {"update_device": update}).kind, "AttributeError")


class TestNothingOfPythonIsReachable(unittest.TestCase):
    """Chaque ligne est une tentative réelle d'atteindre Python, un fichier ou de saturer le serveur : toutes refusées."""

    ESCAPES = ("().__class__", "''.__class__.__mro__", "(lambda: 0).__globals__", "getattr(1, 'real')", "__import__('os')",
               "import os", "from os import system", "open('/etc/passwd')", "eval('1')", "exec('1')", "globals()",
               "vars()", "type(1).__subclasses__()", "f'{1 .__class__}'", "x = [1]; x.__len__()", "'{0.__class__}'.format(1)",
               "str.format", "loco.members", "loco.__class__", "class A: pass", "with open('x') as f: pass",
               "global x", "async def f(): pass", "b'bytes'", "[].append.__self__", "sorted.__call__", "print.__class__")
    FLOODS = ("'%999999999d' % 1", "'a' * 10**9", "[0] * 10**9", "10 ** 10 ** 10", "1 << 10**9",
              "''.join(['a' * 1000000] * 1000)", "f'{1:>999999999}'", "('a' * 1000000).replace('a', 'bb')",
              "'x'.center(10**9)", "sorted(range(10**9))", "list(range(10**9))", "sum(range(10**9))",
              "x = []\nwhile True: x.extend(range(100000))", "'%s' % ([('a' * 1000000)] * 100000,)",
              "{}[('a' * 1000000,) * 100000]", "print(*(['a' * 1000000] * 100000))", "str(['a' * 1000000] * 10)",
              "a = []\nfor i in range(10000): a = [a]\nresult = a")

    def test_python_internals_files_and_modules_do_not_exist(self):
        for code in self.ESCAPES:
            with self.subTest(code):
                e = error(code)
                self.assertIn(e.kind, ("AttributeError", "NameError", "SyntaxError"), e.text())

    def test_the_server_cannot_be_flooded(self):
        for code in self.FLOODS:
            with self.subTest(code):
                e = error(code)
                self.assertIn(e.kind, ("MemoryError", "OverflowError", "ValueError", "LimitError", "RecursionError", "KeyError"), e.text())

    def test_limits_are_not_catchable_and_time_is_bounded(self):
        e = error("try:\n    while True: pass\nexcept Exception:\n    result = 'attrapé'")
        self.assertIsInstance(e, codemode.LimitError)
        self.assertEqual(error("def f(): return f()\nf()").kind, "RecursionError")
        clock = [0.0]
        interpreter = codemode.Interpreter({}, 5, clock=lambda: clock[0])
        clock[0] = 6.0
        with self.assertRaises(codemode.LimitError):
            interpreter.run("for i in range(100000): pass")
        calls = {"ping": lambda a, k: {"ok": True}}
        self.assertEqual(error(f"for i in range({codemode.MAX_CALLS + 1}): loco.ping()", calls).kind, "LimitError")
        slept = []
        out = codemode.run("loco.sleep(2)\nresult = 1", {}, 10, sleep=slept.append)
        self.assertEqual((out["result"], slept), (1, [2]))
        self.assertEqual(error("loco.sleep(30)", timeout=10).kind, "TimeoutError")


class TestCodeModeOverMcp(McpTest):
    TOOLS = ["execute_code", "code_api", "list_devices", "get_device", "update_device"]

    def test_the_client_only_sees_the_code_tools_and_scripts_use_the_ticked_ones(self):
        self.agents()
        token, _ = create(self.admin, "Code", self.TOOLS)
        client = Client(token)
        self.assertEqual(sorted(client.names()), ["code_api", "execute_code"])
        out = client.data("execute_code", code="""
late = [d['hostname'] for d in loco.list_devices()['devices'] if d['system_updates'] > 0]
for name in late:
    loco.update_device(device=name)
result = sorted(late)
""")
        self.assertEqual((out["result"], out["calls"]), (["pc-compta", "srv-web"], 3))
        with transaction() as conn:
            commands = conn.execute("SELECT action, created_by FROM device_commands ORDER BY id").fetchall()
            events = conn.execute("SELECT action, detail FROM audit WHERE detail LIKE '%MCP « Code »%' ORDER BY id").fetchall()
        self.assertEqual([(c["action"], c["created_by"]) for c in commands], [("update", "admin"), ("update", "admin")])
        self.assertEqual([e["action"] for e in events][-1], "mcp.code")
        self.assertIn("3 appels de loco", events[-1]["detail"])
        # Les autres outils restent appelables directement (un client qui garde son ancienne liste).
        self.assertEqual(len(client.data("list_devices")["devices"]), 2)

    def test_a_tool_not_ticked_or_beyond_the_profile_does_not_exist_in_scripts(self):
        self.agents()
        browser = self.operator()                         # marie : inventaire et mises à jour, pas de redémarrage
        token, _ = create(browser, "Marie", ["execute_code", "list_devices", "update_device"])
        client = Client(token)
        result = client.call("execute_code", code="loco.reboot_device(device='srv-web')")   # non coché
        self.assertTrue(result["isError"])
        self.assertIn("loco has no function 'reboot_device'", result["content"][0]["text"])
        # Coché, puis retiré au profil de marie : il disparaît des scripts au prochain appel, comme des outils directs.
        with transaction() as conn:
            row = conn.execute("SELECT permissions FROM access_roles WHERE id='ia'").fetchone()
            kept = [p for p in json.loads(row[0]) if p != "fleet.update"]
            conn.execute("UPDATE access_roles SET permissions=? WHERE id='ia'", (json.dumps(kept),))
        result = client.call("execute_code", code="loco.update_device(device='srv-web')")
        self.assertIn("loco has no function 'update_device'", result["content"][0]["text"])
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM device_commands").fetchone()[0], 0)

    def test_arguments_are_validated_like_a_direct_call_and_errors_are_explained(self):
        self.agents()
        token, _ = create(self.admin, "Code", self.TOOLS)
        client = Client(token)
        out = client.data("execute_code", code="""
try:
    loco.get_device(device='inconnu')
except LocoError as e:
    result = e
""")
        self.assertIn("inconnu", out["result"])
        bad = client.call("execute_code", code="print('avant')\nloco.update_device(device=['a', 'b'])")
        text = bad["content"][0]["text"]
        self.assertTrue(bad["isError"])
        self.assertIn("LocoError", text)
        self.assertIn("Output so far:\navant", text)
        late = client.call("execute_code", code="loco.update_device(device='srv-web')\nx = 1 / 0")
        self.assertIn("line 2: ZeroDivisionError", late["content"][0]["text"])
        self.assertIn("1 loco call(s) ran before the error", late["content"][0]["text"])
        with transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM device_commands").fetchone()[0], 1)   # l'appel a eu lieu

    def test_code_api_describes_the_functions_of_this_access(self):
        token, _ = create(self.admin, "Code", self.TOOLS)
        client = Client(token)
        listing = client.data("code_api")["functions"]
        self.assertEqual({f["function"].split("(")[0] for f in listing}, {"loco.list_devices", "loco.get_device", "loco.update_device"})
        update = client.data("code_api", query="update_device")["functions"]
        self.assertTrue(update[0]["function"].startswith("loco.update_device(device: str"))
        self.assertIn("device", update[0]["arguments"])
        inside = client.data("execute_code", code="result = [f['function'] for f in loco.functions()]")
        self.assertEqual(len(inside["result"]), 3)

    def test_a_key_without_code_mode_is_unchanged(self):
        token, _ = create(self.admin, "Direct", ["list_devices", "get_device"])
        self.assertEqual(sorted(Client(token).names()), ["get_device", "list_devices"])

    def test_one_script_at_a_time_per_key(self):
        token, _ = create(self.admin, "Code", self.TOOLS)
        client = Client(token)
        with transaction() as conn:
            key = conn.execute("SELECT id FROM mcp_tokens WHERE name='Code'").fetchone()[0]
        mcp._CODE_RUNNING.add(key)
        try:
            busy = client.call("execute_code", code="result = 1")
        finally:
            mcp._CODE_RUNNING.discard(key)
        self.assertIn("already running", busy["content"][0]["text"])
        self.assertEqual(client.data("execute_code", code="result = 1")["result"], 1)

    def test_rest_api_runs_scripts_too(self):
        self.agents()
        token, _ = create(self.admin, "Code", self.TOOLS)
        c = Client(token).c
        r = c.post("/api/v1/code", data=json.dumps({"code": "result = len(loco.list_devices()['devices'])"}),
                   headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self.assertEqual((r.status_code, r.get_json()["result"]), (200, 2))
        r = c.get("/api/v1/code/functions?query=device", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["functions"])


if __name__ == "__main__":
    unittest.main()
