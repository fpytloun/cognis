from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cognis.executor import call_journal as call_journal_module
from cognis.executor.call_journal import CallJournal
from cognis.executor.runner import ExecutorRunner
from cognis.executor_transport import JSONMessageReceiver
from cognis.models.tool import ExecutorConfig, ToolCall
from cognis.tools.executor.definitions import BASH_TOOL


def _call() -> dict:
    return {
        "call_id": uuid4().hex,
        "tool_name": "bash",
        "arguments": {"command": "printf 'receipt'"},
        "execution_scope_id": uuid4().hex,
        "runtime_metadata": {"session_id": uuid4().hex, "turn_id": uuid4().hex},
    }


def _execute_params() -> dict:
    params = _call()
    if BASH_TOOL.descriptor is not None:
        params["runtime_metadata"]["tool_contract_hash"] = BASH_TOOL.descriptor.schema_hash
    return params


class _WireSocket:
    def __init__(self):
        self.messages = []

    async def send(self, message):
        self.messages.append(message)


class _DeadSocket:
    messages: list[str] = []

    async def send(self, _message):
        raise ConnectionResetError("controller connection lost")


def _runner(journal: CallJournal, command=None) -> ExecutorRunner:
    runner = ExecutorRunner(
        ExecutorConfig(executor_id=uuid4().hex, controller_token=uuid4().hex),
        call_journal=journal,
    )
    if command is not None:
        runner._configured = True
        runner._runtime_state = "active"
        runner._configured_tool_definitions = [BASH_TOOL]
        runner._tool_handlers["bash"] = command
    return runner


async def _serve(runner, socket, monkeypatch, *messages) -> dict[str, dict]:
    """Deliver frames one by one, letting started tool calls finish in between."""

    async def incoming(_socket, _receiver):
        for message in messages:
            yield json.dumps({"jsonrpc": "2.0", **message})
            await asyncio.gather(*runner._durable_tool_tasks.values())

    monkeypatch.setattr(runner, "_transport_messages", incoming)
    receiver = JSONMessageReceiver()
    try:
        await runner._receive_messages(socket, receiver)
    finally:
        await receiver.close()
    return {message["id"]: message for message in map(json.loads, socket.messages)}


def _stored_results(path: Path) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("SELECT count(result) FROM calls").fetchone()[0]


@pytest.mark.asyncio
async def test_delivered_result_is_not_stored_and_its_call_stays_accepted(tmp_path, monkeypatch):
    async def command(_arguments, _ctx):
        return "delivered output"

    clock = [time.monotonic()]
    monkeypatch.setattr("cognis.executor.runner.monotonic", lambda: clock[0])
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal, command)
    params, request, fetch = _execute_params(), uuid4().hex, uuid4().hex
    responses = await _serve(
        runner,
        _WireSocket(),
        monkeypatch,
        {"method": "tool.execute", "id": request, "params": params},
        {
            "method": "tool.result_fetch",
            "id": fetch,
            "params": {"call_id": params["call_id"], "scope": params["runtime_metadata"]},
        },
    )
    delivered = responses[request]["result"]
    assert delivered["output"] == "delivered output"
    assert _stored_results(journal.path) == 0
    # The accepting process still answers a reconnecting controller from memory.
    assert responses[fetch]["result"]["state"] == "terminal"
    assert responses[fetch]["result"]["result"] == delivered
    # Once memory no longer holds the result, the process still knows the call finished.
    clock[0] += 700
    later = await _serve(
        runner,
        _WireSocket(),
        monkeypatch,
        {
            "method": "tool.result_fetch",
            "id": fetch,
            "params": {"call_id": params["call_id"], "scope": params["runtime_metadata"]},
        },
    )
    assert later[fetch]["result"]["state"] == "terminal_result_unavailable"
    # A restarted executor knows the call ran, so the controller never replays it.
    replacement = _runner(CallJournal(journal.path))
    report = await replacement._call_journal.fetch(
        params["call_id"], replacement.executor_instance_id
    )
    assert report["state"] == "indeterminate"
    assert report["accepted_executor_instance_id"] == runner.executor_instance_id
    assert not await replacement._call_journal.accept(params, replacement.executor_instance_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["finished", "shutdown"])
