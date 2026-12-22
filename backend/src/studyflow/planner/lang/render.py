from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from .scalars import ScalarError, format_fraction, format_weekdays, parse_number

_TITLE_MAX: Final = 30
_SYMBOLS: Final = {">=": "≥", "<=": "≤", ">": ">", "<": "<", "==": "=", "!=": "≠"}


def _plural_tasks(count: int) -> str:
    return "задачи" if count % 10 == 1 and count % 100 != 11 else "задач"


def _number(value: Any) -> str:
    try:
        return format_fraction(parse_number(value), digits=12)
    except ScalarError:
        return "?"


def _title(text: Any) -> str:
    line = " ".join(str(text).split()).replace("|", "/")
    return line if len(line) <= _TITLE_MAX else line[: _TITLE_MAX - 1] + "…"


def _task(ref: Any, titles: Mapping[int, str] | None) -> str:
    """`T7` или `T7 «Название»`, если название известно."""
    text = str(ref)
    try:
        number = int(text[1:])
    except ValueError:
        return text
    name = None if titles is None else titles.get(number)
    return f"{text} «{_title(name)}»" if name else text


def _selection(selector: Any, titles: Mapping[int, str] | None) -> str:
    if not isinstance(selector, Mapping) or not selector:
        return ""
    parts = []
    if selector.get("ids"):
        parts.append(", ".join(_task(ref, titles) for ref in selector["ids"]))
    if selector.get("course"):
        parts.append(f"предмет {selector['course']}")
    if selector.get("kind"):
        parts.append(f"вид {selector['kind']}")
    return ", ".join(parts)


def _when(node: Mapping[str, Any]) -> str:
    """Дни и часы правила: `сб, вс, 08:00–12:00`; даты — как в ISO."""
    parts = []
    if node.get("weekdays"):
        parts.append(format_weekdays(node["weekdays"]))
    if node.get("dates"):
        parts.append(", ".join(node["dates"]))
    low, high = node.get("date_from"), node.get("date_to")
    if low and high:
        parts.append(f"с {low} по {high}")
    elif low:
        parts.append(f"с {low}")
    elif high:
        parts.append(f"по {high}")
    if node.get("time_from") or node.get("time_to"):
        parts.append(f"{node.get('time_from', '00:00')}–{node.get('time_to', '24:00')}")
    return ", ".join(parts)


def _with(text: str, selection: str, when: str = "") -> str:
    """`text (selection): when` без лишних знаков."""
    out = f"{text} ({selection})" if selection else text
    return f"{out}: {when}" if when else out


def rule_text(spec: Mapping[str, Any], titles: Mapping[int, str] | None = None) -> str:
    """Описание канонического правила одной строкой; `titles` — названия задач `{номер: название}` (необязательно)."""
    op = spec.get("op") if isinstance(spec, Mapping) else None
    selection = _selection(spec.get("tasks"), titles) if isinstance(spec, Mapping) else ""
    if op == "no_work":
        return _with("не заниматься", selection, _when(spec))
    if op == "only_work":
        return _with("заниматься только", selection, _when(spec))
    if op == "max_hours_per_day":
        return _with(f"не больше {_number(spec['hours'])} ч в день", selection, _when(spec))
    if op == "max_tasks_per_day":
        limit = int(spec["limit"])
        return _with(f"не больше {limit} {_plural_tasks(limit)} в день", selection, _when(spec))
    if op == "max_hours_per_week":
        inside = "; ".join(part for part in (selection, "первая неделя — с сегодняшнего дня") if part)
        return f"не больше {_number(spec['hours'])} ч в неделю ({inside})"
    if op == "order":
        return f"{_task(spec['then'], titles)} начинать после окончания {_task(spec['first'], titles)}"
    if op == "pin":
        return f"{_task(spec['task'], titles)} начинать ровно {spec['start']}"
    if op in ("all_of", "any_of"):
        parts = [_nested(item, titles) for item in spec["rules"]]
        return "все сразу: " + "; ".join(parts) if op == "all_of" else "одно из: " + " или ".join(parts)
    if op == "if":
        text = f"если {formula_text(spec['cond'])}, то {_nested(spec['then'], titles)}"
        return text if spec.get("else") is None else f"{text}, иначе {_nested(spec['else'], titles)}"
    return f"правило {op}" if isinstance(op, str) else "правило"


