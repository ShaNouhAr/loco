"""Mode code de loco (« Code Mode ») : un court script enchaîne les outils de loco en un seul appel.

Au lieu d'appeler les outils un par un (chaque résultat transitant par le contexte de l'assistant), l'assistant écrit un
petit programme — « pour chaque poste Windows en retard, lance la mise à jour » — et seul ce qu'il retient revient.

Le langage est un sous-ensemble de Python, exécuté par l'interpréteur ci-dessous : SANS exec ni eval, en parcourant
l'arbre syntaxique. Le script ne manipule que des valeurs simples (texte, nombres, listes, dictionnaires, ensembles,
tuples), ses propres fonctions, quelques fonctions intégrées écrites ici et l'objet « loco ». Aucun objet de Python
lui-même ne lui est jamais remis : pas d'attribut interne (seules des méthodes nommées une à une des types simples),
pas de module, de fichier, de réseau ni de processus. Il n'y a rien à contourner : ce qui n'est pas écrit ici n'existe
pas dans le langage.

Chaque appel d'un outil passe par la fonction que fournit l'appelant (mcp.py), qui fait la même vérification qu'un
appel direct : outil coché sur la clé, droits actuels du compte, parc de son profil. Les ressources sont bornées :
durée, nombre d'étapes, d'appels de loco, profondeur d'appel, taille des valeurs, quantité de données créées, sortie.
"""
import ast
import operator
import re
import time

MAX_CODE = 20_000           # caractères du script
MAX_STEPS = 2_000_000       # nœuds évalués
MAX_CALLS = 500             # appels de loco par script
MAX_DEPTH = 30              # appels imbriqués des fonctions du script (bien en deçà de la pile de Python)
MAX_STR = 1_000_000         # caractères d'un texte
MAX_ITEMS = 200_000         # éléments d'une liste, d'un dictionnaire, d'un ensemble
MAX_BITS = 64_000           # taille d'un entier
MAX_ALLOC = 20_000_000      # tout ce que le script crée, cumulé (éléments et caractères)
MAX_OUTPUT = 24_000         # caractères de print() rendus
MAX_WIDTH = 10_000          # largeur d'une mise en forme (f"{x:>N}", "%Nd", ljust…)
MAX_SLEEP = 60              # secondes d'un loco.sleep()


class ScriptError(Exception):
    """Erreur du script, comme une exception Python : genre, message, ligne. Interceptable par try/except."""

    def __init__(self, kind, message, line=None):
        super().__init__(message)
        self.kind, self.message, self.line = kind, message, line

    def text(self):
        return (f"line {self.line}: " if self.line else "") + f"{self.kind}: {self.message}"


class LimitError(ScriptError):
    """Limite atteinte (durée, étapes, appels, mémoire) : jamais interceptable par le script."""


class _Return(Exception):
    def __init__(self, value):
        super().__init__()
        self.value = value


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Missing:
    pass


MISSING = _Missing()

# Exceptions que le script peut nommer (except, raise) : genre -> genres qu'il couvre.
EXCEPTIONS = {
    "Exception": None, "BaseException": None,
    "ValueError": ("ValueError",), "TypeError": ("TypeError",), "KeyError": ("KeyError",),
    "IndexError": ("IndexError",), "LookupError": ("KeyError", "IndexError", "LookupError"),
    "ZeroDivisionError": ("ZeroDivisionError",), "OverflowError": ("OverflowError",),
    "ArithmeticError": ("ZeroDivisionError", "OverflowError", "ArithmeticError"),
    "AttributeError": ("AttributeError",), "NameError": ("NameError",), "RuntimeError": ("RuntimeError",),
    "AssertionError": ("AssertionError",), "LocoError": ("LocoError",),
}


class Function:
    """Fonction du script (def ou lambda)."""
    __slots__ = ("name", "args", "body", "env", "expr", "defaults", "kw_defaults")

    def __repr__(self):
        return f"<function {self.name}>"


class Builtin:
    """Fonction intégrée écrite ici ; « kind » : type simple qu'elle construit (pour isinstance et type)."""
    __slots__ = ("name", "fn", "kind")

    def __init__(self, name, fn, kind=None):
        self.name, self.fn, self.kind = name, fn, kind

    def __repr__(self):
        return f"<built-in {self.name}>"


class Method:
    """Méthode d'une valeur simple, prise dans la liste METHODS."""
    __slots__ = ("obj", "name")

    def __init__(self, obj, name):
        self.obj, self.name = obj, name

    def __repr__(self):
        return f"<method {type(self.obj).__name__}.{self.name}>"


class Raised:
    """Valeur de ValueError("…") : levée par raise."""
    __slots__ = ("kind", "message")

    def __init__(self, kind, message):
        self.kind, self.message = kind, message

    def __repr__(self):
        return f"{self.kind}({self.message!r})"


class Loco:
    """L'objet « loco » : une fonction par outil accordé, et quelques aides."""
    __slots__ = ("members",)

    def __init__(self, members):
        self.members = members

    def __repr__(self):
        return "<loco>"


class LocoFunction:
    __slots__ = ("name", "call")

    def __init__(self, name, call):
        self.name, self.call = name, call

    def __repr__(self):
        return f"<loco.{self.name}>"


class Env:
    __slots__ = ("vars", "parent")

    def __init__(self, values=None, parent=None):
        self.vars, self.parent = values if values is not None else {}, parent