async def test_undeliverable_result_survives_a_restart_until_acknowledged(
    tmp_path, monkeypatch, stop
):
    started = asyncio.Event()

    async def command(_arguments, _ctx):
        started.set()
        if stop == "shutdown":
            await asyncio.Event().wait()
        return "finished while disconnected"

    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal, command)
    params = _execute_params()

    async def incoming(_socket, _receiver):
        yield json.dumps(
            {"jsonrpc": "2.0", "method": "tool.execute", "id": uuid4().hex, "params": params}
        )
        await started.wait()
        if stop == "shutdown":
            runner._durable_tool_tasks[params["call_id"]].cancel("executor_shutdown")
        await asyncio.gather(*runner._durable_tool_tasks.values())

    monkeypatch.setattr(runner, "_transport_messages", incoming)
    receiver = JSONMessageReceiver()
    try:
        await runner._receive_messages(_DeadSocket(), receiver)
    finally:
        await receiver.close()

    replacement = _runner(CallJournal(journal.path))
    fetch, ack = uuid4().hex, uuid4().hex
    scope = params["runtime_metadata"]
    responses = await _serve(
        replacement,
        _WireSocket(),
        monkeypatch,
        {
            "method": "tool.result_fetch",
            "id": fetch,
            "params": {"call_id": params["call_id"], "scope": scope},
        },
        {
            "method": "tool.result_ack",
            "id": ack,
            "params": {"call_id": params["call_id"], "scope": scope},
        },
    )
    report = responses[fetch]["result"]
    assert report["state"] == "terminal"
    assert report["durable_receipt"] is True
    assert report["accepted_executor_instance_id"] == runner.executor_instance_id
    if stop == "shutdown":
        assert report["result"]["metadata"]["code"] == "executor_shutdown"
        assert report["result"]["metadata"]["execution_interrupted"] is True
    else:
        assert report["result"]["output"] == "finished while disconnected"
    assert responses[ack]["result"] == {"acknowledged": True}
    assert _stored_results(journal.path) == 0
    settled = await replacement._call_journal.fetch(
        params["call_id"], replacement.executor_instance_id
    )
    assert settled["state"] == "terminal_result_unavailable"


@pytest.mark.asyncio
async def test_results_sent_just_before_a_connection_drop_are_kept(tmp_path, monkeypatch):
    # Larger than the in-memory reconnect cache keeps, smaller than the store's limit.
    outputs = iter(["sent earlier", "x" * (3 * 1024 * 1024)])

    async def command(_arguments, _ctx):
        return next(outputs)

    clock = [time.monotonic()]
    monkeypatch.setattr("cognis.executor.runner.monotonic", lambda: clock[0])
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal, command)
    earlier, recent, rejected = _execute_params(), _execute_params(), _call()
    await _serve(
        runner, _WireSocket(), monkeypatch, {"method": "tool.execute", "id": "1", "params": earlier}
    )
    # Longer ago than a dead connection can stay unnoticed (ping interval plus timeout).
    clock[0] += 300
    sent = await _serve(
        runner, _WireSocket(), monkeypatch, {"method": "tool.execute", "id": "2", "params": recent}
    )
    instance = runner.executor_instance_id
    await journal.accept(rejected, instance)
    rejection = {"call_id": rejected["call_id"], "output": "not run", "is_error": True}
    await runner._send_tool_execution_result(_WireSocket(), "3", rejected, rejection)
    assert _stored_results(journal.path) == 0
    await runner._dead_letter_unconfirmed_results()
    assert (await journal.fetch(recent["call_id"], instance))["result"] == sent["2"]["result"]
    assert (await journal.fetch(rejected["call_id"], instance))["result"] == rejection
    assert (await journal.fetch(earlier["call_id"], instance))["state"] == "indeterminate"


