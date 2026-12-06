"""Controller-owned SQL source authority and publication."""

from __future__ import annotations

import base64
import hmac
import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from cognis.core.artifact_access import (
    artifact_row_unavailable,
    content_access_denial,
    content_read_predicate,
)
from cognis.core.artifact_revisions import (
    ContentActor,
    DocumentWriteFence,
    artifact_batch_receipt,
    resolve_artifact_reference,
    write_artifact_batch,
)
from cognis.core.binary_transfers import BinaryTransferService, TransferRejected
from cognis.core.content_access import note_contents_access
from cognis.core.content_projects import ContentAccess
from cognis.core.evaluation_runtime import EvaluationError
from cognis.core.rich_data import data_service
from cognis.core.workflow_step_scope import canonical_digest
from cognis.data_sql import SQL_ERRORS, SQL_USER_ERROR
from cognis.models.deliverable import ArtifactRevisionError
from cognis.models.session import SessionModel
from cognis.models.tool import ToolCall, ToolResult
from cognis.store.content_liveness import artifact_live_clause
from cognis.store.models import ArtifactRecordRow, BinaryTransferRow, BinaryTransferScopeRow
from cognis.store.queries import get_artifact_lineage_head
from cognis.transfers.models import DownloadDescriptor, TransferReceipt


def sql_error(
    code: str,
    *,
    heads: dict[str, str] | None = None,
    message: str | None = None,
    fields: Mapping[str, Any] | None = None,
) -> ToolResult:
    """Return a safe, structured SQL tool error; ``fields`` are shown to the caller only."""
    details: dict[str, Any] = {"code": code}
    if heads is not None:
        details["heads"] = heads
    if code == SQL_USER_ERROR and message is not None:
        # A statement's own bounded error() text, which workflows show to action readers.
        details["message"] = message
    output = {**details, **(fields or {})}
    output["message"] = message or output.get("message") or SQL_ERRORS.get(code, code)
    return ToolResult(output=json.dumps(output), is_error=True, metadata=details)


def sql_actor(actor: ContentActor, initiated_by: str | None = None) -> str:
    """What current_actor() returns: the authenticated caller, never a call argument.

    ``initiated_by`` is the identity a document action ran for (``user:<email>``);
    a person's own edit is ``user:<email>`` and an agent's call is its agent ID.
    """
    if initiated_by:
        return initiated_by
    if actor.human or not actor.agent_id:
        return f"user:{actor.user_email}"
    return actor.agent_id


def invalid_arguments(argument: str, reason: str) -> ToolResult:
    """Name the argument that makes a data_sql call invalid and say why."""
    return sql_error("sql_invalid_arguments", message=reason, fields={"argument": argument})


def _argument_problem(arguments: dict[str, Any]) -> tuple[str, str] | None:
    """Return (argument, reason) for an executor SQL call no executor could run."""
    session = arguments.get("session")
    save = arguments.get("save_as")
    commit = arguments.get("commit")
    if "open" in arguments and arguments.keys() != {"open"}:
        return "open", (
            "open takes no other argument. Run SQL in later calls with the returned session."
        )
    if arguments.get("close") and (not session or arguments.keys() != {"session", "close"}):
        return "close", "close takes only session."
    if session and "sources" in arguments:
        return "sources", "A session keeps the sources it was opened with; omit sources."
    if "checkpoint" in arguments and (not session or arguments.keys() != {"session", "checkpoint"}):
        return "checkpoint", "checkpoint takes only session."
    if save and "table" in save and "sql" in arguments:
        return "save_as", "save_as.table saves a session table; it cannot be combined with sql."
    if save and not session and ("table" in save or "sql" not in arguments):
        return "save_as", (
            "Outside a session, save_as saves what sql creates or selects; supply sql."
            if "table" not in save
            else "save_as.table names a table of a session; supply session."
        )
    if not (
        arguments.get("close")
        or "open" in arguments
        or commit
        or save
        or arguments.get("checkpoint")
        or "sql" in arguments
    ):
        return "sql", "Supply sql, or one of open, commit, save_as, checkpoint or close."
    for name in ("expected", "rebase"):
        if arguments.get(name) and not commit:
            return name, f"{name} applies to a commit; supply commit."
    if arguments.get("rebase") and not session:
        return "rebase", "rebase replays a session; supply session."
    return None