# Méthodes des valeurs simples que le script peut appeler. Rien d'autre : aucun attribut, aucune méthode spéciale.
METHODS = {
    str: frozenset({"lower", "upper", "strip", "lstrip", "rstrip", "split", "rsplit", "splitlines", "startswith",
                    "endswith", "replace", "join", "find", "rfind", "count", "title", "capitalize", "casefold",
                    "isdigit", "isalpha", "isalnum", "isspace", "isupper", "islower", "zfill", "center", "ljust",
                    "rjust", "partition", "rpartition", "removeprefix", "removesuffix", "index", "rindex"}),
    list: frozenset({"append", "extend", "insert", "pop", "remove", "index", "count", "sort", "reverse", "copy", "clear"}),
    dict: frozenset({"get", "keys", "values", "items", "pop", "setdefault", "update", "copy", "clear"}),
    set: frozenset({"add", "discard", "remove", "pop", "union", "intersection", "difference", "symmetric_difference",
                    "issubset", "issuperset", "isdisjoint", "copy", "clear", "update"}),
    tuple: frozenset({"count", "index"}),
    int: frozenset({"bit_length"}),
    float: frozenset({"is_integer"}),
}
WIDTH_METHODS = frozenset({"zfill", "center", "ljust", "rjust"})
# Méthodes qui reçoivent un itérable : un range démesuré serait déroulé par Python d'un seul coup.
ITERABLE_METHODS = frozenset({"extend", "update", "union", "intersection", "difference", "symmetric_difference",
                              "issubset", "issuperset", "isdisjoint"})
VIEWS = (type({}.keys()), type({}.values()), type({}.items()))
PLAIN = (str, int, float, bool, type(None), list, tuple, dict, set, range)

BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
          ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow, ast.LShift: operator.lshift,
          ast.RShift: operator.rshift, ast.BitOr: operator.or_, ast.BitAnd: operator.and_, ast.BitXor: operator.xor}
COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
           ast.GtE: operator.ge, ast.Is: operator.is_, ast.IsNot: operator.is_not,
           ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
UNARY = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Invert: operator.invert}
PERCENT = re.compile(r"%[^a-zA-Z%]*[a-zA-Z%]")
DIGITS = re.compile(r"\d+")

# Constructions refusées : un message qui dit quoi faire à la place.
REFUSED = {
    ast.Import: "import is not available: loco's functions are already there (loco.<name>), and results are plain dicts and lists",
    ast.ImportFrom: "import is not available: loco's functions are already there (loco.<name>), and results are plain dicts and lists",
    ast.ClassDef: "classes are not available: use dicts",
    ast.With: "with is not available", ast.AsyncWith: "async is not available", ast.AsyncFor: "async is not available",
    ast.AsyncFunctionDef: "async is not available", ast.Global: "global is not available: return values instead",
    ast.Nonlocal: "nonlocal is not available: return values instead",
}


def _kind(value):
    return {Function: "function", Builtin: "built-in function", Method: "method", Loco: "loco",
            LocoFunction: "loco function", Raised: "exception"}.get(type(value), type(value).__name__)


