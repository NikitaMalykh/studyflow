from dataclasses import replace
from datetime import timedelta

from studyflow.solver.cancel import CancelToken
from studyflow.solver.solve import plan
from studyflow.solver.verify import verify


def test_precedence_and_busy_window(draft, now):
    draft.add_event("Class", "08:00", "09:00", date=now.date(), now=now)
    deadline = now + timedelta(hours=5)
    for i in range(2):
        draft.add_task(
            title=f"T{i}", duration_min=60, now=now, after=[1] if i else [], deadline=deadline, late_allowed=False
        )
    problem = draft.problem(now, draft.settings)
    result = plan(problem, CancelToken())
    assert result.status == "ok" and not verify(problem, result)
    assert result.stats["phase1"]["status"] == "OPTIMAL"
    assert result.stats["phase2_state"] == "ok"
    first, second = result.items
    assert (first.task, second.task) == (1, 2)
    assert now + timedelta(hours=1) <= first.start < first.end <= second.start < second.end <= deadline
    assert first.end - first.start == second.end - second.start == timedelta(hours=1)
    assert verify(problem, replace(result, items=(first, replace(second, start=first.start, end=first.end))))
    draft.apply_solution(problem, result, now=now, turn_id=None)
    assert draft.commit().schedule.items == result.items


def test_impossible_deadline(draft, now):
    draft.add_task(
        title="Impossible", duration_min=120, now=now, deadline=now + timedelta(minutes=30), late_allowed=False
    )
    problem = draft.problem(now, draft.settings)
    result = plan(problem, CancelToken())
    assert result.status == "ok" and not result.items
    assert result.unscheduled and not verify(problem, result)


def test_solver_cancellation(draft, now):
    token = CancelToken()
    token.set()
    result = plan(draft.problem(now, draft.settings), token)
    assert result.failure == "cancelled"