def artifact_result(value: dict[str, Any], outputs: dict[str, ArtifactRecordRow]) -> ToolResult:
    """Return committed IDs without exposing internal receipt fields."""
    if outputs:
        revisions = {
            alias: {"artifact_id": row.artifact_id, "revision": row.revision}
            for alias, row in outputs.items()
            if alias != "$save_as"
        }
        value = {**value, "revisions": revisions}
        if "$save_as" in outputs:
            value["artifact_id"] = outputs["$save_as"].artifact_id
    return ToolResult(output=json.dumps(value, allow_nan=False))


async def authorized_source(
    db: AsyncSession, actor: ContentActor, artifact_id: str, *, write: bool = False
) -> ArtifactRecordRow:
    """Resolve only the exact revision permitted by canonical artifact policy."""
    access: ContentAccess = "write" if write else "read"
    predicate = await content_read_predicate(
        db,
        owner_email=actor.user_email,
        agent_id=actor.agent_id,
        conversation_id=actor.conversation_id,
        session_id=actor.session_id,
        access=access,
    )
    row = await db.scalar(
        sa.select(ArtifactRecordRow).where(
            ArtifactRecordRow.artifact_id == artifact_id,
            predicate,
            artifact_live_clause(),
        )
    )
    if row is None:
        denial = await content_access_denial(
            db,
            artifact_id,
            user_email=actor.user_email,
            agent_id=actor.agent_id,
            conversation_id=actor.conversation_id,
            session_id=actor.session_id,
            access=access,
        )
        if denial is not None:
            raise ArtifactRevisionError("access_denied", denial)
        raise ArtifactRevisionError("not_found", "Source does not exist.")
    if artifact_row_unavailable(row):
        raise ArtifactRevisionError("not_found", "Source does not exist.")
    if write and row.purpose == "conversation_deliverable":
        raise ArtifactRevisionError(
            "access_denied", "Access denied: revise deliverables through write_deliverable."
        )
    return row


async def source_vector(
    db: AsyncSession,
    actor: ContentActor,
    refs: dict[str, str],
    *,
    latest: bool = True,
    pinned: frozenset[str] = frozenset(),
) -> dict[str, ArtifactRecordRow]:
    """Resolve live heads for new calls and exact revisions for pinned or staged inputs."""
    sources = {}
    lineages = set()
    for alias, ref in refs.items():
        resolved = await resolve_artifact_reference(db, ref, latest=latest and alias not in pinned)
        if resolved is None:
            raise ArtifactRevisionError("not_found", "Source does not exist.")
        row = await authorized_source(db, actor, resolved.artifact_id)
        lineage = row.lineage_id or row.artifact_id
        if lineage in lineages:
            raise ArtifactRevisionError("sql_duplicate_source", "Use one alias per artifact.")
        lineages.add(lineage)
        sources[alias] = row
    note_contents_access("artifact", (row.artifact_id for row in sources.values()), "agent")
    return sources


def _expected_conflicts(
    sources: dict[str, ArtifactRecordRow], expected: dict[str, str]
) -> dict[str, str]:
    return {
        alias: sources[alias].artifact_id
        for alias, ref in expected.items()
        if sources[alias].artifact_id != ref
    }