@pytest.mark.asyncio
async def test_result_whose_send_is_cancelled_is_kept(tmp_path):
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal)
    params, entered = _call(), asyncio.Event()

    class _StalledSocket:
        async def send(self, _message):
            entered.set()
            await asyncio.Event().wait()

    await journal.accept(params, runner.executor_instance_id)
    result = {"call_id": params["call_id"], "output": "stalled", "is_error": False}
    sending = asyncio.create_task(
        runner._send_tool_execution_result(_StalledSocket(), "1", params, result)
    )
    await asyncio.wait_for(entered.wait(), timeout=2)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    report = await journal.fetch(params["call_id"], runner.executor_instance_id)
    assert report["result"] == result


@pytest.mark.asyncio
async def test_results_awaiting_a_possible_drop_are_bounded_in_memory(tmp_path, monkeypatch):
    monkeypatch.setattr("cognis.executor.runner._MAX_UNCONFIRMED_RESULT_BYTES", 700)
    monkeypatch.setattr("cognis.executor.runner.MAX_STORED_RESULT_BYTES", 400)
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal)
    calls = [_call() for _ in range(4)]
    # About 300-byte frames, then one the store could not keep anyway.
    for index, (params, length) in enumerate(zip(calls, (200, 200, 200, 500), strict=True)):
        await journal.accept(params, runner.executor_instance_id)
        result = {"call_id": params["call_id"], "output": str(index) * length}
        await runner._send_tool_execution_result(_WireSocket(), str(index), params, result)
    await runner._dead_letter_unconfirmed_results()
    states = [
        (await journal.fetch(params["call_id"], runner.executor_instance_id))["state"]
        for params in calls
    ]
    # Only the two newest storable results fit in 700 bytes; the oversized one evicts none.
    assert states == ["indeterminate", "terminal", "terminal", "indeterminate"]


@pytest.mark.asyncio
async def test_stored_results_expire_after_a_day_and_acceptances_after_a_week(
    tmp_path, monkeypatch
):
    clock = SimpleNamespace(wall=1_000_000.0, mono=0.0)
    monkeypatch.setattr(
        call_journal_module,
        "time",
        SimpleNamespace(time=lambda: clock.wall, monotonic=lambda: clock.mono),
    )
    path, call, instance = tmp_path / "dead_letters.sqlite3", _call(), uuid4().hex
    journal = CallJournal(path)
    await journal.accept(call, instance)
    await journal.complete(call["call_id"], {"output": "kept"})
    clock.wall += 23 * 3600
    assert (await CallJournal(path).fetch(call["call_id"], instance))["result"] == {
        "output": "kept"
    }
    # A running executor sweeps at most hourly, without delaying the admission.
    clock.wall += 2 * 3600
    await journal.accept(_call(), instance)
    assert (await journal.fetch(call["call_id"], instance))["result"] == {"output": "kept"}
    clock.mono += 3601
    # Any journal access starts the due sweep, not only admissions.
    assert (await journal.fetch(call["call_id"], instance))["state"] == "indeterminate"
    assert not await journal.accept(call, instance)
    # The process that accepted a call keeps its marker while the call may still run.
    clock.wall += 7 * 24 * 3600
    clock.mono += 3601
    assert not await journal.accept(call, instance)
    # After a restart, acceptances older than a week are gone.
    assert await CallJournal(path).fetch(call["call_id"], instance) is None


