import json
from datetime import timedelta
from pathlib import Path

import pytest
from studyflow.planner.calendar import wall_moment
from studyflow.planner.draft import DraftError
from studyflow.planner.lang import LangError
from studyflow.planner.tools import TOOL_NAMES, ToolSession, clean_args


def test_tool_contract(draft, now):
    session = ToolSession(draft, draft.settings, None, now=now)
    expected = json.loads((Path(__file__).parents[1] / "fixtures/tools.json").read_text())
    actual = {name: fn.__llm_tool__.schema() for name, fn in session.tools.items()}
    assert list(actual) == list(expected) == list(TOOL_NAMES)
    assert actual == expected
    assert clean_args({"items": [1, True]}) == {"items": [1, True]}


def test_task_lifecycle(draft, now):
    assert draft.commit() is None
    draft.add_task(title="Read", duration_min=60, now=now)
    draft.update_task(1, title="Read chapter", now=now)
    draft.log_progress(1, 30, now=now)
    assert draft.tasks[1].done_min == 30
    draft.complete_task(1, now=now)
    assert draft.tasks[1].status == "done"
    draft.delete_tasks([1], now=now)
    assert not draft.tasks
    draft.restore_tasks([1], now=now)
    assert draft.tasks[1].title == "Read chapter"
    assert draft.commit().base_revision == 0


def test_cycle_rejected_without_state_change(draft, now):
    draft.add_task(title="One", duration_min=30, now=now)
    draft.add_task(title="Two", duration_min=30, after=[1], now=now)
    before = draft.state()
    with pytest.raises(DraftError):
        draft.update_task(1, after=[2], now=now)
    assert draft.state() == before


def test_invalid_ast(draft):
    with pytest.raises(LangError):
        draft.add_rule({"op": "unknown"})
    assert not draft.rules


def test_recurring_event_exception(draft, now):
    draft.add_event("Lecture", "09:00", "10:00", weekdays=[1], now=now)
    day = now.date()
    assert draft.events[1].applies(day)
    draft.skip_events([1], [day])
    assert not draft.events[1].applies(day)
    assert draft.events[1].applies(day + timedelta(days=7))


def test_timezone_boundary(now):
    assert wall_moment("Europe/Moscow", now.date(), 0) == now - timedelta(hours=11)
    assert wall_moment("UTC", now.date(), 1440) == now + timedelta(hours=16)
