import asyncio
import json
import os
from contextlib import aclosing
from dataclasses import replace
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from studyflow.core.app import create_app
from studyflow.core.config import Settings
from studyflow.core.migrate import migrate
from studyflow.llm.client import FakeLLM
from studyflow.storage.models import TurnRecord
from studyflow.storage.store import PgStore, PlannerConflict


@pytest.fixture
def settings():
    url = os.getenv("STUDYFLOW_TEST_URL")
    if not url:
        pytest.skip("Run scripts/test.sh to start an isolated test database")
    target = urlparse(url)
    assert target.hostname == "127.0.0.1" and target.path == "/studyflow_test"
    return Settings(database_url=url, llm_mode="fake", planner_enabled=True)


async def test_transaction_conflict_and_reconnect(settings, draft, now):
    user = str(uuid4())
    store = await PgStore.connect(settings.database_url, settings=settings)
    try:
        await migrate(store.pool)
        assert await migrate(store.pool) == []
        draft.add_task(title="A", duration_min=60, now=now)
        record = TurnRecord(
            str(uuid4()), user, str(uuid4()), "done", "test", (), "answer", "fake", None, planner=draft.commit()
        )
        saved = await store.commit_turn(record)
        assert len(saved) == 2
        assert await store.commit_turn(record) == saved
        stale = replace(record, turn_id=str(uuid4()), client_msg_id=str(uuid4()))
        with pytest.raises(PlannerConflict):
            await store.commit_turn(stale)
        assert await store.find_turn_by_client_id(user, stale.client_msg_id) is None
    finally:
        await store.close()

    store = await PgStore.connect(settings.database_url, settings=settings)
    try:
        assert (await store.load_planner(user)).tasks[1].title == "A"
        assert not (await store.load_planner(str(uuid4()))).tasks
        page = await store.history_page(user, 2**63 - 1, 10)
        assert len(page.messages) == 2
    finally:
        await store.close()


async def _frames(subscriber):
    async with aclosing(subscriber.stream()) as stream:
        async for chunk in stream:
            for frame in chunk.decode().split("\n\n"):
                if frame.startswith("event: "):
                    event, data = frame.split("\ndata: ", 1)
                    yield event[7:], json.loads(data)


async def _turn(client, frames, text, accept=None):
    response = await client.post("/chat/turns", headers={"X-Client-Msg-Id": str(uuid4())}, files={"text": (None, text)})
    assert response.status_code == 202, response.text
    info = response.json()
    assert {"turn_id", "client_msg_id", "state", "user_message"} == info.keys()
    turn_id = info["turn_id"]
    events = []
    async with asyncio.timeout(45):
        async for event, body in frames:
            if body.get("turn_id") != turn_id:
                continue
            events.append(event)
            if event == "turn_start" and text == "/slow":
                reply = await client.post("/chat/cancel", json={"turn_id": turn_id})
                assert reply.json() == {"ok": True}
            if event == "confirm":
                assert accept is not None
                reply = await client.post(
                    "/chat/confirm",
                    json={
                        "turn_id": turn_id,
                        "confirm_id": body["confirm_id"],
                        "accept": accept,
                    },
                )
                assert reply.json() == {"ok": True}
            if event == "turn_end":
                assert body["status"] == ("cancelled" if text == "/slow" else "done"), body
                assert events[0] == "turn_start"
                if accept is not None:
                    assert "confirm" in events and "confirm_end" in events
                if text == "/plan":
                    assert "delta" in events and "activity" in events
                return
    pytest.fail("SSE stream closed before turn_end")


async def test_fake_llm_api_and_sse(settings):
    app = create_app(settings, llm=FakeLLM(delay=0.01))
    user = str(uuid4())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/internal/"
        ) as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/plan")).status_code == 401
            client.headers.update({"X-Internal-Token": settings.internal_token, "X-User-Id": user})
            subscriber = await app.state.manager.subscribe(user)
            async with aclosing(_frames(subscriber)) as frames:
                first, hello = await anext(frames)
                assert first == "hello" and "plan" in hello
                await _turn(client, frames, "/plan")
                view = (await client.get("/plan")).json()
                assert len(view["tasks"]) == 2 and view["schedule"]
                await _turn(client, frames, "/clear", accept=False)
                assert len((await client.get("/plan")).json()["tasks"]) == 2
                await _turn(client, frames, "/clear", accept=True)
                assert not (await client.get("/plan")).json()["tasks"]
                await _turn(client, frames, "/slow")
