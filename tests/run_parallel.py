#!/usr/bin/env python3
"""Lance la suite de tests en parallèle : un processus par module, les plus longs d'abord.

Usage (depuis la racine du dépôt, comme la CI) : python3 tests/run_parallel.py [-j N] [motif ...]
  -j N   processus en même temps (défaut : nombre de processeurs)
  motif  modules à lancer (test_fleet.py, test_*.py…) ; tous par défaut.

Chaque module tourne seul, comme « python3 -m unittest discover -s tests -p test_x.py » : son propre dossier de
travail et sa propre base, rien de partagé. Un module en échec est relancé une fois ; s'il passe alors, il est
signalé INSTABLE (à corriger, mais la série n'échoue pas pour lui). Sortie : les lignes FAIL:/ERROR:, la fin de la
sortie des modules en échec, puis « Ran N tests in Xs » et « OK » ou « FAILED (...) ». Code de sortie : 0 si tout
passe, 1 sinon.
"""
import argparse
import concurrent.futures
import glob
import os
import re
import subprocess
import sys
import time

# Durée relative des modules les plus longs (secondes mesurées, un processus chacun) : lancés en premier, ils ne
# finissent pas seuls à la fin. Les autres sont rangés après, du plus gros fichier au plus petit.
WEIGHTS = {"test_homeassistant.py": 100, "test_backups.py": 65, "test_mcp_remote.py": 50, "test_fleet.py": 30,
           "test_adb.py": 40, "test_passkeys.py": 40, "test_network.py": 35, "test_proxmox_system.py": 32,
           "test_reservations.py": 29, "test_sso_check.py": 25, "test_deployments.py": 24, "test_command_delivery.py": 23}

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_module(name):
    """(nom, durée, nombre de tests, réussi, sortie) d'un module lancé seul."""
    started = time.time()
    proc = subprocess.run([sys.executable, "-W", "error::ResourceWarning", "-m", "unittest", "discover", "-s", "tests", "-p", name],
                          cwd=ROOT, capture_output=True, text=True, errors="replace")
    out = proc.stdout + proc.stderr
    ran = re.search(r"^Ran (\d+) tests? in ", out, re.M)
    ok = proc.returncode == 0 and re.search(r"^OK\b", out, re.M) is not None
    return name, time.time() - started, int(ran.group(1)) if ran else 0, ok, out


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 2)
    parser.add_argument("patterns", nargs="*", default=["test_*.py"])
    args = parser.parse_args()
    names = sorted({os.path.basename(p) for pattern in args.patterns for p in glob.glob(os.path.join(ROOT, "tests", pattern))})
    names.sort(key=lambda n: (-WEIGHTS.get(n, 0), -os.path.getsize(os.path.join(ROOT, "tests", n))))
    started = time.time()
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max(1, args.jobs)) as pool:
        for name, seconds, count, ok, out in pool.map(run_module, names):
            results[name] = (seconds, count, ok, out)
    flaky = []
    for name in [n for n in names if not results[n][2]]:        # une seule relance, seule, sans concurrence
        again = run_module(name)
        if again[3]:
            flaky.append(name)
            results[name] = (results[name][0] + again[1], again[2], True, results[name][3])
        else:
            results[name] = (results[name][0] + again[1], again[2], False, again[4])
    failed = [n for n in names if not results[n][2]]
    for name in failed:
        out = results[name][3]
        for line in re.findall(r"^(?:FAIL|ERROR): .+$", out, re.M):
            print(line)
        print(f"----- {name} (fin de la sortie)")
        print("\n".join(out.rstrip().splitlines()[-40:]))
    for name in flaky:
        print(f"INSTABLE : {name} a échoué puis réussi à la relance (à corriger)")
    total = sum(r[1] for r in results.values())
    slowest = sorted(results.items(), key=lambda kv: -kv[1][0])[:5]
    print("Modules les plus longs : " + ", ".join(f"{n} {r[0]:.0f}s" for n, r in slowest))
    print(f"Ran {total} tests in {time.time() - started:.1f}s ({len(names)} modules, {args.jobs} processus)")
    print("OK" if not failed else f"FAILED (modules={len(failed)})")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
