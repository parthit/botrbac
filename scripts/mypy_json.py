"""A mypy plugin: JSON that was just parsed has to be checked before it is used.

typeshed says `json.loads` returns Any, so `json.loads(raw).get("x")` type-checks and then
fails at run time when a stored record, a settings file or another service's answer is valid
JSON of the wrong kind. Here it returns what it can return: an object, a list, a string, a
number, true, false or null. Code that wants an object uses `jsontext.json_object`, or
narrows with `isinstance`. tests/test_type_guards.py proves the plugin still bites.
"""

from collections.abc import Callable
from typing import Final

from mypy.plugin import CheckerPluginInterface, FunctionContext, MethodContext, Plugin
from mypy.types import AnyType, Instance, NoneType, Type, TypeOfAny, UnionType, get_proper_type

PARSERS: Final = frozenset({"json.loads", "json.load", "plistlib.loads", "plistlib.load"})
METHODS: Final = frozenset({"httpx._models.Response.json", "starlette.requests.Request.json"})


def _parsed(api: CheckerPluginInterface) -> Type:
    inner = AnyType(TypeOfAny.explicit)
    text = api.named_generic_type("builtins.str", [])
    return UnionType(
        [
            api.named_generic_type("builtins.dict", [text, inner]),
            api.named_generic_type("builtins.list", [inner]),
            text,
            api.named_generic_type("builtins.int", []),
            api.named_generic_type("builtins.float", []),
            NoneType(),
        ]
    )


def _function(ctx: FunctionContext) -> Type:
    return _parsed(ctx.api)


def _method(ctx: MethodContext) -> Type:
    given = get_proper_type(ctx.default_return_type)
    if isinstance(given, Instance) and given.args:  # Coroutine[Any, Any, <parsed>]
        return given.copy_modified(args=[*given.args[:-1], _parsed(ctx.api)])
    return _parsed(ctx.api)


class JsonPlugin(Plugin):
    def get_function_hook(self, fullname: str) -> Callable[[FunctionContext], Type] | None:
        return _function if fullname in PARSERS else None

    def get_method_hook(self, fullname: str) -> Callable[[MethodContext], Type] | None:
        return _method if fullname in METHODS else None


def plugin(version: str) -> type[Plugin]:
    return JsonPlugin
