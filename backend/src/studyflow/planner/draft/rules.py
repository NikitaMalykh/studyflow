from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from ..checks import ModelError, check_bool, check_int
from ..lang import check_order_cycle, check_rule, check_soft, rule_text, selector_warnings
from ..limits import RULE_WEIGHT_DEFAULT, RULE_WEIGHT_MAX, RULE_WEIGHT_MIN
from ..model import Rule
from .results import DeleteRulesResult, DraftError, RuleResult
from .validation import _bad


class RuleOperations:
    def _weight(self, weight: int | None) -> int:
        if weight is None:
            return RULE_WEIGHT_DEFAULT
        value = check_int("weight", weight)
        if not RULE_WEIGHT_MIN <= value <= RULE_WEIGHT_MAX:
            raise _bad("weight", f"допустимо от {RULE_WEIGHT_MIN} до {RULE_WEIGHT_MAX}; получено {value}")
        return value

    def add_rule(self, node: Any, *, hard: bool = True, weight: int | None = None) -> RuleResult:
        """Добавить правило: дерево проверяет `lang.check_rule` (ошибки — `LangError`), текст строит сервер."""
        hard = check_bool("hard", hard)
        weight_value = self._weight(weight)
        if len(self._rules) >= self._settings.max_rules:
            raise DraftError(
                f"достигнут предел {self._settings.max_rules} правил: удалите ненужные (delete_rules)",
                code="limit_rules",
            )
        num = self._next_id("next_rule", "правил")
        ctx = self._context()
        spec = check_rule(node, ctx, hard=hard)
        warnings = tuple(selector_warnings(spec, ctx))
        rule = Rule(
            num=num, spec=spec, hard=hard, weight=weight_value, enabled=True, text=rule_text(spec, self._titles())
        )
        self._rules[num] = rule
        self._profile = replace(self._profile, next_rule=num + 1)
        self._touch()
        return RuleResult(num=num, rule=rule, created=True, warnings=warnings)

    def update_rule(
        self, num: int, *, enabled: bool | None = None, hard: bool | None = None, weight: int | None = None
    ) -> RuleResult:
        """Включить, выключить, смягчить или ужесточить правило, поменять вес; само дерево не меняется.

        Мягким правило с временем суток быть не может (`LangError`); включение и ужесточение проверяют цикл
        порядка с остальными жёсткими `order` и зависимостями задач.
        """
        rule = self._rule_ref(num)
        if enabled is None and hard is None and weight is None:
            raise DraftError("не передано ни одного поля для изменения: enabled, hard или weight", code="empty_update")
        updated = replace(
            rule,
            enabled=rule.enabled if enabled is None else check_bool("enabled", enabled),
            hard=rule.hard if hard is None else check_bool("hard", hard),
            weight=rule.weight if weight is None else self._weight(weight),
        )
        if updated == rule:
            return RuleResult(num=num, rule=rule, changed=False)
        if not updated.hard:
            check_soft(updated)
        if updated.enabled and updated.hard and not (rule.enabled and rule.hard):
            check_order_cycle(updated.spec, self._context(exclude_rule=num))
        names = tuple(name for name in ("enabled", "hard", "weight") if getattr(rule, name) != getattr(updated, name))
        self._rules[num] = updated
        if _rule_effect(rule) != _rule_effect(updated):
            self._touch()
        return RuleResult(num=num, rule=updated, fields=names)

    def delete_rules(self, nums: Iterable[int]) -> DeleteRulesResult:
        """Удалить правила насовсем (в отличие от задач, восстановления нет)."""
        if isinstance(nums, str | bytes) or not isinstance(nums, Iterable):
            raise ModelError(f"ids: ожидался список номеров, получено {nums!r}")
        unique = list(dict.fromkeys(check_int("ids[]", num, 1) for num in nums))
        if not unique:
            raise DraftError("список ids пуст: назовите правила для удаления", code="empty_list", field="ids")
        victims = tuple(self._rule_ref(num, "ids") for num in unique)
        for rule in victims:
            del self._rules[rule.num]
        if any(rule.enabled for rule in victims):
            self._touch()
        return DeleteRulesResult(deleted=tuple(rule.num for rule in victims), rules=victims)


# модульные помощники


def _rule_effect(rule: Rule) -> tuple[Any, ...]:
    """Что в правиле влияет на решение: у выключенного — ничего, вес — только у мягкого."""
    if not rule.enabled:
        return (False,)
    return (True, rule.spec, rule.hard, None if rule.hard else rule.weight)
