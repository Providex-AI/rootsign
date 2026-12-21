"""A session closes after the calls still running in it, then admits no more (ADR-016 amendment).

A record written after a session's close lands after its seal, where it reads
as tampering. Re-testing a design partner's quickstart on 0.6.0 found four ways
to do it with no edit at all: a task started inside the session, a tool bound
with `session_context=`, a call still running when the block ended, and
`record_decision()` on a kept `ctx`. The close now stops new calls, waits up to
`ROOTSIGN_SESSION_CLOSE_TIMEOUT` for running ones, and counts any still running
after that as missing, so the session verifies INCOMPLETE rather than TAMPERED.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from uuid import uuid4

import pytest

import rootsign
from rootsign.errors import (
    HiTLUnsupportedBackendError,
    RecordPersistenceError,
    SessionClosedError,
)
from rootsign.sdk import facade
from rootsign.sdk.chain import verify_session_local
from rootsign.sdk.context import SessionContext
from rootsign.sdk.jsonl_client import JsonlIngestClient
from rootsign.verdict import Verdict


@pytest.fixture(autouse=True)
def _settings_read_per_call():
    # Without init(), each session reads ROOTSIGN_SESSION_CLOSE_TIMEOUT when it closes.
    facade._reset_init_config()
    yield
    facade._reset_init_config()


@pytest.fixture
def client(tmp_path):
    return JsonlIngestClient(data_dir=tmp_path)


def _session(client):
    return rootsign.session(agent_id=uuid4(), client=client)


def _lines(client, ctx) -> list[dict]:
    path = client._session_path(str(ctx.session_id))
    return [json.loads(line) for line in path.read_text().splitlines()]


def _events(client, ctx) -> list[str]:
    return [line["event_type"] for line in _lines(client, ctx)]


def _verify(client, ctx):
    return verify_session_local(str(client._session_path(str(ctx.session_id))), require_seal=True)


def _assert_sealed(client, ctx) -> None:
    result = _verify(client, ctx)
    assert result.verdict is Verdict.VALID, result.error
    assert result.seal is not None and result.seal.sealed


class TestACallStillRunningAtTheClose:
    async def test_the_close_waits_and_seals_its_record(self, client):
        @rootsign.trace(tool_name="slow_fetch")
        async def slow_fetch(n: int) -> int:
            await asyncio.sleep(0.05)
            return n

        async with _session(client) as ctx:
            task = asyncio.create_task(slow_fetch(7))
            await asyncio.sleep(0)  # the call has started

        assert await task == 7
        assert _events(client, ctx) == ["SESSION_OPEN", "ACTION_RECORD", "SESSION_CLOSE"]
        _assert_sealed(client, ctx)

    async def test_an_error_in_the_block_does_not_cut_a_sibling_off(self, client):
        # gather() raises the first error while the other call is still running.
        @rootsign.trace(tool_name="fails")
        async def fails() -> None:
            raise ValueError("unreadable filing")

        @rootsign.trace(tool_name="slow")
        async def slow() -> str:
            await asyncio.sleep(0.05)
            return "done"

        with pytest.raises(ValueError, match="unreadable filing"):
            async with _session(client) as ctx:
                await asyncio.gather(fails(), slow())

        assert _events(client, ctx) == [
            "SESSION_OPEN",
            "ACTION_RECORD",
            "ACTION_RECORD",
            "SESSION_CLOSE",
        ]
        assert _lines(client, ctx)[-1]["payload"]["status"] == "failed"
        _assert_sealed(client, ctx)

    async def test_a_task_created_on_the_last_line_is_waited_for(self, client):
        # create_task() only schedules the task: it has not started when the block ends.
        @rootsign.trace(tool_name="fetch")
        async def fetch(n: int) -> int:
            await asyncio.sleep(0.05)
            return n

        async with _session(client) as ctx:
            task = asyncio.create_task(fetch(7))

        assert await task == 7
        assert _events(client, ctx) == ["SESSION_OPEN", "ACTION_RECORD", "SESSION_CLOSE"]
        _assert_sealed(client, ctx)

    async def test_one_that_awaits_something_first_is_still_refused(self, client):
        # The close gives a new task one turn of the event loop, not more.
        @rootsign.trace(tool_name="fetch")
        async def fetch(n: int) -> int:
            return n

        async def prepare_then_fetch() -> int:
            await asyncio.sleep(0)
            return await fetch(7)

        async with _session(client) as ctx:
            task = asyncio.create_task(prepare_then_fetch())

        with pytest.raises(SessionClosedError):
            await task
        assert _events(client, ctx) == ["SESSION_OPEN", "SESSION_CLOSE"]
        _assert_sealed(client, ctx)

    async def test_a_call_cancelled_inside_the_session_is_recorded_as_before(self, client):
        @rootsign.trace(tool_name="hangs")
        async def hangs() -> None:
            await asyncio.Event().wait()

        async with _session(client) as ctx:
            task = asyncio.create_task(hangs())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert _events(client, ctx) == ["SESSION_OPEN", "ACTION_RECORD", "SESSION_CLOSE"]
        _assert_sealed(client, ctx)

    async def test_a_call_refused_before_its_record_is_not_counted(self, client):
        # On JSONL with no terminal, a held call is refused before anything is recorded.
        @rootsign.trace(tool_name="wire", require_approval=True)
        async def wire() -> None:
            raise AssertionError("must not run")

        async with _session(client) as ctx:
            with pytest.raises(HiTLUnsupportedBackendError):
                await wire()

        assert _events(client, ctx) == ["SESSION_OPEN", "SESSION_CLOSE"]
        _assert_sealed(client, ctx)


class TestACallAfterTheClose:
    async def test_a_task_that_outlives_its_session_is_refused_before_the_tool_runs(self, client):
        ran = []

        @rootsign.trace(tool_name="fetch")
        async def fetch(n: int) -> int:
            ran.append(n)
            return n

        async def straggler(go: asyncio.Event) -> int:
            await go.wait()
            return await fetch(99)

        go = asyncio.Event()
        async with _session(client) as ctx:
            await fetch(1)
            task = asyncio.create_task(straggler(go))
        go.set()

        with pytest.raises(SessionClosedError, match=f"session {ctx.session_id} has closed"):
            await task
        assert ran == [1]
        _assert_sealed(client, ctx)

    async def test_a_tool_bound_to_the_session_is_refused(self, client):
        ran = []
        async with _session(client) as ctx:

            @rootsign.trace(ingest_client=client, session_context=ctx)
            async def pay(n: int) -> str:
                ran.append(n)
                return f"paid {n}"

            await pay(1)

        with pytest.raises(SessionClosedError, match="tool 'pay' cannot be recorded"):
            await pay(2)
        assert ran == [1]
        _assert_sealed(client, ctx)

    async def test_a_held_call_is_refused_before_anything_is_recorded(self, client):
        async with _session(client) as ctx:
            pass

        @rootsign.trace(ingest_client=client, session_context=ctx, require_approval=True)
        async def wire(amount: int) -> str:
            raise AssertionError("must not run")

        with pytest.raises(SessionClosedError):
            await wire(10)
        assert _events(client, ctx) == ["SESSION_OPEN", "SESSION_CLOSE"]

    @pytest.mark.parametrize("capture", ["true", "false"])
    async def test_record_decision_on_a_kept_ctx_is_refused(self, client, monkeypatch, capture):
        # The original repro: written through the other session's client, after the seal.
        monkeypatch.setenv("ROOTSIGN_CAPTURE_DECISIONS", capture)
        async with _session(client) as first:
            pass
        async with _session(client):
            with pytest.raises(SessionClosedError, match="a decision cannot be recorded"):
                await first.record_decision(selected_action="pay", reasoning_summary="late")

        assert _events(client, first) == ["SESSION_OPEN", "SESSION_CLOSE"]
        _assert_sealed(client, first)

    async def test_a_langchain_tool_from_a_task_that_outlived_its_session(self, client):
        tool = pytest.importorskip("langchain_core.tools").tool

        @tool
        async def lookup(query: str) -> str:
            """Look a filing up."""
            return query

        [traced] = rootsign.wrap_tools([lookup])
        go = asyncio.Event()

        async def straggler() -> str:
            await go.wait()
            return await traced.ainvoke({"query": "ACME 10-K"})

        async with _session(client) as ctx:
            task = asyncio.create_task(straggler())
        go.set()

        with pytest.raises(SessionClosedError):
            await task
        _assert_sealed(client, ctx)


class TestACallStillRunningPastTheWait:
    async def _close_on_a_running_call(self, client, monkeypatch):
        monkeypatch.setenv("ROOTSIGN_SESSION_CLOSE_TIMEOUT", "0.05")
        release, ran = asyncio.Event(), []

        @rootsign.trace(tool_name="quick")
        async def quick() -> str:
            return "ok"

        @rootsign.trace(tool_name="slow")
        async def slow() -> str:
            await release.wait()
            ran.append("slow")
            return "done"

        async with _session(client) as ctx:
            await quick()
            task = asyncio.create_task(slow())
            await asyncio.sleep(0)
        release.set()
        return ctx, task, ran

    async def test_it_is_counted_as_missing_and_never_written(self, client, monkeypatch, caplog):
        with caplog.at_level(logging.WARNING, logger="rootsign"):
            ctx, task, ran = await self._close_on_a_running_call(client, monkeypatch)
            assert await task == "done"

        assert ran == ["slow"]
        assert _events(client, ctx) == ["SESSION_OPEN", "ACTION_RECORD", "SESSION_CLOSE"]
        result = _verify(client, ctx)
        assert result.verdict is Verdict.INCOMPLETE
        assert "1 record(s) missing at the end (sealed at 2, 1 present)" in result.error
        assert "closed with 1 tool call(s) still running" in caplog.text
        assert "its record was not written, and the session verifies INCOMPLETE" in caplog.text

    async def test_under_fail_the_late_call_raises_after_the_tool_ran(self, tmp_path, monkeypatch):
        client = JsonlIngestClient(data_dir=tmp_path, on_record_loss="fail")
        ctx, task, ran = await self._close_on_a_running_call(client, monkeypatch)

        with pytest.raises(RecordPersistenceError, match="ROOTSIGN_ON_RECORD_LOSS=fail"):
            await task
        assert ran == ["slow"]
        assert _verify(client, ctx).verdict is Verdict.INCOMPLETE


class TestAnInterruptedClose:
    async def test_a_cancelled_session_closes_without_waiting(self, client):
        # The default wait is 30 seconds; a cancelled block must not sit through it.
        release, holder = asyncio.Event(), []

        @rootsign.trace(tool_name="slow")
        async def slow() -> str:
            await release.wait()
            return "done"

        async def run() -> None:
            async with _session(client) as ctx:
                holder.append(ctx)
                holder.append(asyncio.create_task(slow()))
                await asyncio.sleep(10)

        session_task = asyncio.create_task(run())
        await asyncio.sleep(0.02)
        started = time.monotonic()
        session_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session_task
        assert time.monotonic() - started < 5

        ctx, call = holder
        assert _lines(client, ctx)[-1]["payload"]["status"] == "failed"
        assert _verify(client, ctx).verdict is Verdict.INCOMPLETE
        release.set()
        await call
        assert _events(client, ctx)[-1] == "SESSION_CLOSE"

    async def test_cancelled_while_waiting_it_closes_then_lets_the_cancellation_through(
        self, client
    ):
        release, holder = asyncio.Event(), []

        @rootsign.trace(tool_name="slow")
        async def slow() -> str:
            await release.wait()
            return "done"

        async def run() -> None:
            async with _session(client) as ctx:
                holder.append(ctx)
                holder.append(asyncio.create_task(slow()))
                await asyncio.sleep(0)
            # The body ended normally: the close is now waiting on `slow`.

        session_task = asyncio.create_task(run())
        await asyncio.sleep(0.05)
        assert not session_task.done()
        session_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session_task

        ctx, call = holder
        assert _events(client, ctx) == ["SESSION_OPEN", "SESSION_CLOSE"]
        assert _lines(client, ctx)[-1]["payload"]["status"] == "completed"
        assert _verify(client, ctx).verdict is Verdict.INCOMPLETE
        release.set()
        assert await call == "done"


class TestTheContext:
    async def test_a_call_finished_on_another_thread_wakes_the_close(self):
        # A LangGraph sync call records on a worker thread's own event loop.
        ctx = SessionContext(agent_id=uuid4())
        call = ctx._begin_call("tool 'x'")

        def finish() -> None:
            time.sleep(0.05)
            assert ctx._count_action(call)
            ctx._end_call(call)

        threading.Thread(target=finish).start()
        started = time.monotonic()
        assert await ctx._close_calls(5.0) == 0
        assert time.monotonic() - started < 2
        assert ctx.current_sequence == 1

    async def test_the_close_counts_only_calls_with_no_record_yet(self):
        ctx = SessionContext(agent_id=uuid4())
        recorded, running = ctx._begin_call("tool 'a'"), ctx._begin_call("tool 'b'")
        decision = ctx._begin_call("a decision", action=False)
        assert ctx._count_action(recorded)

        assert await ctx._close_calls(0.0) == 1
        assert ctx.current_sequence == 1
        assert not ctx._count_action(running)
        for call in (recorded, running, decision):
            ctx._end_call(call)
        with pytest.raises(SessionClosedError):
            ctx._begin_call("tool 'c'")
