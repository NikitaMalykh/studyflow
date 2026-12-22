from __future__ import annotations

import collections.abc
import inspect
import json
import re
import types
from dataclasses import dataclass, replace
from typing import Annotated, Any, Callable, Iterable, Literal, Union, get_args, get_origin, get_type_hints

from .common import _TOOL_ATTR, ToolRegistry, log


@dataclass(frozen=True)
class ToolSpec:
    """What `@tool` attaches to a function: its OpenAI schema and options."""

    name: str
    description: str
    parameters: dict[str, Any]
    timeout: float | None = None

    def schema(self) -> dict[str, Any]:
        """The entry for the OpenAI `tools` list."""
        function: dict[str, Any] = {"name": self.name, "parameters": self.parameters}
        if self.description:
            function["description"] = self.description
        return {"type": "function", "function": function}


def tool(
    func: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    timeout: float | None = None,
) -> Any:
    """Mark a function as a tool and derive its OpenAI schema from it.

    Parameter types come from annotations (str, int, float, bool, list[...],
    dict, Literal[...], X | None, Annotated[X, "description"]); descriptions
    come from the docstring's first part and its Google-style `Args:` section.
    `timeout` (seconds) overrides `aprocess(tool_timeout=...)` for this tool.

        @tool(timeout=600)
        def run_shell(command: str, cwd: str = ".") -> str:
            '''Run a shell command on the device.

            Args:
                command: The command line to run.
                cwd: Working directory.
            '''
    """

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(
            fn,
            _TOOL_ATTR,
            _build_spec(fn, name=name, description=description, timeout=timeout),
        )
        return fn

    return wrap(func) if func is not None else wrap


def _normalize_registry(registry: ToolRegistry | Iterable[Callable[..., Any]] | None) -> ToolRegistry:
    """{name: callable} from a registry dict or a list of tool functions."""
    if registry is None:
        return {}
    if isinstance(registry, dict):
        return dict(registry)
    tools: ToolRegistry = {}
    for handler in registry:
        spec = getattr(handler, _TOOL_ATTR, None)
        tools[spec.name if spec is not None else _callable_name(handler)] = handler
    return tools


def _resolve_schema(tools: ToolRegistry, tool_schema: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if tool_schema is None:
        return [_tool_spec(handler, name).schema() for name, handler in tools.items()]
    offered = {(entry.get("function") or {}).get("name") for entry in tool_schema}
    if unhandled := sorted(name for name in offered - set(tools) if name):
        log.warning("tool_schema offers tools with no handler: %s", ", ".join(unhandled))
    return list(tool_schema)


def _strict_tool(entry: dict[str, Any]) -> dict[str, Any]:
    """Copy of a `tools` entry whose function is strict, unless the entry says otherwise."""
    function = entry.get("function")
    if not isinstance(function, dict) or "strict" in function:
        return entry
    return {**entry, "function": {**function, "strict": True}}


def _tool_spec(handler: Callable[..., Any], name: str) -> ToolSpec:
    spec = getattr(handler, _TOOL_ATTR, None) or _build_spec(handler, name=name)
    return spec if spec.name == name else replace(spec, name=name)


def _callable_name(fn: Callable[..., Any]) -> str:
    return getattr(fn, "__name__", type(fn).__name__)


def _build_spec(
    fn: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    timeout: float | None = None,
) -> ToolSpec:
    summary, arg_docs = _parse_docstring(inspect.getdoc(fn))
    try:
        hints = get_type_hints(fn, include_extras=True)
    except Exception:  # unresolvable forward references
        hints = {}
    try:
        parameters = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        parameters = []

    properties: dict[str, Any] = {}
    required: list[str] = []
    open_ended = False
    for param in parameters:
        if param.kind is param.VAR_KEYWORD:
            open_ended = True
            continue
        if param.kind in (param.VAR_POSITIONAL, param.POSITIONAL_ONLY):
            continue
        prop = _json_schema(hints.get(param.name, Any))
        if param.name in arg_docs:
            prop.setdefault("description", arg_docs[param.name])
        if param.default is param.empty:
            required.append(param.name)
        elif param.default is not None and _jsonable(param.default):
            prop["default"] = param.default
        properties[param.name] = prop

    schema: dict[str, Any] = {"type": "object", "properties": properties, "required": required}
    if not open_ended:
        schema["additionalProperties"] = False
    return ToolSpec(
        name=name or _callable_name(fn),
        description=description or summary,
        parameters=schema,
        timeout=timeout,
    )


_JSON_TYPES: dict[Any, str] = {str: "string", int: "integer", float: "number", bool: "boolean"}
_ARRAY_TYPES = (list, tuple, set, frozenset, collections.abc.Sequence, collections.abc.Iterable)
_OBJECT_TYPES = (dict, collections.abc.Mapping)


def _json_schema(annotation: Any) -> dict[str, Any]:
    """JSON schema for a parameter annotation; {} (anything) when unknown."""
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        schema = _json_schema(args[0])
        notes = [note for note in args[1:] if isinstance(note, str)]
        if notes:
            schema["description"] = " ".join(notes)
        return schema
    if origin in (Union, types.UnionType):
        options = [arg for arg in args if arg is not type(None)]
        if len(options) == 1:
            return _json_schema(options[0])
        return {"anyOf": [_json_schema(option) for option in options]}
    if origin is Literal:
        schema = {"enum": list(args)}
        kinds = {_JSON_TYPES.get(type(arg)) for arg in args}
        if len(kinds) == 1 and None not in kinds:
            schema["type"] = kinds.pop()
        return schema
    if annotation in _JSON_TYPES:
        return {"type": _JSON_TYPES[annotation]}
    container = origin or annotation
    if container in _ARRAY_TYPES:
        return {"type": "array", "items": _json_schema(args[0])} if args else {"type": "array"}
    if container in _OBJECT_TYPES:
        return {"type": "object"}
    return {}


def _jsonable(value: Any) -> bool:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return False
    return True


_DOC_SECTION = re.compile(r"^(Args|Arguments|Parameters|Params|Returns?|Raises|Yields?|Examples?|Notes?|See Also):\s*$")
_DOC_ARG = re.compile(r"^\*{0,2}(\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$")
_DOC_ARG_SECTIONS = ("args", "arguments", "parameters", "params")


def _parse_docstring(doc: str | None) -> tuple[str, dict[str, str]]:
    """The text before the first section, and the Google-style `Args:` entries."""
    description: list[str] = []
    arguments: dict[str, str] = {}
    section: str | None = None
    current: str | None = None
    entry_indent: int | None = None
    for line in (doc or "").splitlines():
        if header := _DOC_SECTION.match(line):
            section, current, entry_indent = header.group(1).lower(), None, None
            continue
        if section is None:
            description.append(line)
            continue
        if section not in _DOC_ARG_SECTIONS or not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        entry = _DOC_ARG.match(line.strip())
        if entry and (entry_indent is None or indent <= entry_indent):
            entry_indent = indent
            current = entry.group(1)
            arguments[current] = entry.group(2).strip()
        elif current is not None:
            arguments[current] = f"{arguments[current]} {line.strip()}".strip()
    return "\n".join(description).strip(), arguments