async def publish_outputs(
    *,
    factory: Any,
    store: Any,
    actor: ContentActor,
    sources: dict[str, ArtifactRecordRow],
    written: Mapping[str, bytes | BinaryTransferRow],
    save: tuple[bytes | BinaryTransferRow, str] | None,
    call_id: str,
    digest: str,
    pinned: frozenset[str] = frozenset(),
    fence: DocumentWriteFence | None = None,
    expected: dict[str, str] | None = None,
    session_ref: str | None = None,
    session_commit: bool = False,
) -> tuple[dict[str, ArtifactRecordRow], dict[str, str]]:
    """Use one publication transaction for staged local bytes or executor receipts."""
    outputs = {
        alias: (content, sources[alias].filename, sources[alias].mime_type)
        for alias, content in written.items()
    }
    if save:
        content, format = save
        outputs["$save_as"] = (
            content,
            f"dataset.{format}",
            "application/vnd.apache.parquet" if format == "parquet" else "application/x-duckdb",
        )

    async def check(db: AsyncSession) -> dict[str, str]:
        heads = {}
        for alias, base in sources.items():
            await authorized_source(db, actor, base.artifact_id, write=alias in written)
            if alias not in pinned:
                head = await get_artifact_lineage_head(db, base.lineage_id or base.artifact_id)
                if head is None:
                    raise ArtifactRevisionError("not_found", "Source does not exist.")
                if head.artifact_id != base.artifact_id or (
                    expected is not None
                    and expected.get(alias, base.artifact_id) != base.artifact_id
                ):
                    await authorized_source(db, actor, head.artifact_id, write=alias in written)
                    heads[alias] = head.artifact_id
        return heads

    result: tuple[dict[str, ArtifactRecordRow], dict[str, str]] = await write_artifact_batch(
        session_factory=factory,
        artifact_store=store,
        actor=actor,
        inputs=sources,
        outputs=outputs,
        call_id=call_id,
        digest=digest,
        check=check,
        fence=fence,
        session_ref=session_ref,
        session_commit=session_commit,
    )
    return result


async def controller_sql(
    arguments: dict[str, Any],
    *,
    factory: Any,
    store: Any,
    actor: ContentActor,
    call_id: str | None = None,
    read_only: bool = False,
    pinned: frozenset[str] = frozenset(),
    fence: DocumentWriteFence | None = None,
    request_digest: str | None = None,
    initiated_by: str | None = None,
) -> ToolResult:
    """Run an executor-independent SQL call, or the artifact_read query alias."""
    refs = arguments.get("sources", {})
    expected = arguments.get("expected", {})
    save = arguments.get("save_as")
    if "sql" not in arguments:
        return invalid_arguments("sql", "Supply sql; only a session from open runs without it.")
    if save and "table" in save:
        return invalid_arguments(
            "save_as", "save_as.table names a table of a session; supply session."
        )
    if ((expected or arguments.get("rebase")) and not arguments.get("commit")) or (
        not expected.keys() <= refs.keys() or expected.keys() & pinned
    ):
        return sql_error("sql_invalid_expected")
    publishes = bool(arguments.get("commit") or save)
    if publishes and not call_id:
        return sql_error("sql_call_identity_required")
    digest = request_digest or canonical_digest(arguments)
    try:
        service = data_service(factory)
        for attempt in range(2 if arguments.get("rebase") else 1):
            async with factory() as db:
                if publishes:
                    assert call_id is not None
                    previous = await artifact_batch_receipt(db, actor, call_id, digest)
                    if previous is not None:
                        if fence is not None:
                            await fence(db)
                        for row in previous.values():
                            await authorized_source(db, actor, row.artifact_id)
                        return artifact_result({"revisions": {}}, previous)
                bases = await source_vector(db, actor, refs, latest=not read_only, pinned=pinned)
            if not attempt and (heads := _expected_conflicts(bases, expected)):
                if arguments.get("rebase"):
                    continue
                return sql_error("conflict", heads=heads)
            result, written, dataset = await service.sql_job(
                bases,
                {
                    **arguments,
                    "read_only": read_only,
                    "actor": sql_actor(actor, initiated_by),
                },
                pinned=pinned,
            )
            result["source_vector"] = {
                alias: {
                    "artifact_id": row.artifact_id,
                    "lineage_id": row.lineage_id or row.artifact_id,
                    "revision": row.revision or 1,
                    "source_time": row.created_at.isoformat(),
                }
                for alias, row in bases.items()
            }
            if not publishes:
                return artifact_result(result, {})
            assert call_id is not None
            revisions, heads = await publish_outputs(
                factory=factory,
                store=store,
                actor=actor,
                sources=bases,
                written=written,
                save=(dataset, save["format"]) if dataset is not None and save else None,
                call_id=call_id,
                digest=digest,
                pinned=pinned,
                fence=fence,
            )
            if not heads:
                return artifact_result(result if revisions else {"revisions": {}}, revisions)
        return sql_error("conflict", heads=heads)
    except EvaluationError as exc:
        return sql_error(str(exc), message=exc.message, fields=exc.details)
    except ArtifactRevisionError as exc:
        return sql_error(exc.code, message=str(exc) if exc.code == "access_denied" else None)


