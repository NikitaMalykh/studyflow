import asyncio

import pytest
from studyflow.llm.client import FakeLLM
from studyflow.llm.errors import ToolArgumentError
from studyflow.llm.tools import _parse_arguments
from studyflow.planner.tools import ToolSession
from studyflow.solver.runner import ThreadRunner


def test_invalid_tool_payload():
    with pytest.raises(ToolArgumentError):
        _parse_arguments("[]")


async def test_fake_plan_executes_registered_tools(draft, now):
    runner = ThreadRunner.from_settings(draft.settings)
    try:
        session = ToolSession(draft, draft.settings, runner, now=now)
        llm = FakeLLM(delay=0, clock=lambda: now)
        chunks = [c async for c in llm.aprocess([{"role": "user", "content": "/plan"}], **session.llm_options())]
        assert chunks[-1]["done_reason"] == "stop"
        assert any(c["message"].get("content") for c in chunks[:-1])
        await session.settle()
        assert len(draft.tasks) == 2
        assert draft.schedule is not None
    finally:
        await runner.close()


async def test_stream_cancellation():
    cancel = asyncio.Event()
    llm = FakeLLM(delay=0.01)
    chunks = []
    async for chunk in llm.aprocess([{"role": "user", "content": "/slow"}], cancel=cancel):
        chunks.append(chunk)
        cancel.set()
    assert chunks[-1]["done_reason"] == "cancelled"
