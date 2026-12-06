"""Artifact storage maintenance commands."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import timedelta

import typer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cognis.artifacts import encoding as codec
from cognis.artifacts.backfill import (
    MIN_AGE_FLOOR,
    Candidate,
    CandidateFilter,
    Totals,
    list_candidates,
    pending_raw,
    recompress_all,
    spread_sample,
)
from cognis.artifacts.store import ArtifactStore, ArtifactStoreConfig, Recompression
from cognis.config import CognisConfig, load_config
from cognis.store.database import create_engine, create_session_factory

artifacts_app = typer.Typer(help="Artifact storage maintenance")


def _size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if amount < 1024 or unit == "GiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    raise AssertionError("unreachable")


def _store(config: CognisConfig) -> ArtifactStore:
    return ArtifactStore(
        ArtifactStoreConfig(
            backend=config.artifact_backend,
            path=str(config.artifact_path),
            s3_endpoint=config.artifact_s3_endpoint,
            s3_access_key=config.artifact_s3_access_key,
            s3_secret_key=config.artifact_s3_secret_key,
            s3_bucket=config.artifact_s3_bucket,
            s3_region=config.artifact_s3_region,
            compression=config.artifact_compression,
        )
    )


def _report(total: int) -> Callable[[int, Candidate, Recompression | None, Exception | None], None]:
    def report(
        index: int,
        candidate: Candidate,
        result: Recompression | None,
        error: Exception | None,
    ) -> None:
        prefix = f"[{index}/{total}] {candidate.key} ({candidate.ref}) {_size(candidate.size)}"
        if error is not None:
            typer.echo(f"{prefix}: failed ({type(error).__name__})")
        elif result is not None and result.outcome in {"compressed", "would_compress"}:
            typer.echo(f"{prefix}: {result.outcome} -> {_size(result.stored)}")
        elif result is not None:
            typer.echo(f"{prefix}: {result.outcome}")

    return report


def _summary(totals: Totals) -> str:
    outcomes = ", ".join(f"{name}={count}" for name, count in sorted(totals.outcomes.items()))
    saved = totals.original - totals.stored
    return (
        f"outcomes: {outcomes or 'none'}; failed={totals.failed}; "
        f"{_size(totals.original)} -> {_size(totals.stored)} (saved {_size(saved)})"
    )


@artifacts_app.command("inventory")
def inventory() -> None:
    """Run the storage inventory now: measure stored bytes and write today's snapshots.

    Lists the whole object store; reports orphaned objects and rows with missing
    objects without deleting anything. Safe to rerun; the day's snapshot is replaced.
    """
    from cognis.core.storage_inventory import StorageInventoryService
    from cognis.store.coordination import DatabaseLeaseStore

    config = load_config()

    async def run() -> None:
        engine = create_engine(config.database_url)
        try:
            factory = create_session_factory(engine)
            service = StorageInventoryService(
                session_factory=factory,
                artifact_store=_store(config),
                lease_store=DatabaseLeaseStore(factory),
            )
            report = await service.run_exclusive()
            if report is None:
                typer.echo("A storage inventory is running on a controller; try again later.")
                raise typer.Exit(1)
        finally:
            await engine.dispose()
        typer.echo(f"Listed: {report.listed_objects} objects, {_size(report.listed_bytes)}")
        typer.echo(
            f"Measured: {report.measured_rows} of {report.counted_rows} rows "
            f"({report.updated_rows} updated)"
        )
        for kind, bucket in sorted(report.missing.items()):
            typer.echo(
                f"Missing objects: {bucket.objects} {kind} rows, "
                f"{_size(bucket.original_bytes)} original"
            )
        for namespace, bucket in sorted(report.orphans.items()):
            typer.echo(
                f"Orphaned objects in {namespace}: {bucket.objects}, {_size(bucket.stored_bytes)}"
            )
        other = sum(bucket.stored_bytes for bucket in report.other.values())
        typer.echo(f"Other stored bytes (sidecars, caches, system files): {_size(other)}")
        typer.echo(f"Elapsed: {report.seconds:.0f} s")

    asyncio.run(run())


@artifacts_app.command("references-backfill")
def references_backfill() -> None:
    """Index the content references of every stored document payload now.

    Reads each document revision not yet indexed by the current extractor once.
    Deleting and purging stay unavailable until this has covered every revision;
    controllers also run it on their own. Safe to rerun.
    """
    from cognis.core.content_references import (
        index_pending_references,
        index_video_inputs,
        references_ready,
    )

    config = load_config()

    async def run() -> int:
        engine = create_engine(config.database_url)
        try:
            factory = create_session_factory(engine)
            started = time.monotonic()
            store = _store(config)
            report = await index_pending_references(factory, store)
            videos = await index_video_inputs(factory, store)
            async with factory() as session:
                ready = await references_ready(session)
        finally:
            await engine.dispose()
        typer.echo(
            f"Indexed: {report.indexed} of {report.scanned} revisions, "
            f"{report.references} references"
        )
        if videos.scanned:
            typer.echo(f"Running video jobs indexed: {videos.indexed} of {videos.scanned}")
        report.unreadable += videos.unreadable
        report.failed += videos.failed
        if report.unreadable:
            typer.echo(
                f"Unreadable payloads (indexed without references): {len(report.unreadable)}"
            )
            for ref in report.unreadable[:50]:
                typer.echo(f"  {ref}")
        if report.failed:
            typer.echo(f"Failed (storage errors, retried on the next run): {len(report.failed)}")
            for ref in report.failed[:50]:
                typer.echo(f"  {ref}")
        typer.echo(f"Deleting enabled: {'yes' if ready else 'no'}")
        typer.echo(f"Elapsed: {time.monotonic() - started:.0f} s")
        return 1 if report.failed else 0

    code = asyncio.run(run())
    if code:
        raise typer.Exit(code=code)


@artifacts_app.command("chat-attachments-backfill")
def chat_attachments_backfill(
    concurrency: int = typer.Option(
        4, "--concurrency", min=1, max=16, help="Conversations read from Intaris at once."
    ),
) -> None:
    """Record every chat a file was attached to before chat attachments were recorded.

    Reads the user messages of every live conversation from Intaris. Deleting files
    from before then stays unavailable until one run has read every conversation
    without a failure. Safe to interrupt and rerun: a rerun resumes after the last
    page read without a failure and never records an attachment twice.
    """
    from cognis.core.agent_registry import AgentRegistry
    from cognis.core.chat_attachment_backfill import backfill_chat_attachments
    from cognis.providers.auth.jwt import JWTAuthProvider
    from cognis.providers.guardrails.intaris import IntarisProvider

    config = load_config()

    async def run() -> int:
        engine = create_engine(config.database_url)
        guardrails = IntarisProvider(
            config.intaris_url,
            JWTAuthProvider(config.jwt_private_key_path, config.jwt_public_key_path),
        )
        started = time.monotonic()
        try:
            factory = create_session_factory(engine)
            report = await backfill_chat_attachments(
                factory, guardrails, AgentRegistry(factory), concurrency=concurrency
            )
        finally:
            await guardrails.client.aclose()
            await engine.dispose()
        if report.resumed_after:
            typer.echo(f"Resumed after conversation {report.resumed_after}")
        typer.echo(
            f"Read: {report.conversations} conversations, {report.sessions} sessions "
            f"({report.missing_sessions} unknown to Intaris, "
            f"{report.gap_sessions} with a gap in their history)"
        )
        typer.echo(f"Attachments: {report.attachments} found, {report.recorded} newly recorded")
        if report.failed:
            typer.echo(f"Failed (retried on the next run): {len(report.failed)}")
            for conversation_id, error in report.failed[:50]:
                typer.echo(f"  {conversation_id}: {error}")
        typer.echo(f"Completed: {'yes' if report.completed else 'no'}")
        typer.echo(f"Elapsed: {time.monotonic() - started:.0f} s")
        return 0 if report.completed else 1

    code = asyncio.run(run())
    if code:
        raise typer.Exit(code=code)


@artifacts_app.command("compress-backfill")
def compress_backfill(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report candidates and estimate savings; change nothing."
    ),
    min_size: int = typer.Option(
        codec.MIN_COMPRESS_BYTES, "--min-size", help="Smallest recorded size in bytes."
    ),
    namespace: list[str] = typer.Option([], "--namespace", help="Storage namespace (repeatable)."),
    purpose: list[str] = typer.Option(
        [], "--purpose", help="Artifact purpose, or 'deliverable' (repeatable)."
    ),
    limit: int | None = typer.Option(None, "--limit", min=1, help="Largest N candidates only."),
    min_age_minutes: int = typer.Option(
        int(MIN_AGE_FLOOR.total_seconds() // 60),
        "--min-age-minutes",
        min=int(MIN_AGE_FLOOR.total_seconds() // 60),
        help="Skip records updated more recently than this (at least 60).",
    ),
    sample: int = typer.Option(
        20, "--sample", min=0, help="Dry run: objects to compress in memory for the estimate."
    ),
) -> None:
    """Compress existing raw artifact objects that the current policy would compress.

    Runs largest first, one object at a time, and can be interrupted and rerun.
    """
    config = load_config()
    if config.artifact_compression != codec.ZSTD:
        typer.echo("COGNIS_ARTIFACT_COMPRESSION must be zstd on every controller first.")
        raise typer.Exit(code=2)
    selection = CandidateFilter(
        min_size=min_size,
        namespaces=frozenset(namespace),
        purposes=frozenset(purpose),
        min_age=timedelta(minutes=min_age_minutes),
        limit=limit,
    )

    async def run() -> int:
        engine = create_engine(config.database_url)
        try:
            return await backfill(create_session_factory(engine))
        finally:
            await engine.dispose()

    async def backfill(session_factory: async_sessionmaker[AsyncSession]) -> int:
        candidates = await list_candidates(session_factory, selection)
        store = _store(config)
        recorded = sum(candidate.size for candidate in candidates)
        typer.echo(f"Candidates: {len(candidates)} files, {_size(recorded)} recorded")
        started = time.monotonic()
        if dry_run:
            pending = await pending_raw(store, candidates)
            raw_bytes = sum(stored for _candidate, stored in pending)
            typer.echo(
                f"Stored raw: {len(pending)} files, {_size(raw_bytes)}; "
                f"already compressed or missing: {len(candidates) - len(pending)}"
            )
            measured = spread_sample(pending, sample)
            totals = await recompress_all(
                session_factory,
                store,
                [candidate for candidate, _stored in measured],
                publish=False,
                report=_report(len(measured)),
            )
            sampled = sum(stored for _candidate, stored in measured)
            saved = totals.original - totals.stored
            estimate = int(raw_bytes * saved / sampled) if sampled else 0
            typer.echo(f"Sample: {_summary(totals)}")
            typer.echo(f"Estimated savings: {_size(estimate)} of {_size(raw_bytes)}")
        else:
            totals = await recompress_all(
                session_factory,
                store,
                candidates,
                publish=True,
                report=_report(len(candidates)),
            )
            typer.echo(f"Done: {_summary(totals)}")
        typer.echo(f"Elapsed: {time.monotonic() - started:.0f} s")
        return 1 if totals.failed else 0

    code = asyncio.run(run())
    if code:
        raise typer.Exit(code=code)