async def recover_sql_result(
    factory: Any,
    call: ToolCall,
    session: SessionModel,
    fence: DocumentWriteFence | None,
) -> ToolResult:
    """A recovered upload is not evidence that the controller published it."""
    if call.arguments.get("commit") or call.arguments.get("save_as"):
        if factory is None:
            return sql_error("evaluation_unavailable")
        actor = ContentActor(
            session.user_email, session.agent_id, session.conversation_id, session.session_id
        )
        try:
            async with factory() as db:
                if fence is not None:
                    await fence(db)
                outputs = await artifact_batch_receipt(
                    db, actor, call.call_id, canonical_digest(call.arguments)
                )
                if outputs is not None:
                    for row in outputs.values():
                        await authorized_source(db, actor, row.artifact_id)
                    return artifact_result({"revisions": {}}, outputs)
        except ArtifactRevisionError as exc:
            return sql_error(exc.code, message=str(exc) if exc.code == "access_denied" else None)
        return sql_error(
            "sql_commit_not_published",
            message=(
                "Nothing was published. Retry the commit without resending SQL."
                if call.arguments.get("session") and call.arguments.get("commit")
                else "Nothing was published by the recovered call. Retry the publication."
            ),
        )
    if "open" in call.arguments:
        return sql_error("session_lost")
    return sql_error(
        "sql_result_not_recoverable",
        message="The original source access cannot be verified. No recovered rows were returned.",
    )


