"""Which kinds of record the code writes to the store, read from the code itself.

`written_families()` finds every write (`store.set(...)`, `store.hset(...)`, ...) in
src/scoped_drive_mcp and works out how its key starts: `bridge:inbox:*`, `items:index`.
tests/test_account_erase.py compares that with what it seeds, so a new kind of record
fails there until someone has shown that deleting an account deletes it.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "scoped_drive_mcp"
WRITES = {"set", "hset", "lpush", "incr", "set_if_absent", "replace_list", "log_row"}
# Methods that hand their first argument on to a write.
PASS_ON = {"_push_once", "_add_bytes", "_put_refreshed", "_put", "once"}
STORES = ("store", "kv", "_kv")


class _Module:
    def __init__(self, path: Path) -> None:
        self.name = str(path.relative_to(SRC))
        self.tree = ast.parse(path.read_text(encoding="utf-8"))
        self.functions: dict[str, ast.FunctionDef] = {}
        self.constants: dict[str, ast.expr] = {}
        self.parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
            if isinstance(node, ast.FunctionDef):
                self.functions[node.name] = node
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                self.constants[node.targets[0].id] = node.value

    def function_of(self, node: ast.AST) -> ast.FunctionDef | None:
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, ast.FunctionDef):
                return node
        return None


MODULES = [_Module(path) for path in sorted(SRC.rglob("*.py"))]
_CONSTANTS: dict[str, ast.expr] = {}
_FUNCTIONS: dict[str, tuple[_Module, ast.FunctionDef]] = {}
for _m in MODULES:
    _CONSTANTS.update(_m.constants)
    _FUNCTIONS.update({name: (_m, fn) for name, fn in _m.functions.items()})


def _text(
    node: ast.expr | None, module: _Module, where: ast.FunctionDef | None, deep: int = 0
) -> str:
    """The key as text, with `*` for what is only known when it runs."""
    if node is None or deep > 6:
        return "*"
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            _text(
                part.value if isinstance(part, ast.FormattedValue) else part, module, None, deep + 1
            )
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _text(node.left, module, where, deep + 1) + _text(
            node.right, module, where, deep + 1
        )
    if isinstance(node, ast.Name):
        if where is not None:
            for inner in ast.walk(where):
                if isinstance(inner, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == node.id for t in inner.targets
                ):
                    return _text(inner.value, module, where, deep + 1)
        found = module.constants.get(node.id) or _CONSTANTS.get(node.id)
        return _text(found, module, None, deep + 1) if found is not None else "*"
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            return _text(node.func.value, module, where, deep + 1)
        name = (
            node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        )
        if name in module.functions:
            home, fn = module, module.functions[name]
        elif name in _FUNCTIONS and name.startswith("_"):
            home, fn = _FUNCTIONS[name]
        else:
            return "*"
        for inner in ast.walk(fn):
            if isinstance(inner, ast.Return):
                return _text(inner.value, home, fn, deep + 1)
    return "*"


def _family(key: str) -> str:
    head = key.partition("*")[0].partition("{")[0]
    return head if head == key else head + "*"


def lasting_families() -> dict[str, set[str]]:
    """Family -> the functions that write it so that it stays: a text without an expiry, a
    field of a hash, a list row where nothing trims the list."""
    found: dict[str, set[str]] = {}
    for module in MODULES:
        for node in ast.walk(module.tree):
            func = node.func if isinstance(node, ast.Call) else None
            if not isinstance(node, ast.Call) or not isinstance(func, ast.Attribute):
                continue
            if func.attr not in ("set", "hset", "lpush") or module.name.startswith("store/change"):
                continue
            if ast.unparse(func.value).split(".")[-1] not in STORES or not node.args:
                continue
            if func.attr == "set" and (len(node.args) > 2 or node.keywords):
                continue
            where = module.function_of(node)
            if func.attr == "lpush" and where is not None and "ltrim(" in ast.unparse(where):
                continue
            family = _family(_text(node.args[0], module, where))
            found.setdefault(family, set()).add(f"{module.name}:{where.name if where else ''}")
    return found


def written_families() -> tuple[set[str], set[str]]:
    """(the families, the places whose key could not be worked out)."""
    families: set[str] = set()
    unknown: set[str] = set()
    for module in MODULES:
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            if module.name == "store/change.py":
                continue  # writes what its callers name: they are counted
            if isinstance(func, ast.Name) and func.id in ("log_row", "change_key", "change_field"):
                args = node.args[1:2]
            elif isinstance(func, ast.Name) and func.id == "log_rows":
                args = []  # its keys are inside the rows: HELPERS says what they are
            elif not isinstance(func, ast.Attribute):
                continue
            elif (
                (
                    func.attr in PASS_ON
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "self"
                )
                or func.attr in WRITES
                and ast.unparse(func.value).split(".")[-1] in STORES
            ):
                args = node.args[:1]
            else:
                continue
            where = module.function_of(node)
            key = _text(args[0], module, where) if args else "*"
            family = _family(key)
            if family == "*":
                unknown.add(f"{module.name}:{where.name if where else ''}")
            else:
                families.add(family)
    return families, unknown