@pytest.mark.asyncio
async def test_store_keeps_the_newest_results_within_its_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(call_journal_module, "MAX_STORED_RESULT_BYTES", 200_000)
    journal = CallJournal(tmp_path / "dead_letters.sqlite3", max_bytes=1024 * 1024)
    instance, calls = uuid4().hex, [_call() for _ in range(8)]
    for index, call in enumerate(calls):
        await journal.accept(call, instance)
        await journal.complete(call["call_id"], {"output": f"{index}" + "x" * 150_000})
    states = [(await journal.fetch(call["call_id"], instance))["state"] for call in calls]
    assert states[0] == "indeterminate"
    assert states[-2:] == ["terminal", "terminal"]
    assert states.count("terminal") * 150_000 <= 1024 * 1024
    oversized = _call()
    await journal.accept(oversized, instance)
    await journal.complete(oversized["call_id"], {"output": "y" * 300_000})
    assert (await journal.fetch(oversized["call_id"], instance))["state"] == "indeterminate"


def _legacy_receipts(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE identity (id TEXT PRIMARY KEY)")
    db.execute("INSERT INTO identity VALUES (?)", (uuid4().hex,))
    db.execute(
        "CREATE TABLE receipts (call_id TEXT PRIMARY KEY, digest TEXT NOT NULL, "
        "instance_id TEXT NOT NULL, scope TEXT NOT NULL, result TEXT, "
        "acknowledged INTEGER NOT NULL DEFAULT 0, settled_at REAL)"
    )


@pytest.mark.asyncio
async def test_previous_journal_preserves_unsettled_results_and_acceptances(tmp_path):
    legacy, instance, restarted = tmp_path / "calls.sqlite3", uuid4().hex, uuid4().hex
    settled, completed, running = (_call() for _ in range(3))
    result = {"output": "old", "is_error": False, "attachments": []}
    with sqlite3.connect(legacy) as db:
        _legacy_receipts(db)
        for call, payload, acknowledged in (
            (settled, {"output": "already settled"}, 1),
            (completed, result, 0),
            (running, None, 0),
        ):
            digest, scope = CallJournal._identity(call)
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?,?,NULL)",
                (
                    call["call_id"],
                    digest,
                    instance,
                    scope,
                    json.dumps(payload) if payload else None,
                    acknowledged,
                ),
            )
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    for call in (settled, completed, running):
        assert not await journal.accept(call, restarted)
    receipt_scope = completed["runtime_metadata"]
    assert await journal.fetch(
        completed["call_id"], restarted, scope=receipt_scope, require_scope=True
    ) == {
        "call_id": completed["call_id"],
        "executor_instance_id": restarted,
        "accepted_executor_instance_id": instance,
        "durable_receipt": True,
        "state": "terminal",
        "result": result,
    }
    assert (await journal.fetch(running["call_id"], restarted))["state"] == "indeterminate"
    assert not await journal.acknowledge(
        running["call_id"], scope=running["runtime_metadata"], require_scope=True
    )
    assert (await journal.fetch(running["call_id"], restarted))["state"] == "indeterminate"
    assert (await journal.fetch(settled["call_id"], restarted))["state"] == (
        "terminal_result_unavailable"
    )
    assert not legacy.exists()
    assert await journal.acknowledge(completed["call_id"], scope=receipt_scope, require_scope=True)
    assert (await journal.fetch(completed["call_id"], restarted))["state"] == (
        "terminal_result_unavailable"
    )
    with sqlite3.connect(journal.path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_previous_journal_is_kept_while_it_cannot_be_read(tmp_path):
    legacy, accepted = tmp_path / "calls.sqlite3", _call()
    holder = sqlite3.connect(legacy, isolation_level=None)
    _legacy_receipts(holder)
    digest, scope = CallJournal._identity(accepted)
    holder.execute(
        "INSERT INTO receipts VALUES (?,?,?,?,NULL,0,NULL)",
        (accepted["call_id"], digest, "old", scope),
    )
    holder.execute("BEGIN EXCLUSIVE")
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await journal.accept(_call(), uuid4().hex)
        assert legacy.exists()
    finally:
        holder.rollback()
        holder.close()
    assert not await journal.accept(accepted, uuid4().hex)
    assert not legacy.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "not-a-database",
        "missing-table",
        "missing-payload-column",
        "missing-settled-at",
        "malformed-result",
    ],
)
async def test_previous_journal_is_kept_when_corrupt_or_partial(tmp_path, damage):
    legacy = tmp_path / "calls.sqlite3"
    if damage == "not-a-database":
        legacy.write_bytes(b"partial database")
    else:
        with sqlite3.connect(legacy) as db:
            _legacy_receipts(db)
            if damage == "missing-table":
                db.execute("DROP TABLE receipts")
            elif damage == "missing-payload-column":
                db.execute("ALTER TABLE receipts DROP COLUMN result")
            elif damage == "missing-settled-at":
                db.execute("ALTER TABLE receipts DROP COLUMN settled_at")
            else:
                db.execute("INSERT INTO receipts VALUES ('call','digest','old','{}','{',0,NULL)")
    original = legacy.read_bytes()
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    with pytest.raises(sqlite3.DatabaseError):
        await journal.accept(_call(), uuid4().hex)
    assert legacy.read_bytes() == original
    with sqlite3.connect(journal.path) as db:
        assert db.execute("SELECT count(*) FROM calls").fetchone() == (0,)