async def executor_sql(
    arguments: dict[str, Any],
    *,
    factory: Any,
    store: Any,
    actor: ContentActor,
    call_id: str,
    fence: DocumentWriteFence | None,
    execute: Callable[[dict[str, Any], dict[str, Any], str], Awaitable[ToolResult]],
    executor_id: str,
    initiated_by: str | None = None,
) -> ToolResult:
    """Stage authorized downloads, then reconcile and publish executor output receipts."""
    session = arguments.get("session")
    close = arguments.get("close")
    commit = arguments.get("commit")
    save = arguments.get("save_as")
    expected = arguments.get("expected", {})
    if problem := _argument_problem(arguments):
        return invalid_arguments(*problem)
    if actor.session_id is None:
        return sql_error("executor_sql_unavailable")
    digest = canonical_digest(arguments)
    transfer_service = BinaryTransferService(factory, store)
    req: dict[str, Any] = {"publication": call_id, "actor": sql_actor(actor, initiated_by)}
    binding = canonical_digest(
        [actor.user_email, actor.agent_id, actor.conversation_id, actor.session_id, executor_id]
    )
    session_ref = None
    reservation_id = None
    may_have_exported = False
    uncertain_reconciliation = False
    open_refs: dict[str, str] = {}
    sent = dict(arguments)
    if session:
        try:
            encoded, signature = session.split(".", 1)
            body = base64.b64decode(encoded, altchars=b"-_", validate=True)
            if not hmac.compare_digest(store.sign_sql_session(body), signature):
                raise ValueError
            owner, session_ref, open_refs = json.loads(body)
            if owner != binding:
                raise ValueError
        except (TypeError, ValueError):
            return sql_error("session_lost")
        sent["session"] = session_ref
    refs = {
        name: ref
        for name, ref in arguments.get("open", arguments.get("sources", {})).items()
        if ref.startswith("art_")
    }
    if not session and not expected.keys() <= refs.keys():
        return sql_error("sql_invalid_expected")

    async def downloads(rows: dict[str, ArtifactRecordRow]) -> dict[str, Any]:
        return {
            alias: DownloadDescriptor(
                url=await store.async_get_public_url(row.namespace, row.object_id, row.filename),
                filename=row.filename,
                mime_type=row.mime_type,
                size_bytes=row.size_bytes,
                sha256=row.content_hash,
            ).model_dump()
            for alias, row in rows.items()
        }

    try:
        async with factory() as db:
            if commit or save:
                previous = await artifact_batch_receipt(db, actor, call_id, digest)
                if previous is not None:
                    for row in previous.values():
                        await authorized_source(db, actor, row.artifact_id)
                    return artifact_result({"revisions": {}}, previous)
            if session_ref and not close:
                scope_id = "sql-session:" + session_ref
                receipt = await db.get(BinaryTransferScopeRow, scope_id)
                if receipt and receipt.state == "sql_session_lost":
                    return sql_error("session_lost")
                state = (
                    receipt.state if receipt else "sql_session:" + json.dumps({"bases": open_refs})
                )
                if receipt and receipt.call_id:
                    expiry = receipt.expires_at
                    if expiry.replace(tzinfo=expiry.tzinfo or UTC) <= datetime.now(UTC):
                        return sql_error("session_lost")
                    if commit:
                        return sql_error("session_commit_pending")
                req.update(json.loads(state.removeprefix("sql_session:")))
                bases = await source_vector(db, actor, req["bases"], latest=False)
                if commit:
                    # A receipt transition, not missing revision rows, proves a
                    # previously exported candidate can be released.
                    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
                    acquired = await db.scalar(
                        insert(BinaryTransferScopeRow)
                        .values(
                            scope_id=scope_id,
                            token_hash=canonical_digest(scope_id),
                            owner_email=actor.user_email,
                            agent_id=actor.agent_id,
                            conversation_id=actor.conversation_id,
                            session_id=actor.session_id,
                            call_id=call_id,
                            tool_name="data_sql",
                            executor_id=executor_id,
                            state=state,
                            expires_at=datetime.now(UTC) + timedelta(minutes=30),
                        )
                        .on_conflict_do_update(
                            index_elements=[BinaryTransferScopeRow.scope_id],
                            set_={
                                "call_id": call_id,
                                "expires_at": datetime.now(UTC) + timedelta(minutes=30),
                            },
                            where=sa.and_(
                                BinaryTransferScopeRow.call_id == "",
                                BinaryTransferScopeRow.state == state,
                            ),
                        )
                        .returning(BinaryTransferScopeRow.scope_id)
                    )
                    if acquired is None:
                        return sql_error("session_commit_pending")
                    reservation_id = scope_id
                    await db.commit()
            else:
                bases = await source_vector(db, actor, refs)
        if not expected.keys() <= bases.keys():
            return sql_error("sql_invalid_expected")
        if not session and (heads := _expected_conflicts(bases, expected)):
            return sql_error("conflict", heads=heads)
        rebase = bool(arguments.get("rebase"))
        if not session:
            req["downloads"] = await downloads(bases)
        if "open" in arguments:
            open_refs = {alias: row.artifact_id for alias, row in bases.items()}
            session_ref = canonical_digest([binding, call_id, open_refs])
            req["session_ref"] = session_ref
            body = json.dumps([binding, session_ref, open_refs]).encode()
            session = f"{base64.urlsafe_b64encode(body).decode()}.{store.sign_sql_session(body)}"
        if refs:
            field = "open" if "open" in arguments else "sources"
            sent[field] = {
                **sent[field],
                **{alias: row.artifact_id for alias, row in bases.items()},
            }
        for index in range(2 if rebase else 1):
            attempt = ".sql-rebase" if index else ""
            exported_before_attempt = may_have_exported
            uncertain_reconciliation = bool(reservation_id and req.get("rejected") and not index)
            may_have_exported = True
            result = await execute(sent, req, attempt)
            metadata = result.metadata or {}
            delivery = metadata.get("delivery_state")
            if delivery != "accepted_unknown":
                uncertain_reconciliation = False
            if delivery == "not_sent" or metadata.get("code") in {
                "session_busy",
                "session_source_changed",
                "session_commit_pending",
                "session_lost",
            }:
                may_have_exported = exported_before_attempt
            if uncertain_reconciliation:
                return sql_error(
                    "session_lost",
                    message="Nothing was published; the previous commit could not be reconciled. Reopen the session.",
                )
            assigned = metadata.get("sql_bases", {})
            if (
                not result.is_error
                and ("open" in arguments or commit or save)
                and assigned != {alias: row.artifact_id for alias, row in bases.items()}
            ):
                return sql_error("sql_invalid_executor_result")
            if not result.is_error and (commit or save) and metadata.get("sql_guards") != 1:
                # An executor older than current_actor() and cognis_guard would
                # publish writes, or datasets derived from them, that a guard rejects.
                return sql_error(
                    "executor_sql_unavailable",
                    message="Nothing was published: update the executor to write data sources.",
                )
            if result.is_error or not (commit or save):
                if result.is_error and (commit or save) and delivery:
                    message = "Nothing was published. Retry the publication."
                    if delivery == "not_sent" and not exported_before_attempt:
                        message = "The call was not run. It is safe to retry."
                    elif session_ref and commit:
                        message = "Nothing published. Retry the commit without resending SQL."
                    return sql_error(
                        "sql_commit_not_published",
                        message=message,
                    )
                if not result.is_error and session and not close:
                    result = result.model_copy(
                        update={
                            "output": json.dumps({**json.loads(result.output), "session": session})
                        }
                    )
                return result.model_copy(
                    update={
                        "attachments": None,
                        "metadata": result.metadata if result.is_error else None,
                    }
                )
            written = {}
            dataset = None
            for attachment in result.attachments or []:
                alias = attachment.get("alias")
                if not isinstance(alias, str):
                    return sql_error("sql_invalid_executor_result")
                if alias == "$save_as":
                    if not save or dataset is not None:
                        return sql_error("sql_invalid_executor_result")
                elif not commit or alias not in bases or alias in written:
                    return sql_error("sql_invalid_executor_result")
                transfer = await transfer_service.claim(
                    TransferReceipt.model_validate(attachment["transfer_receipt"]),
                    owner_email=actor.user_email,
                    session_id=actor.session_id,
                    call_id=call_id + attempt,
                )
                if alias == "$save_as":
                    assert save is not None
                    dataset = (transfer, save["format"])
                else:
                    written[alias] = transfer
            if save and dataset is None:
                return sql_error("sql_invalid_executor_result")
            revisions, heads = await publish_outputs(
                factory=factory,
                store=store,
                actor=actor,
                sources=bases,
                written=written,
                save=dataset,
                call_id=call_id,
                digest=digest,
                fence=fence,
                expected=expected if not index else None,
                session_ref=session_ref,
                session_commit=bool(session_ref and commit),
            )
            if not heads:
                if not revisions:
                    return artifact_result({"revisions": {}}, revisions)
                value = json.loads(result.output)
                if session:
                    value["session"] = session
                return artifact_result(value, revisions)
            if not rebase or index:
                return sql_error("conflict", heads=heads)
            async with factory() as db:
                fresh = await source_vector(db, actor, assigned)
            fresh_refs = {alias: row.artifact_id for alias, row in fresh.items()}
            req["downloads"] = await downloads(fresh)
            req["rebase"] = fresh_refs
            bases = fresh
        raise AssertionError("Unreachable SQL attempt")
    except TransferRejected:
        return sql_error("sql_invalid_transfer")
    except ArtifactRevisionError as exc:
        if session_ref and exc.code in {"access_denied", "not_found"}:
            await execute(
                {"session": session_ref, "close": True}, {"publication": call_id}, ".sql-revoke"
            )
        return sql_error(exc.code, message=str(exc) if exc.code == "access_denied" else None)
    finally:
        if reservation_id:
            async with factory() as db:
                released = await db.scalar(
                    sa.update(BinaryTransferScopeRow)
                    .where(
                        BinaryTransferScopeRow.scope_id == reservation_id,
                        BinaryTransferScopeRow.call_id == call_id,
                    )
                    .values(
                        call_id="",
                        state="sql_session_lost"
                        if uncertain_reconciliation
                        else "sql_session:"
                        + json.dumps(
                            {
                                "bases": req["bases"],
                                "resolved": req.get("resolved"),
                                "rejected": call_id if may_have_exported else req.get("rejected"),
                            }
                        ),
                    )
                    .returning(BinaryTransferScopeRow.scope_id)
                )
                if released is not None:
                    await db.commit()