class Interpreter:
    def __init__(self, functions, timeout, describe=None, sleep=time.sleep, clock=time.monotonic):
        """functions : {nom: appel(arguments positionnels, arguments nommés) -> données}, un par outil accordé.
        describe(query) : signatures des fonctions (loco.functions()). L'appel lève ScriptError("LocoError", …)."""
        self.clock, self.sleep = clock, sleep
        self.deadline = clock() + timeout
        self.steps = self.calls = self.alloc = self.depth = 0
        self.output, self.output_len, self.output_cut = [], 0, 0
        self.handling = []
        members = {name: LocoFunction(name, call) for name, call in functions.items()}
        members["sleep"] = Builtin("loco.sleep", self._sleep)
        members["now"] = Builtin("loco.now", lambda args, kwargs: time.strftime("%Y-%m-%d %H:%M:%S"))
        if describe is not None:
            members["functions"] = Builtin("loco.functions", lambda args, kwargs: describe(*args, **kwargs))
        self.loco = Loco(members)
        self.builtins = self._builtins()

    # ------------------------------------------------------------------ limites

    def _step(self, node):
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise LimitError("LimitError", f"the script ran more than {MAX_STEPS} steps")
        if not self.steps & 511 and self.clock() > self.deadline:
            raise LimitError("TimeoutError", "the script ran out of time (timeout_seconds)")

    def _charge(self, value, line=None):
        """Valeur nouvellement créée : sa taille est bornée, et comptée dans ce que le script a créé en tout."""
        if isinstance(value, str):
            size = len(value)
            if size > MAX_STR:
                raise ScriptError("MemoryError", f"text longer than {MAX_STR} characters", line)
        elif isinstance(value, (list, tuple, dict, set, frozenset)):
            size = len(value)
            if size > MAX_ITEMS:
                raise ScriptError("MemoryError", f"more than {MAX_ITEMS} items", line)
        elif isinstance(value, int) and not isinstance(value, bool):
            bits = value.bit_length()
            if bits > MAX_BITS:
                raise ScriptError("OverflowError", f"integer larger than {MAX_BITS} bits", line)
            size = bits // 64
        else:
            size = 0
        self.alloc += size + 1
        if self.alloc > MAX_ALLOC:
            raise LimitError("MemoryError", "the script created too much data")
        return value

    def _grown(self, obj, before):
        """Conteneur modifié sur place : sa taille reste bornée, et seul ce qu'il a gagné compte comme créé."""
        size = len(obj)
        if size > MAX_ITEMS:
            raise ScriptError("MemoryError", f"more than {MAX_ITEMS} items")
        self.alloc += max(size - before, 0)
        if self.alloc > MAX_ALLOC:
            raise LimitError("MemoryError", "the script created too much data")

    def _width(self, n):
        if isinstance(n, int) and n > MAX_WIDTH:
            raise ScriptError("ValueError", f"width larger than {MAX_WIDTH}")

    # ------------------------------------------------------------------ exécution

    def run(self, code):
        """Valeur rendue par le script : « return » au premier niveau, sinon la variable « result »."""
        if not isinstance(code, str) or len(code) > MAX_CODE:
            raise ScriptError("ValueError", f"the script must be a text of at most {MAX_CODE} characters")
        try:
            tree = ast.parse(code, "<script>", "exec")
        except SyntaxError as e:
            raise ScriptError("SyntaxError", e.msg or "invalid syntax", e.lineno)
        except (ValueError, RecursionError, MemoryError) as e:
            raise ScriptError("SyntaxError", str(e) or "invalid script")
        env = Env({})
        try:
            self._block(tree.body, env)
        except _Return as r:
            return r.value
        except (_Break, _Continue):
            raise ScriptError("SyntaxError", "'break' or 'continue' outside a loop")
        return env.vars.get("result")

    def _block(self, body, env):
        for stmt in body:
            self._stmt(stmt, env)

    def _stmt(self, node, env):
        self._step(node)
        handler = STATEMENTS.get(type(node))
        if handler is None:
            raise ScriptError("SyntaxError", REFUSED.get(type(node), f"{type(node).__name__} is not available in loco code mode"),
                              node.lineno)
        try:
            handler(self, node, env)
        except ScriptError as e:
            if e.line is None:
                e.line = node.lineno
            raise
        except (_Return, _Break, _Continue):
            raise
        except RecursionError:
            raise LimitError("RecursionError", "the script nests too deeply", node.lineno)
        except MemoryError:
            raise LimitError("MemoryError", "the script created too much data", node.lineno)
        except Exception as e:                       # erreur d'une opération sur des valeurs simples
            raise ScriptError(type(e).__name__, self._message(e), node.lineno)

    def _message(self, error):
        """Message d'une erreur de Python, borné : celui d'une KeyError est la représentation de la clé, qui peut être
        énorme — il est refait ici avec la borne de _text."""
        arg = error.args[0] if error.args else ""
        if isinstance(arg, str):
            return arg[:300]
        try:
            return self._text(arg, nested=True)[:300]
        except ScriptError:
            return "(value too large to show)"

    def _expr(self, node, env):
        self._step(node)
        handler = EXPRESSIONS.get(type(node))
        if handler is None:
            raise ScriptError("SyntaxError", f"{type(node).__name__} is not available in loco code mode",
                              getattr(node, "lineno", None))
        return handler(self, node, env)

    # ------------------------------------------------------------------ instructions

    def s_Expr(self, node, env):
        self._expr(node.value, env)

    def s_Pass(self, node, env):
        pass

    def s_Assign(self, node, env):
        value = self._expr(node.value, env)
        for target in node.targets:
            self._assign(target, value, env)

    def s_AnnAssign(self, node, env):
        if node.value is not None:
            self._assign(node.target, self._expr(node.value, env), env)

    def s_AugAssign(self, node, env):
        target = node.target
        if isinstance(target, ast.Name):
            current = self._lookup(target.id, env)
            env.vars[target.id] = self._binop(node.op, current, self._expr(node.value, env))
        elif isinstance(target, ast.Subscript):
            obj, key = self._expr(target.value, env), self._index(target.slice, env)
            self._mutable(obj)
            before = len(obj)
            obj[key] = self._binop(node.op, obj[key], self._expr(node.value, env))
            self._grown(obj, before)
        else:
            raise ScriptError("SyntaxError", "this assignment is not available")

    def _assign(self, target, value, env):
        if isinstance(target, ast.Name):
            env.vars[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            items = self._items(value)
            starred = [i for i, t in enumerate(target.elts) if isinstance(t, ast.Starred)]
            if starred:
                at = starred[0]
                after = len(target.elts) - at - 1
                if len(items) < len(target.elts) - 1:
                    raise ScriptError("ValueError", "not enough values to unpack")
                head, middle, tail = items[:at], items[at:len(items) - after], items[len(items) - after:]
                for t, v in zip(target.elts[:at], head):
                    self._assign(t, v, env)
                self._assign(target.elts[at].value, list(middle), env)
                for t, v in zip(target.elts[at + 1:], tail):
                    self._assign(t, v, env)
                return
            if len(items) != len(target.elts):
                raise ScriptError("ValueError", f"expected {len(target.elts)} values to unpack, got {len(items)}")
            for t, v in zip(target.elts, items):
                self._assign(t, v, env)
        elif isinstance(target, ast.Subscript):
            obj = self._expr(target.value, env)
            self._mutable(obj)
            before = len(obj)
            obj[self._index(target.slice, env)] = value
            self._grown(obj, before)
        elif isinstance(target, ast.Attribute):
            raise ScriptError("AttributeError", "setting attributes is not available: use dicts")
        else:
            raise ScriptError("SyntaxError", "this assignment is not available")

    def _mutable(self, obj):
        if not isinstance(obj, (list, dict)):
            raise ScriptError("TypeError", f"'{_kind(obj)}' does not support item assignment")

    def s_Delete(self, node, env):
        for target in node.targets:
            if isinstance(target, ast.Name):
                scope = env
                while scope is not None and target.id not in scope.vars:
                    scope = scope.parent
                if scope is None:
                    raise ScriptError("NameError", f"name '{target.id}' is not defined")
                del scope.vars[target.id]
            elif isinstance(target, ast.Subscript):
                obj = self._expr(target.value, env)
                self._mutable(obj)
                del obj[self._index(target.slice, env)]
            else:
                raise ScriptError("SyntaxError", "this deletion is not available")

    def s_If(self, node, env):
        self._block(node.body if self._expr(node.test, env) else node.orelse, env)

    def s_While(self, node, env):
        while self._expr(node.test, env):
            try:
                self._block(node.body, env)
            except _Break:
                return
            except _Continue:
                continue
        self._block(node.orelse, env)

    def s_For(self, node, env):
        for item in self._iterate(self._expr(node.iter, env)):
            self._step(node)
            self._assign(node.target, item, env)
            try:
                self._block(node.body, env)
            except _Break:
                return
            except _Continue:
                continue
        self._block(node.orelse, env)

    def s_Break(self, node, env):
        raise _Break()

    def s_Continue(self, node, env):
        raise _Continue()

    def s_Return(self, node, env):
        raise _Return(None if node.value is None else self._expr(node.value, env))

    def s_FunctionDef(self, node, env):
        if node.decorator_list:
            raise ScriptError("SyntaxError", "decorators are not available")
        env.vars[node.name] = self._function(node.name, node.args, node.body, env, False)

    def _function(self, name, args, body, env, expr):
        f = Function()
        f.name, f.args, f.body, f.env, f.expr = name, args, body, env, expr
        f.defaults = [self._expr(d, env) for d in args.defaults]
        f.kw_defaults = [MISSING if d is None else self._expr(d, env) for d in args.kw_defaults]
        return f

    def s_Assert(self, node, env):
        if not self._expr(node.test, env):
            message = "" if node.msg is None else self._text(self._expr(node.msg, env))
            raise ScriptError("AssertionError", message)

    def s_Raise(self, node, env):
        if node.exc is None:
            if not self.handling:
                raise ScriptError("RuntimeError", "no active exception to re-raise")
            e = self.handling[-1]
            raise ScriptError(e.kind, e.message)
        value = self._expr(node.exc, env)
        if isinstance(value, Raised):
            raise ScriptError(value.kind, value.message)
        if isinstance(value, Builtin) and value.name in EXCEPTIONS:
            raise ScriptError(value.name, "")
        raise ScriptError("TypeError", "raise needs an exception, such as ValueError(\"message\")")

    def s_Try(self, node, env):
        try:
            try:
                self._block(node.body, env)
            except LimitError:
                raise
            except ScriptError as e:
                for handler in node.handlers:
                    if self._catches(handler, e):
                        if handler.name:
                            env.vars[handler.name] = e.message
                        self.handling.append(e)
                        try:
                            self._block(handler.body, env)
                        finally:
                            self.handling.pop()
                        break
                else:
                    raise
            else:
                self._block(node.orelse, env)
        finally:
            self._block(node.finalbody, env)

    def _catches(self, handler, error):
        if handler.type is None:
            return True
        names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        for name in names:
            if not isinstance(name, ast.Name) or name.id not in EXCEPTIONS:
                raise ScriptError("NameError", "except accepts: " + ", ".join(EXCEPTIONS), handler.lineno)
            covered = EXCEPTIONS[name.id]
            if covered is None or error.kind in covered:
                return True
        return False

    # ------------------------------------------------------------------ expressions

    def e_Constant(self, node, env):
        if isinstance(node.value, (bytes, complex)) or node.value is Ellipsis:
            raise ScriptError("SyntaxError", "this literal is not available")
        return node.value

    def e_Name(self, node, env):
        return self._lookup(node.id, env)

    def _lookup(self, name, env):
        scope = env
        while scope is not None:
            if name in scope.vars:
                return scope.vars[name]
            scope = scope.parent
        if name == "loco":
            return self.loco
        if name in self.builtins:
            return self.builtins[name]
        raise ScriptError("NameError", f"name '{name}' is not defined")

    def e_NamedExpr(self, node, env):
        value = self._expr(node.value, env)
        env.vars[node.target.id] = value
        return value

    def e_List(self, node, env):
        return self._charge(self._elements(node.elts, env))

    def e_Tuple(self, node, env):
        return self._charge(tuple(self._elements(node.elts, env)))

    def e_Set(self, node, env):
        return self._charge(set(self._elements(node.elts, env)))

    def _elements(self, elts, env):
        out = []
        for e in elts:
            if isinstance(e, ast.Starred):
                out.extend(self._items(self._expr(e.value, env)))
            else:
                out.append(self._expr(e, env))
            if len(out) > MAX_ITEMS:
                raise ScriptError("MemoryError", f"more than {MAX_ITEMS} items")
        return out

    def e_Dict(self, node, env):
        out = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                extra = self._expr(v, env)
                if not isinstance(extra, dict):
                    raise ScriptError("TypeError", "** needs a dict")
                out.update(extra)
            else:
                out[self._expr(k, env)] = self._expr(v, env)
        return self._charge(out)

    def e_BoolOp(self, node, env):
        value = None
        for v in node.values:
            value = self._expr(v, env)
            if isinstance(node.op, ast.And) and not value:
                return value
            if isinstance(node.op, ast.Or) and value:
                return value
        return value

    def e_UnaryOp(self, node, env):
        operand = self._expr(node.operand, env)
        return UNARY[type(node.op)](operand)

    def e_BinOp(self, node, env):
        return self._binop(node.op, self._expr(node.left, env), self._expr(node.right, env))

    def _binop(self, op, a, b):
        kind = type(op)
        if kind not in BINOPS:
            raise ScriptError("SyntaxError", "this operator is not available")
        seqs = (str, list, tuple)
        if kind is ast.Mult:
            for seq, n in ((a, b), (b, a)):
                if isinstance(seq, seqs) and isinstance(n, int) and not isinstance(n, bool):
                    limit = MAX_STR if isinstance(seq, str) else MAX_ITEMS
                    if len(seq) * max(n, 0) > limit:
                        raise ScriptError("MemoryError", "the result would be too large")
            if isinstance(a, int) and isinstance(b, int) and a.bit_length() + b.bit_length() > MAX_BITS:
                raise ScriptError("OverflowError", f"integer larger than {MAX_BITS} bits")
        elif kind is ast.Add and isinstance(a, seqs) and type(a) is type(b):
            if len(a) + len(b) > (MAX_STR if isinstance(a, str) else MAX_ITEMS):
                raise ScriptError("MemoryError", "the result would be too large")
        elif kind is ast.Pow and isinstance(a, int) and isinstance(b, int):
            if b > 0 and abs(a) > 1 and a.bit_length() * b > MAX_BITS:
                raise ScriptError("OverflowError", f"integer larger than {MAX_BITS} bits")
        elif kind is ast.LShift and isinstance(a, int) and isinstance(b, int):
            if b > MAX_BITS or a.bit_length() + b > MAX_BITS:
                raise ScriptError("OverflowError", f"integer larger than {MAX_BITS} bits")
        elif kind is ast.Mod and isinstance(a, str):
            for spec in PERCENT.findall(a):
                if "*" in spec or any(int(d) > MAX_WIDTH for d in DIGITS.findall(spec)):
                    raise ScriptError("ValueError", f"width larger than {MAX_WIDTH}")
            # %s d'une liste ou d'un dictionnaire : Python en ferait le texte sans borne — on le fait ici, borné.
            boxed = (list, tuple, dict, set)
            if isinstance(b, tuple):
                b = tuple(self._text(x) if isinstance(x, boxed) else x for x in b)
            elif isinstance(b, dict):
                b = {k: (self._text(v) if isinstance(v, boxed) else v) for k, v in b.items()}
            elif isinstance(b, boxed):
                b = self._text(b)
        return self._charge(BINOPS[kind](a, b))

    def e_Compare(self, node, env):
        left = self._expr(node.left, env)
        for op, right_node in zip(node.ops, node.comparators):
            right = self._expr(right_node, env)
            if not COMPARE[type(op)](left, right):
                return False
            left = right
        return True

    def e_IfExp(self, node, env):
        return self._expr(node.body if self._expr(node.test, env) else node.orelse, env)

    def e_Lambda(self, node, env):
        return self._function("<lambda>", node.args, node.body, env, True)

    def e_JoinedStr(self, node, env):
        parts, size = [], 0
        for v in node.values:
            text = self._expr(v, env)
            size += len(text)
            if size > MAX_STR:
                raise ScriptError("MemoryError", f"text longer than {MAX_STR} characters")
            parts.append(text)
        return self._charge("".join(parts))

    def e_FormattedValue(self, node, env):
        value = self._expr(node.value, env)
        if node.conversion == ord("r"):
            value = self._text(value, nested=True)
        elif node.conversion in (ord("s"), ord("a")):
            value = self._text(value)
        spec = "" if node.format_spec is None else self._expr(node.format_spec, env)
        return self._format(value, spec)

    def _format(self, value, spec):
        if not spec:
            return self._text(value)
        if any(int(d) > MAX_WIDTH for d in DIGITS.findall(spec)):
            raise ScriptError("ValueError", f"width larger than {MAX_WIDTH}")
        if not isinstance(value, (str, int, float, bool, type(None))):
            value = self._text(value)
        return self._charge(format(value, spec))

    def e_Attribute(self, node, env):
        obj = self._expr(node.value, env)
        name = node.attr
        if isinstance(obj, Loco):
            if name in obj.members:
                return obj.members[name]
            raise ScriptError("AttributeError", f"loco has no function '{name}' for this access (see loco.functions())")
        allowed = METHODS.get(type(obj), ())
        if name in allowed:
            return Method(obj, name)
        raise ScriptError("AttributeError", f"'{_kind(obj)}' has no attribute '{name}' available in loco code mode")

    def e_Subscript(self, node, env):
        obj = self._expr(node.value, env)
        if not isinstance(obj, PLAIN):
            raise ScriptError("TypeError", f"'{_kind(obj)}' is not subscriptable")
        value = obj[self._index(node.slice, env)]
        return self._charge(value) if isinstance(node.slice, ast.Slice) else value

    def _index(self, node, env):
        if isinstance(node, ast.Slice):
            parts = [None if p is None else self._expr(p, env) for p in (node.lower, node.upper, node.step)]
            return slice(*parts)
        return self._expr(node, env)

    def e_Slice(self, node, env):
        return self._index(node, env)

    def e_Starred(self, node, env):
        raise ScriptError("SyntaxError", "* is only available in calls, lists and assignments")

    def e_Call(self, node, env):
        func = self._expr(node.func, env)
        args = []
        for a in node.args:
            if isinstance(a, ast.Starred):
                args.extend(self._items(self._expr(a.value, env)))
            else:
                args.append(self._expr(a, env))
        kwargs = {}
        for k in node.keywords:
            if k.arg is None:
                extra = self._expr(k.value, env)
                if not isinstance(extra, dict) or not all(isinstance(x, str) for x in extra):
                    raise ScriptError("TypeError", "** needs a dict with text keys")
                kwargs.update(extra)
            else:
                kwargs[k.arg] = self._expr(k.value, env)
        return self._invoke(func, args, kwargs)

    def _invoke(self, func, args, kwargs):
        if isinstance(func, Function):
            return self._call_function(func, args, kwargs)
        if isinstance(func, Builtin):
            return self._charge(func.fn(args, kwargs))
        if isinstance(func, Method):
            return self._call_method(func, args, kwargs)
        if isinstance(func, LocoFunction):
            return self._call_loco(func, args, kwargs)
        raise ScriptError("TypeError", f"'{_kind(func)}' is not callable")

    def _call_function(self, f, args, kwargs):
        if self.depth >= MAX_DEPTH:
            raise LimitError("RecursionError", f"more than {MAX_DEPTH} nested calls")
        local = Env(self._bind(f, args, kwargs), f.env)
        self.depth += 1
        try:
            if f.expr:
                return self._expr(f.body, local)
            try:
                self._block(f.body, local)
            except _Return as r:
                return r.value
            except (_Break, _Continue):
                raise ScriptError("SyntaxError", "'break' or 'continue' outside a loop")
            return None
        finally:
            self.depth -= 1

    def _bind(self, f, args, kwargs):
        a = f.args
        names = [x.arg for x in a.posonlyargs + a.args]
        kw_names = [x.arg for x in a.kwonlyargs]
        if len(args) > len(names) and a.vararg is None:
            raise ScriptError("TypeError", f"{f.name}() takes {len(names)} positional arguments but {len(args)} were given")
        values = dict(zip(names, args))
        if a.vararg is not None:
            values[a.vararg.arg] = tuple(args[len(names):])
        rest = {}
        for key, value in kwargs.items():
            if key in names or key in kw_names:
                if key in values:
                    raise ScriptError("TypeError", f"{f.name}() got multiple values for argument '{key}'")
                values[key] = value
            elif a.kwarg is not None:
                rest[key] = value
            else:
                raise ScriptError("TypeError", f"{f.name}() got an unexpected keyword argument '{key}'")
        first_default = len(names) - len(f.defaults)
        for i, name in enumerate(names):
            if name not in values:
                if i < first_default:
                    raise ScriptError("TypeError", f"{f.name}() missing required argument: '{name}'")
                values[name] = f.defaults[i - first_default]
        for name, default in zip(kw_names, f.kw_defaults):
            if name not in values:
                if default is MISSING:
                    raise ScriptError("TypeError", f"{f.name}() missing required keyword argument: '{name}'")
                values[name] = default
        if a.kwarg is not None:
            values[a.kwarg.arg] = rest
        return values

    def _call_method(self, m, args, kwargs):
        obj, name = m.obj, m.name
        if name in WIDTH_METHODS and args:
            self._width(args[0])
        if isinstance(obj, str) and name == "replace" and len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str):
            count = (len(obj) + 1) if args[0] == "" else obj.count(args[0])
            if len(args) > 2 and isinstance(args[2], int) and args[2] >= 0:
                count = min(count, args[2])
            if len(obj) + count * (len(args[1]) - len(args[0])) > MAX_STR:
                raise ScriptError("MemoryError", "the result would be too large")
        if isinstance(obj, str) and name == "join":
            items = self._items(args[0]) if args else []
            if sum(len(x) for x in items if isinstance(x, str)) + len(obj) * max(len(items) - 1, 0) > MAX_STR:
                raise ScriptError("MemoryError", "the result would be too large")
            args = [items]
        if isinstance(obj, list) and name == "sort":
            kwargs = dict(kwargs)
            if kwargs.get("key") is not None:
                kwargs["key"] = self._native(kwargs["key"])
        if name in ITERABLE_METHODS:
            args = [self._items(a) if isinstance(a, (range, str)) else a for a in args]
        before = len(obj) if isinstance(obj, (list, dict, set)) else None
        result = getattr(obj, name)(*args, **kwargs)
        if before is not None:
            self._grown(obj, before)
        if isinstance(result, VIEWS):
            result = list(result)
        return self._charge(result)

    def _native(self, func):
        """Fonction du script passée à sort/sorted/min/max (key=) : appelée par l'interpréteur."""
        if func is None:
            return None
        return lambda value: self._invoke(func, [value], {})

    def _call_loco(self, f, args, kwargs):
        if self.calls >= MAX_CALLS:
            raise LimitError("LimitError", f"more than {MAX_CALLS} loco calls in one script")
        if self.clock() > self.deadline - 0.5:
            raise LimitError("TimeoutError", "the script ran out of time (timeout_seconds)")
        self.calls += 1
        return self._charge(f.call(args, kwargs))

    def _sleep(self, args, kwargs):
        seconds = args[0] if args else kwargs.get("seconds", 0)
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
            raise ScriptError("ValueError", "loco.sleep() takes a number of seconds")
        remaining = self.deadline - self.clock() - 1
        if seconds > remaining:
            raise LimitError("TimeoutError", "loco.sleep() would run past timeout_seconds")
        self.sleep(min(seconds, MAX_SLEEP))
        return None

    # ------------------------------------------------------------------ compréhensions

    def e_ListComp(self, node, env):
        out = []
        self._comprehend(node.generators, 0, Env({}, env), lambda scope: out.append(self._expr(node.elt, scope)), out)
        return self._charge(out)

    e_GeneratorExp = e_ListComp                            # matérialisée : sum(x for x in …) marche pareil

    def e_SetComp(self, node, env):
        out = set()
        self._comprehend(node.generators, 0, Env({}, env), lambda scope: out.add(self._expr(node.elt, scope)), out)
        return self._charge(out)

    def e_DictComp(self, node, env):
        out = {}

        def put(scope):
            out[self._expr(node.key, scope)] = self._expr(node.value, scope)
        self._comprehend(node.generators, 0, Env({}, env), put, out)
        return self._charge(out)

    def _comprehend(self, generators, i, scope, emit, out):
        gen = generators[i]
        if gen.is_async:
            raise ScriptError("SyntaxError", "async is not available")
        source = self._expr(gen.iter, scope.parent if i == 0 else scope)
        for item in self._iterate(source):
            self._step(gen)
            self._assign(gen.target, item, scope)
            if all(self._expr(cond, scope) for cond in gen.ifs):
                if i + 1 < len(generators):
                    self._comprehend(generators, i + 1, scope, emit, out)
                else:
                    emit(scope)
                    if len(out) > MAX_ITEMS:
                        raise ScriptError("MemoryError", f"more than {MAX_ITEMS} items")

    # ------------------------------------------------------------------ valeurs

    def _iterate(self, value):
        if isinstance(value, (list, tuple, str, set, range)):
            return value
        if isinstance(value, dict):
            return list(value)
        raise ScriptError("TypeError", f"'{_kind(value)}' is not iterable")

    def _items(self, value):
        """Les éléments d'une valeur itérable, en liste bornée (un range trop long est refusé)."""
        if isinstance(value, range) and len(value) > MAX_ITEMS:
            raise ScriptError("MemoryError", f"more than {MAX_ITEMS} items")
        items = list(self._iterate(value))
        if len(items) > MAX_ITEMS:
            raise ScriptError("MemoryError", f"more than {MAX_ITEMS} items")
        self.steps += len(items)                          # le travail fait d'un coup compte comme autant d'étapes
        if self.steps > MAX_STEPS:
            raise LimitError("LimitError", f"the script ran more than {MAX_STEPS} steps")
        return items

    def _text(self, value, nested=False):
        """Texte d'une valeur (str(), print, f-string), construit avec une borne : jamais de texte démesuré."""
        if isinstance(value, str):
            return repr(value) if nested else value
        if isinstance(value, (bool, int, float, type(None), range)):
            return repr(value) if not isinstance(value, (int, float)) or isinstance(value, bool) else str(value)
        if isinstance(value, (list, tuple, set, dict)):
            parts, size, seen = [], [0], set()
            self._build(value, parts, size, seen, 0)
            return self._charge("".join(parts))
        return repr(value)                                   # nos objets : une représentation fixe

    def _build(self, value, parts, size, seen, depth):
        def put(text):
            size[0] += len(text)
            if size[0] > MAX_STR:
                raise ScriptError("MemoryError", f"text longer than {MAX_STR} characters")
            parts.append(text)
        if isinstance(value, (list, tuple, set, dict)):
            if id(value) in seen:
                put("[...]" if isinstance(value, list) else "{...}")
                return
            if depth > 30:
                raise ScriptError("RecursionError", "the value nests too deeply to be printed")
            seen.add(id(value))
            if isinstance(value, dict):
                put("{")
                for n, (k, v) in enumerate(value.items()):
                    put(", " if n else "")
                    self._build(k, parts, size, seen, depth + 1)
                    put(": ")
                    self._build(v, parts, size, seen, depth + 1)
                put("}")
            else:
                if isinstance(value, set) and not value:
                    put("set()")
                else:
                    opening, closing = {list: "[]", tuple: "()", set: "{}"}[type(value)]
                    put(opening)
                    for n, item in enumerate(value):
                        put(", " if n else "")
                        self._build(item, parts, size, seen, depth + 1)
                    put("," if isinstance(value, tuple) and len(value) == 1 else "")
                    put(closing)
            seen.discard(id(value))
        else:
            put(self._text(value, nested=True))

    def plain(self, value, depth=0):
        """Valeur rendue au client, en JSON : listes, dictionnaires à clés texte, valeurs simples."""
        if depth > 40:
            raise ScriptError("RecursionError", "the result nests too deeply")
        if isinstance(value, (str, int, float, bool, type(None))) and not (isinstance(value, float) and value != value):
            return value
        if isinstance(value, (list, tuple)):
            return [self.plain(v, depth + 1) for v in value]
        if isinstance(value, set):
            items = [self.plain(v, depth + 1) for v in value]
            try:
                return sorted(items)
            except TypeError:
                return items
        if isinstance(value, dict):
            return {k if isinstance(k, str) else self._text(k): self.plain(v, depth + 1) for k, v in value.items()}
        return self._text(value)

    def write(self, text):
        if self.output_len < MAX_OUTPUT * 2:
            self.output.append(text)
        else:
            self.output_cut += len(text)
        self.output_len += len(text)

    # ------------------------------------------------------------------ fonctions intégrées

    def _builtins(self):
        b = {}

        def define(name, kind=None):
            def register(fn):
                b[name] = Builtin(name, fn, kind)
                return fn
            return register

        def no_kwargs(name, kwargs, allowed=()):
            extra = set(kwargs) - set(allowed)
            if extra:
                raise ScriptError("TypeError", f"{name}() got an unexpected keyword argument '{sorted(extra)[0]}'")

        def arity(name, args, low, high):
            if not low <= len(args) <= high:
                raise ScriptError("TypeError", f"{name}() takes {low}" + (f" to {high}" if high != low else "") + " arguments")

        @define("print")
        def _print(args, kwargs):
            no_kwargs("print", kwargs, ("sep", "end"))
            sep, end = kwargs.get("sep", " "), kwargs.get("end", "\n")
            if not isinstance(sep, str) or not isinstance(end, str):
                raise ScriptError("TypeError", "sep and end must be text")
            pieces, size = [], len(end)
            for n, a in enumerate(args):
                text = self._text(a)
                size += len(text) + (len(sep) if n else 0)
                if size > MAX_STR:
                    raise ScriptError("MemoryError", f"text longer than {MAX_STR} characters")
                pieces.append(text)
            self.write(sep.join(pieces) + end)
            return None

        @define("len")
        def _len(args, kwargs):
            no_kwargs("len", kwargs)
            arity("len", args, 1, 1)
            if not isinstance(args[0], PLAIN) or isinstance(args[0], (int, float, bool, type(None))):
                raise ScriptError("TypeError", f"object of type '{_kind(args[0])}' has no len()")
            return len(args[0])

        @define("range")
        def _range(args, kwargs):
            no_kwargs("range", kwargs)
            arity("range", args, 1, 3)
            if not all(isinstance(a, int) and not isinstance(a, bool) for a in args):
                raise ScriptError("TypeError", "range() takes integers")
            return range(*args)

        def key_of(kwargs):
            return self._native(kwargs.get("key"))

        @define("sorted")
        def _sorted(args, kwargs):
            no_kwargs("sorted", kwargs, ("key", "reverse"))
            arity("sorted", args, 1, 1)
            return sorted(self._items(args[0]), key=key_of(kwargs), reverse=bool(kwargs.get("reverse", False)))

        def extreme(name, pick):
            def fn(args, kwargs):
                no_kwargs(name, kwargs, ("key", "default"))
                if not args:
                    raise ScriptError("TypeError", f"{name}() expected at least 1 argument")
                items = self._items(args[0]) if len(args) == 1 else list(args)
                if not items:
                    if "default" in kwargs:
                        return kwargs["default"]
                    raise ScriptError("ValueError", f"{name}() of an empty sequence")
                return pick(items, key=key_of(kwargs))
            return fn
        b["min"] = Builtin("min", extreme("min", min))
        b["max"] = Builtin("max", extreme("max", max))

        @define("sum")
        def _sum(args, kwargs):
            no_kwargs("sum", kwargs, ("start",))
            arity("sum", args, 1, 2)
            start = args[1] if len(args) > 1 else kwargs.get("start", 0)
            items = self._items(args[0])
            if not all(isinstance(x, (int, float)) for x in items + [start]):
                raise ScriptError("TypeError", "sum() adds numbers only (to join lists, use a loop and extend)")
            total = start
            for x in items:
                total = self._binop(ast.Add(), total, x)
            return total

        @define("any")
        def _any(args, kwargs):
            no_kwargs("any", kwargs)
            arity("any", args, 1, 1)
            return any(self._items(args[0]))

        @define("all")
        def _all(args, kwargs):
            no_kwargs("all", kwargs)
            arity("all", args, 1, 1)
            return all(self._items(args[0]))

        @define("enumerate")
        def _enumerate(args, kwargs):
            no_kwargs("enumerate", kwargs, ("start",))
            arity("enumerate", args, 1, 2)
            start = args[1] if len(args) > 1 else kwargs.get("start", 0)
            return list(enumerate(self._items(args[0]), start))

        @define("zip")
        def _zip(args, kwargs):
            no_kwargs("zip", kwargs)
            return list(zip(*[self._items(a) for a in args]))

        @define("reversed")
        def _reversed(args, kwargs):
            no_kwargs("reversed", kwargs)
            arity("reversed", args, 1, 1)
            return list(reversed(self._items(args[0])))

        @define("abs")
        def _abs(args, kwargs):
            arity("abs", args, 1, 1)
            return abs(args[0])

        @define("round")
        def _round(args, kwargs):
            no_kwargs("round", kwargs, ("ndigits",))
            arity("round", args, 1, 2)
            digits = args[1] if len(args) > 1 else kwargs.get("ndigits")
            return round(args[0]) if digits is None else round(args[0], digits)

        @define("divmod")
        def _divmod(args, kwargs):
            arity("divmod", args, 2, 2)
            return divmod(args[0], args[1])

        @define("str", str)
        def _str(args, kwargs):
            no_kwargs("str", kwargs)
            arity("str", args, 0, 1)
            return self._text(args[0]) if args else ""

        @define("repr")
        def _repr(args, kwargs):
            arity("repr", args, 1, 1)
            return self._text(args[0], nested=True)

        @define("int", int)
        def _int(args, kwargs):
            no_kwargs("int", kwargs, ("base",))
            arity("int", args, 0, 2)
            if not args:
                return 0
            if not isinstance(args[0], (str, int, float, bool)):
                raise ScriptError("TypeError", f"int() can't convert '{_kind(args[0])}'")
            return int(*args, **kwargs)

        @define("float", float)
        def _float(args, kwargs):
            arity("float", args, 0, 1)
            if args and not isinstance(args[0], (str, int, float, bool)):
                raise ScriptError("TypeError", f"float() can't convert '{_kind(args[0])}'")
            return float(*args)

        @define("bool", bool)
        def _bool(args, kwargs):
            arity("bool", args, 0, 1)
            return bool(args[0]) if args else False

        @define("list", list)
        def _list(args, kwargs):
            arity("list", args, 0, 1)
            return self._items(args[0]) if args else []

        @define("tuple", tuple)
        def _tuple(args, kwargs):
            arity("tuple", args, 0, 1)
            return tuple(self._items(args[0])) if args else ()

        @define("set", set)
        def _set(args, kwargs):
            arity("set", args, 0, 1)
            return set(self._items(args[0])) if args else set()

        @define("dict", dict)
        def _dict(args, kwargs):
            arity("dict", args, 0, 1)
            out = {}
            if args:
                source = args[0]
                if isinstance(source, dict):
                    out.update(source)
                else:
                    for pair in self._items(source):
                        k, v = self._items(pair)
                        out[k] = v
            out.update(kwargs)
            return out

        @define("isinstance")
        def _isinstance(args, kwargs):
            arity("isinstance", args, 2, 2)
            kinds = args[1] if isinstance(args[1], tuple) else (args[1],)
            types = []
            for k in kinds:
                if not isinstance(k, Builtin) or k.kind is None:
                    raise ScriptError("TypeError", "isinstance() takes str, int, float, bool, list, dict, set or tuple")
                types.append(k.kind)
            return isinstance(args[0], tuple(types))

        @define("type")
        def _type(args, kwargs):
            arity("type", args, 1, 1)
            for name in ("bool", "int", "float", "str", "list", "dict", "set", "tuple"):
                if type(args[0]) is b[name].kind:
                    return b[name]
            if args[0] is None:
                return "NoneType"
            return _kind(args[0])

        @define("chr")
        def _chr(args, kwargs):
            arity("chr", args, 1, 1)
            return chr(args[0])

        @define("ord")
        def _ord(args, kwargs):
            arity("ord", args, 1, 1)
            return ord(args[0])

        def raised(kind):
            def make(args, kwargs):
                text = " ".join(self._text(a) for a in args[:5])
                return Raised(kind, text[:1000])
            return make
        for name in EXCEPTIONS:
            b[name] = Builtin(name, raised(name))
        return b


STATEMENTS = {getattr(ast, n[2:]): f for n, f in vars(Interpreter).items() if n.startswith("s_") and hasattr(ast, n[2:])}
EXPRESSIONS = {getattr(ast, n[2:]): f for n, f in vars(Interpreter).items() if n.startswith("e_") and hasattr(ast, n[2:])}


def run(code, functions, timeout, describe=None, sleep=time.sleep):
    """Exécute un script : {"result", "output", "calls", "steps", "seconds"} ; en cas d'erreur, ScriptError avec
    l'interpréteur dans e.interpreter (sortie déjà produite)."""
    interpreter = Interpreter(functions, timeout, describe, sleep)
    started = time.monotonic()
    try:
        value = interpreter.plain(interpreter.run(code))
    except ScriptError as e:
        e.interpreter, e.seconds = interpreter, time.monotonic() - started
        raise
    except RecursionError:
        e = LimitError("RecursionError", "the script nests too deeply")
        e.interpreter, e.seconds = interpreter, time.monotonic() - started
        raise e
    return {"result": value, "output": "".join(interpreter.output), "calls": interpreter.calls,
            "steps": interpreter.steps, "seconds": round(time.monotonic() - started, 3)}