@pytest.mark.asyncio
async def test_migration_retries_cleanup_and_imports_a_new_legacy_journal(tmp_path, monkeypatch):
    legacy = tmp_path / "calls.sqlite3"
    path = tmp_path / "dead_letters.sqlite3"
    first, second = _call(), _call()
    result = {"output": "pending"}

    def populate(call):
        digest, scope = CallJournal._identity(call)
        with sqlite3.connect(legacy) as db:
            _legacy_receipts(db)
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?,0,NULL)",
                (call["call_id"], digest, "old", scope, json.dumps(result)),
            )

    populate(first)
    unlink = Path.unlink

    def interrupted(self, *args, **kwargs):
        if self == legacy:
            raise OSError("interrupted cleanup")
        return unlink(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupted)
        with pytest.raises(OSError, match="interrupted cleanup"):
            await CallJournal(path).fetch(first["call_id"], "new")
    assert legacy.exists()
    assert (await CallJournal(path).fetch(first["call_id"], "new"))["result"] == result
    assert not legacy.exists()
    populate(second)  # A rollback to 0.22.2 can create a new source in the same directory.
    assert (await CallJournal(path).fetch(second["call_id"], "new"))["result"] == result
    assert not legacy.exists()


@pytest.mark.asyncio
async def test_settling_replayed_call_deletes_both_stored_results(tmp_path):
    from cognis.core.task_tool_recovery import acknowledge_task_receipts

    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    original = _call()
    retry = {
        **original,
        "call_id": ToolCall(
            call_id=original["call_id"],
            name="bash",
            runtime_metadata={"executor_retry_attempt": 1},
        ).executor_call_id,
    }
    instance = uuid4().hex
    for call in (original, retry):
        await journal.accept(call, instance)
        await journal.complete(call["call_id"], {"output": "terminal", "is_error": False})

    async def rpc(method, params, **_kwargs):
        assert method == "tool.result_ack"
        return await journal.acknowledge(
            params["call_id"], scope=params["scope"], require_scope=True
        )

    connection = SimpleNamespace(
        capabilities=SimpleNamespace(durable_tool_receipts=True), rpc_call=rpc
    )
    await acknowledge_task_receipts(
        SimpleNamespace(_resolve_target_connection=lambda **_: connection),
        [
            {
                "call_id": original["call_id"],
                "executor_id": uuid4().hex,
                "executor_retry_attempt": 1,
                **original["runtime_metadata"],
            }
        ],
    )
    assert _stored_results(journal.path) == 0
    for call in (original, retry):
        report = await journal.fetch(call["call_id"], instance)
        assert report["state"] == "terminal_result_unavailable"


