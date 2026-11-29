"""Gabarits : une macro qui lit une variable du contexte de la page doit être importée « with context ».

Sans ça, Jinja rend la variable vide sans rien dire. C'est ce qui est arrivé au panneau des caches : la macro
cache_panel écrivait data-csrf="" et toutes les purges demandées depuis le portail repartaient en erreur 400.
"""
import os
import re
import unittest

TEMPLATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "portal", "templates")
# Variables fournies par le contexte de la requête (loco/__init__.py, inject_globals), pas par jinja_env.globals.
CONTEXT_VARS = ("csrf", "can", "can_any", "current_user", "lang", "version", "host", "https_url", "portal_url",
                "appliance", "windows", "alpine", "container", "roles", "langs", "asset_v", "js_i18n")
IMPORT_RE = re.compile(r"\{%-?\s*from\s+\"(_[\w.]+\.html)\"\s+import\s+([^%]+?)\s*-?%\}")
MACRO_RE = re.compile(r"\{%-?\s*macro\s+(\w+)\(([^)]*)\)")


def read(name):
    with open(os.path.join(TEMPLATES, name), encoding="utf-8") as f:
        return f.read()


def macro_bodies(name):
    """{ nom de macro : son corps } pour un fichier de macros."""
    source = read(name)
    bodies, found = {}, list(MACRO_RE.finditer(source))
    for index, m in enumerate(found):
        end = found[index + 1].start() if index + 1 < len(found) else len(source)
        bodies[m.group(1)] = (m.group(2), source[m.end():end])
    return bodies


class MacroImports(unittest.TestCase):
    def test_macros_reading_the_page_context_are_imported_with_context(self):
        libraries = {}
        for name in sorted(os.listdir(TEMPLATES)):
            if name.startswith("_") and name.endswith(".html"):
                libraries[name] = macro_bodies(name)
        self.assertIn("cache_panel", libraries.get("_macros.html", {}))      # garde-fou : le test lit bien les macros
        for name in sorted(os.listdir(TEMPLATES)):
            if not name.endswith(".html"):
                continue
            for library, imported in IMPORT_RE.findall(read(name)):
                if imported.rstrip().endswith("with context"):
                    continue
                for macro in re.split(r"[,\s]+", imported.replace("with context", "").strip()):
                    params, body = libraries.get(library, {}).get(macro, ("", ""))
                    for var in CONTEXT_VARS:
                        if re.search(r"\b" + var + r"\b", params):
                            continue                                         # passée en paramètre : pas du contexte
                        with self.subTest(template=name, macro=macro, var=var):
                            self.assertIsNone(re.search(r"\{\{[^}]*\b" + var + r"\b", body),
                                              f"{name} importe {macro}() de {library} sans « with context »")


if __name__ == "__main__":
    unittest.main()
