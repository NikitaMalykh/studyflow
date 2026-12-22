from datetime import UTC, datetime

import pytest
from studyflow.core.config import Settings
from studyflow.planner.draft import PlannerDraft
from studyflow.planner.model import PlannerState, Profile


@pytest.fixture
def now():
    return datetime(2026, 1, 5, 8, tzinfo=UTC)


@pytest.fixture
def draft():
    return PlannerDraft(PlannerState(Profile("UTC")), Settings(llm_mode="fake", solver_wait_max=4))