@pytest.mark.asyncio
async def test_conflicting_duplicate_cannot_store_a_result_for_the_original(tmp_path):
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal)
    original = _call()
    instance = runner.executor_instance_id
    await journal.accept(original, instance)
    conflict = {**original, "arguments": {"command": "printf 'conflict'"}}
    with pytest.raises(ValueError, match="Conflicting"):
        await journal.accept(conflict, instance)
    wrong = {"call_id": original["call_id"], "output": "wrong result", "is_error": False}
    with pytest.raises(ConnectionResetError):
        await runner._send_tool_execution_result(_DeadSocket(), uuid4().hex, conflict, wrong)
    assert (await journal.fetch(original["call_id"], instance))["state"] == "indeterminate"
    real = {"call_id": original["call_id"], "output": "real effect", "is_error": False}
    with pytest.raises(ConnectionResetError):
        await runner._send_tool_execution_result(_DeadSocket(), uuid4().hex, original, real)
    assert (await journal.fetch(original["call_id"], instance))["result"] == real


@pytest.mark.asyncio
async def test_stored_result_survives_restart_and_is_private(tmp_path: Path) -> None:
    path = tmp_path / "private" / "dead_letters.sqlite3"
    call = _call()
    origin, replacement = uuid4().hex, uuid4().hex
    journal = CallJournal(path)
    assert await journal.accept(call, origin)
    result = {"output": "completed", "is_error": False, "attachments": []}
    await journal.complete(call["call_id"], result)
    restarted = CallJournal(path)
    report = await restarted.fetch(call["call_id"], replacement)
    assert report["accepted_executor_instance_id"] == origin
    assert report["executor_instance_id"] == replacement
    assert report["durable_receipt"]
    assert report["result"] == result
    assert not await restarted.accept(call, replacement)
    assert await restarted.acknowledge(call["call_id"])
    assert await restarted.acknowledge(call["call_id"])
    assert (await restarted.fetch(call["call_id"], replacement))["state"] == (
        "terminal_result_unavailable"
    )
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
async def test_concurrent_identical_admissions_have_one_owner(tmp_path: Path) -> None:
    call = _call()
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    instance = uuid4().hex
    results = await asyncio.gather(*(journal.accept(call, instance) for _ in range(4)))
    assert results.count(True) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["arguments", "execution_scope_id", "runtime_metadata"])
async def test_conflicting_execution_identity_is_rejected(tmp_path: Path, field: str) -> None:
    call = _call()
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    assert await journal.accept(call, uuid4().hex)
    replacement = _call()
    conflict = {**call, field: replacement[field]}
    if field == "arguments":
        conflict[field] = {"command": "printf 'different'"}
    with pytest.raises(ValueError, match="Conflicting"):
        await journal.accept(conflict, uuid4().hex)


@pytest.mark.asyncio
async def test_stored_result_is_immutable_and_cannot_exist_without_acceptance(
    tmp_path: Path,
) -> None:
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    call = _call()
    with pytest.raises(ValueError, match="acceptance"):
        await journal.complete(call["call_id"], {"output": "unaccepted"})
    await journal.accept(call, uuid4().hex)
    await journal.complete(call["call_id"], {"output": "first"})
    await journal.complete(call["call_id"], {"output": "first"})
    with pytest.raises(ValueError, match="Conflicting"):
        await journal.complete(call["call_id"], {"output": "second"})


@pytest.mark.asyncio
async def test_journal_does_not_store_arguments(tmp_path: Path) -> None:
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    call = _call()
    call["arguments"]["sensitive"] = uuid4().hex
    await journal.accept(call, uuid4().hex)
    for stored in journal.path.parent.iterdir():
        assert call["arguments"]["sensitive"].encode() not in stored.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_kind", ["missing", "other_session", "other_turn"])
