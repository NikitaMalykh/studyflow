from __future__ import annotations

import functools
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Final

from ..draft import RuleResult
from ..lang import FORMULA_DOC, RULE_DOC
from ..values import optional, parse_bool, parse_id, parse_ids, parse_weight
from .arguments import _named, _node
from .common import _EDIT, _WARNINGS_MAX

if TYPE_CHECKING:
    from .session import ToolSession


# инструменты

_ADD_RULE_DESCRIPTION: Final = (
    "Add a schedule rule: a constraint or a wish about WHEN tasks may be scheduled (days, hours, limits, order); returns its id (R3). "
    "An error names the path to the wrong node: fix it and call again.\n" + RULE_DOC
)
_SET_GRADING_DESCRIPTION: Final = (
    "Set the formula of the final score of a subject (its grading scheme) or erase it (clear=true); the schedule places tasks so that "
    "the value of the formula is as large as possible. An error names the path to the wrong node: fix it and call again.\n"
    + FORMULA_DOC
)


def rule_tools(session: ToolSession) -> tuple[Callable[..., Any], ...]:
    draft = session.draft
    edit = functools.partial(session._register, _EDIT)

    @edit(description=_ADD_RULE_DESCRIPTION)
    async def add_rule(rule: dict, hard: bool = True, weight: int | None = None) -> dict[str, Any]:
        """Add a schedule rule.

        Args:
            rule: The rule — a JSON object with an "op" field (grammar is in the tool description)
            hard: true — must never be broken; false — a wish the schedule tries to satisfy
            weight: Importance of the wish, 1–10 (default 5); only with hard=false
        """
        result = draft.add_rule(
            _node(rule, "rule"),
            hard=True if hard is None else parse_bool(hard, "hard"),
            weight=optional(parse_weight, weight, "weight"),
        )
        return _rule_core(result)

    @edit()
    async def update_rule(
        id: str, enabled: bool | None = None, hard: bool | None = None, weight: int | None = None
    ) -> dict[str, Any]:
        """Enable, disable, soften or harden a rule, or change its weight. The rule itself cannot be edited: delete it and add a new one.

        Args:
            id: Rule id, e.g. R3
            enabled: true — the rule applies, false — switched off (stays in the list)
            hard: true — must never be broken, false — a wish
            weight: Importance of the wish, 1–10
        """
        result = draft.update_rule(
            parse_id(id, "R", "id"),
            enabled=optional(parse_bool, enabled, "enabled"),
            hard=optional(parse_bool, hard, "hard"),
            weight=optional(parse_weight, weight, "weight"),
        )
        return _rule_core(result)

    @edit()
    async def delete_rules(ids: list[str]) -> dict[str, Any]:
        """Delete rules permanently (cannot be undone). Pass several rules in ONE call.

        Deleting two or more tasks, rules or events in one turn is confirmed by the user.

        Args:
            ids: Rule ids, e.g. ["R1", "R2"]
        """
        result = draft.delete_rules(parse_ids(ids, "R", "ids"))
        named, more = _named("R", ((rule.num, rule.text or str(rule.spec.get("op", ""))) for rule in result.rules))
        core: dict[str, Any] = {"ok": True, "deleted": named}
        if more:
            core["deleted_more"] = more
        return core

    return add_rule, update_rule, delete_rules


def _rule_core(result: RuleResult) -> dict[str, Any]:
    """Результат `add_rule` / `update_rule`: идентификатор, текст, который строит сервер, мягкость и предупреждения."""
    rule = result.rule
    core: dict[str, Any] = {"ok": True, "id": f"R{result.num}", "text": rule.text or str(rule.spec.get("op", ""))}
    core["hard"] = rule.hard
    if not rule.hard:
        core["weight"] = rule.weight
    if not rule.enabled:
        core["enabled"] = False
    if not result.changed:
        core["changed"] = False
    elif not result.created and result.fields:
        core["fields"] = list(result.fields)
    if result.warnings:
        core["warnings"] = list(result.warnings[:_WARNINGS_MAX])
    return core