def _nested(spec: Mapping[str, Any], titles: Mapping[int, str] | None) -> str:
    """Вложенное правило в скобках: у простых тоже есть двоеточия и запятые, без скобок ветви сливаются."""
    return f"({rule_text(spec, titles)})"


# числа и условия

_PREC_ADD: Final = 1
_PREC_MUL: Final = 2
_PREC_ATOM: Final = 3


def formula_text(spec: Any) -> str:
    """Описание канонической формулы (числа) или условия одной строкой: `min(баллы (вид lab), 40) + 5`."""
    return _expr(spec, 0)


def _wrap(text: str, own: int, need: int) -> str:
    return f"({text})" if own < need else text


def _expr(node: Any, need: int) -> str:
    if not isinstance(node, Mapping):
        text = _number(node)
        return f"({text})" if text.startswith("-") and need > 0 else text
    op = node.get("op")
    selection = _selection(node.get("tasks"), None)
    suffix = f" ({selection})" if selection else ""
    if op == "points":
        return f"баллы{suffix}"
    if op == "count":
        return f"число зачтённых{suffix}"
    if op == "total":
        return f"всего задач{suffix}"
    if op == "total_points":
        return f"максимум баллов{suffix}"
    if op == "hours":
        when = _when(node)
        inside = "; ".join(part for part in (selection, when) if part)
        return f"часы работы ({inside})" if inside else "часы работы"
    if op in ("add", "mul"):
        sign, own = (" + ", _PREC_ADD) if op == "add" else (" · ", _PREC_MUL)
        return _wrap(sign.join(_expr(arg, own) for arg in node["args"]), own, need)
    if op in ("sub", "div"):
        sign, own = (" − ", _PREC_ADD) if op == "sub" else (" / ", _PREC_MUL)
        left, right = node["args"]
        return _wrap(f"{_expr(left, own)}{sign}{_expr(right, own + 1)}", own, need)
    if op in ("min", "max"):
        return f"{op}({', '.join(_expr(arg, 0) for arg in node['args'])})"
    if op in ("floor", "ceil", "round"):
        name = {"floor": "окр.вниз", "ceil": "окр.вверх", "round": "окр"}[op]
        return f"{name}({_expr(node['arg'], 0)})"
    if op == "if":
        return f"(если {_expr(node['cond'], 0)}, то {_expr(node['then'], 0)}, иначе {_expr(node['else'], 0)})"
    if op == "step":
        steps = ", ".join(f"≥{_expr(t, _PREC_ATOM)} → {_expr(v, 0)}" for t, v in node["levels"])
        below = _expr(node["below"], 0) if node.get("below") is not None else "0"
        return f"ступени({_expr(node['x'], 0)}: {steps}; ниже — {below})"
    if op == "piecewise":
        points = ", ".join(f"({_expr(x, 0)}; {_expr(y, 0)})" for x, y in node["points"])
        return f"ломаная({_expr(node['x'], 0)}: {points})"
    if op in _SYMBOLS:
        left, right = node["args"]
        return f"{_expr(left, _PREC_ADD)} {_SYMBOLS[op]} {_expr(right, _PREC_ADD)}"
    if op in ("and", "or"):
        word = " и " if op == "and" else " или "
        return "(" + word.join(_expr(arg, 0) for arg in node["args"]) + ")"
    if op == "not":
        return f"не ({_expr(node['arg'], 0)})"
    if op in ("scheduled", "done"):
        return f"{node['task']} {'в расписании' if op == 'scheduled' else 'зачтена'}"
    return f"?{op}" if isinstance(op, str) else "?"