async def test_remote_lookup_and_ack_are_bound_to_session_and_turn(
    tmp_path: Path, scope_kind
) -> None:
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    call = _call()
    instance = uuid4().hex
    await journal.accept(call, instance)
    await journal.complete(call["call_id"], {"output": "private outcome"})
    scope = dict(call["runtime_metadata"])
    if scope_kind == "missing":
        scope = None
    else:
        scope["session_id" if scope_kind == "other_session" else "turn_id"] = uuid4().hex
    report = await journal.fetch(call["call_id"], instance, scope=scope, require_scope=True)
    assert report["state"] == "indeterminate"
    assert "result" not in report
    assert not await journal.acknowledge(call["call_id"], scope=scope, require_scope=True)
    assert (
        await journal.fetch(
            call["call_id"], instance, scope=call["runtime_metadata"], require_scope=True
        )
    )["result"]["output"] == "private outcome"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["sqlite", "filesystem", "identity_conflict"])
async def test_admission_failure_is_actionable_logged_and_never_executes(
    tmp_path, monkeypatch, caplog, failure
):
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal)
    secret = uuid4().hex

    async def reject(*args):
        if failure == "sqlite":
            raise sqlite3.OperationalError(secret)
        if failure == "filesystem":
            raise OSError(28, secret)
        raise ValueError(secret)

    monkeypatch.setattr(journal, "accept", reject)
    call, request = _call(), uuid4().hex
    call["arguments"]["private"] = secret
    responses = await _serve(
        runner,
        _WireSocket(),
        monkeypatch,
        {"method": "tool.execute", "id": request, "params": call},
    )
    result = responses[request]["result"]
    assert result["is_error"]
    assert result["metadata"]["reason"] == failure
    assert result["metadata"]["delivery_state"] == "not_sent"
    assert result["metadata"]["code"] == "executor_receipt_admission_failed"
    assert not runner._durable_tool_tasks
    assert await journal.fetch(call["call_id"], runner.executor_instance_id) is None
    assert f"reason={failure}" in caplog.text
    assert secret not in caplog.text
    assert secret not in json.dumps(result)
    if failure == "filesystem":
        assert result["metadata"]["storage_error_code"] == 28


@pytest.mark.asyncio
async def test_corrupt_journal_is_reported_without_dispatch_or_content_exposure(
    tmp_path, monkeypatch, caplog
):
    path = tmp_path / "dead_letters.sqlite3"
    private_bytes = uuid4().hex.encode()
    path.write_bytes(private_bytes)
    runner = _runner(CallJournal(path))
    call, request = _call(), uuid4().hex
    responses = await _serve(
        runner,
        _WireSocket(),
        monkeypatch,
        {"method": "tool.execute", "id": request, "params": call},
    )
    result = responses[request]["result"]
    assert result["metadata"]["reason"] == "sqlite"
    assert result["metadata"]["storage_error_code"] == sqlite3.SQLITE_NOTADB
    assert result["metadata"]["delivery_state"] == "not_sent"
    assert path.read_bytes() == private_bytes
    assert private_bytes.decode() not in caplog.text
    assert not runner._durable_tool_tasks


@pytest.mark.asyncio
async def test_acknowledged_call_is_never_executed_again(tmp_path, monkeypatch):
    journal = CallJournal(tmp_path / "dead_letters.sqlite3")
    runner = _runner(journal)
    original = _call()
    request_ids = [uuid4().hex for _ in range(3)]
    responses = await _serve(
        runner,
        _WireSocket(),
        monkeypatch,
        {"method": "tool.execute", "id": request_ids[0], "params": original},
        {
            "method": "tool.result_ack",
            "id": request_ids[1],
            "params": {"call_id": original["call_id"], "scope": original["runtime_metadata"]},
        },
        {"method": "tool.execute", "id": request_ids[2], "params": original},
    )
    assert "not configured" in responses[request_ids[0]]["result"]["output"]
    assert responses[request_ids[1]]["result"]["acknowledged"]
    assert responses[request_ids[2]]["error"]["code"] == -32000
    replacement = _runner(CallJournal(journal.path))
    report = await replacement._call_journal.fetch(
        original["call_id"],
        replacement.executor_instance_id,
        scope=original["runtime_metadata"],
        require_scope=True,
    )
    assert report["state"] == "terminal_result_unavailable"
    assert not await replacement._call_journal.accept(original, replacement.executor_instance_id)
