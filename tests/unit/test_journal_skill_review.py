"""The improvement review's deterministic signals and the notice view for outputs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cognis.core.workflow_rendering import WorkflowRenderer
from tests.unit.journal_skill_support import OWNER_ACTOR, JournalStore, create_journal, skill_text

JOURNAL = "art_" + "b" * 32
TOOL = "builtin:manage_schedules"


def review() -> dict[str, Any]:
    return json.loads(skill_text("workflows/journal-review.json"))


def step(name: str) -> dict[str, Any]:
    return next(item for item in review()["steps"] if item["name"] == name)


def journal(tmp_path: Path) -> JournalStore:
    return create_journal(tmp_path / "journal.duckdb", allowed_tools=[TOOL])


def item(store: JournalStore, item_id: str, kind: str, **fields: Any) -> None:
    """Store an item as it was written earlier; rows not stamped now() are not re-judged."""
    row = {
        "id": item_id,
        "kind": kind,
        "title": item_id,
        "agent_id": "riker",
        "owner": "agent:riker",
        "source": "chat",
        "source_ref": None,
        "state": "open",
        "urgency": "digest",
        "due_at": None,
        "next_at": None,
        "data": None,
        "created_at": "2026-01-01 00:00:00+00",
        "closed_at": None,
        **fields,
    }
    store.sql(
        "INSERT INTO j.items VALUES ($id, $kind, $title, $agent_id, $owner, $source, "
        "$source_ref, NULL, $state, $urgency, CAST($due_at AS TIMESTAMPTZ), "
        "CAST($next_at AS TIMESTAMPTZ), NULL, CAST($data AS JSON), NULL, "
        "CAST($created_at AS TIMESTAMPTZ), 'riker', CAST($created_at AS TIMESTAMPTZ), 'riker', "
        "CAST($closed_at AS TIMESTAMPTZ))",
        row,
        actor=OWNER_ACTOR,
        commit="fixture",
    )


def event(
    store: JournalStore, item_id: str | None, action: str, days_ago: float, detail: str = ""
) -> None:
    store.sql(
        "INSERT INTO j.events VALUES (now() - $days * INTERVAL 1 DAY, $item, 'riker', $action, $detail)",
        {"days": days_ago, "item": item_id, "action": action, "detail": detail},
        actor=OWNER_ACTOR,
        commit="fixture",
    )


def check(
    store: JournalStore,
    check_id: str,
    *,
    failures: int = 0,
    status_days_ago: float | None = 10,
    one_shot: bool = False,
) -> None:
    """A check whose status last changed days ago; None: it never ran."""
    store.sql(
        "INSERT INTO j.checks VALUES ($id, NULL, NULL, NULL, NULL, $tool, '{}', "
        "'SELECT 1 WHERE false', false, 30, true, 'riker', NULL, $one_shot, "
        "CASE WHEN $one_shot THEN now() + INTERVAL 1 DAY END, "
        "CASE WHEN $days IS NOT NULL THEN 'ok' END, now() - $days * INTERVAL 1 DAY, $failures)",
        {
            "id": check_id,
            "tool": TOOL,
            "one_shot": one_shot,
            "days": status_days_ago,
            "failures": failures,
        },
        actor=OWNER_ACTOR,
        commit="fixture",
    )


def ago(days: float) -> str:
    return f"now() - INTERVAL {int(days * 24)} HOUR"


def stamp(store: JournalStore, days: float) -> str:
    return store.query(f"SELECT CAST({ago(days)} AS VARCHAR) AS t")[0]["t"]


def run(store: JournalStore, name: str) -> dict[str, Any]:
    """Run a data_sql step of the review as the engine renders it; its outputs."""
    tool_call = step(name)["tool_call"]
    renderer = WorkflowRenderer()
    args = renderer.render_native(tool_call["args"], {"vars": {"journal": JOURNAL}})
    assert tool_call["tool"] == "data_sql" and args["sources"] == {"j": JOURNAL}
    value = store.sql(args["sql"], args.get("params"), actor="riker")
    return renderer.render_native(tool_call["outputs"], {"result": {"value": value}})


def signals(store: JournalStore) -> dict[str, Any]:
    """The signals step, where its condition routes, and the evidence by signal."""
    outputs = run(store, "signals")
    condition = step("has_signals")["condition"]
    route = WorkflowRenderer().render_expression(
        condition["if"], {"steps": {"signals": {"outputs": outputs}}}
    )
    # Lines read "- signal | subject | detail | n".
    evidence: dict[str, list[tuple[str, int]]] = {}
    for line in filter(None, outputs["evidence"].split("\n")):
        signal, subject, *_, n = line.removeprefix("- ").split(" | ")
        evidence.setdefault(signal, []).append((subject, int(n)))
    return {
        "route": condition["then"] if route else condition["else"],
        "count": outputs["signals"],
        "evidence": evidence,
        "outputs": outputs,
    }


def propose_prompt(store: JournalStore, found: dict[str, Any]) -> str:
    """The review agent's prompt as the engine renders it after the proposals step."""
    return WorkflowRenderer().render_text(
        step("propose")["prompt"],
        {
            "vars": {"journal": JOURNAL},
            "task": {"agent_id": "riker"},
            "steps": {
                "signals": {"outputs": found["outputs"]},
                "proposals": {"outputs": run(store, "proposals")},
            },
        },
    )


def test_a_journal_without_signals_ends_idle(tmp_path: Path) -> None:
    store = journal(tmp_path)
    # Healthy activity: a check that made an item yesterday, an item touched twice.
    check(store, "calendar")
    item(store, "rem:call", "reminder")
    event(store, "cal:1", "check", 1, "calendar: add")
    event(store, "rem:call", "update", 1)
    event(store, "rem:call", "snooze", 2)
    # Old evidence outside the 7 days.
    event(store, None, "check_gap", 9, "mail from Bob")

    result = signals(store)

    assert result["route"] == "idle" and result["count"] == 0
    assert result["evidence"] == {}
    idle = step("idle")["complete"]
    assert idle["notification"]["mode"] == "silent"


def test_each_signal_type_is_collected(tmp_path: Path) -> None:
    store = journal(tmp_path)
    event(store, None, "check_gap", 2, "mail from Bob about the invoice")
    check(store, "flaky", failures=2, status_days_ago=1)
    check(store, "quiet")
    check(store, "busy")
    event(store, "cal:1", "check", 1, "busy: update")
    check(store, "fresh", status_days_ago=1)
    check(store, "watch-once", one_shot=True)
    # Never ran: its age comes from when journal_add_check set it.
    check(store, "never-ran", status_days_ago=None)
    event(store, None, "checks", 9, "check never-ran set")
    check(store, "just-set", status_days_ago=None)
    event(store, None, "checks", 1, "check just-set set")
    item(store, "rem:stuck", "reminder", title="Renew the passport")
    for days in (1, 2, 3):
        event(store, "rem:stuck", "snooze", days)
    # Edits are not pushes, and two pushes are not yet a pattern.
    item(store, "rem:edited", "reminder")
    for days in (1, 2, 3):
        event(store, "rem:edited", "update", days)
    for days in (1, 2):
        event(store, "rem:edited", "snooze", days)
    item(store, "rem:closed", "reminder", state="done", closed_at=stamp(store, 1))
    for days in (1, 2, 3):
        event(store, "rem:closed", "snooze", days)
    for index, days in enumerate((1, 4)):
        item(
            store,
            f"health:backup:{index}",
            "crew_health",
            source="check:crew-health",
            source_ref="sched_backup:failing",
            created_at=stamp(store, days),
        )
    item(
        store,
        "health:once",
        "crew_health",
        source="check:crew-health",
        source_ref="sched_other:failing",
        created_at=stamp(store, 1),
    )
    newsletter = json.dumps({"sender": "News <news@example.org>"})
    friend = json.dumps({"sender": "Bob <bob@example.org>"})
    for index in range(3):
        for sender, data in (("news", newsletter), ("bob", friend)):
            item(
                store,
                f"mail:{sender}{index}",
                "triage",
                source="check:gmail-triage",
                source_ref=f"t-{sender}{index}",
                state="done",
                closed_at=stamp(store, 2),
                data=data,
            )
    # One of Bob's threads became a commitment.
    item(store, "commit:bob", "commitment", source="mail", source_ref="t-bob1")
    store.sql(
        "UPDATE j.items SET updated_at = now() - INTERVAL 1 DAY WHERE id = 'commit:bob'",
        actor=OWNER_ACTOR,
        commit="fixture",
    )

    result = signals(store)

    assert result["route"] == "proposals" and result["count"] == 7
    assert {signal: [n for _, n in rows] for signal, rows in result["evidence"].items()} == {
        "check_gap": [1],
        "failing_check": [2],
        "quiet_check": [0, 0],
        "pushed_item": [3],
        "recurring_health": [2],
        "noisy_source": [3],
    }
    subjects = {signal: [s for s, _ in rows] for signal, rows in result["evidence"].items()}
    assert subjects["failing_check"] == ["flaky"]
    assert subjects["quiet_check"] == ["never-ran", "quiet"]
    assert subjects["pushed_item"] == ["rem:stuck"]
    assert subjects["recurring_health"] == ["check:crew-health sched_backup:failing"]
    assert subjects["noisy_source"] == ["News <news@example.org>"]
    assert " | mail from Bob about the invoice | 1" in result["outputs"]["evidence"]


def test_recent_proposals_are_handed_over_for_dedup(tmp_path: Path) -> None:
    store = journal(tmp_path)
    event(store, None, "check_gap", 1, "parcel mail")
    item(
        store, "dec:improve-parcel-check", "decision", owner=OWNER_ACTOR, title="Add a parcel check"
    )
    item(
        store,
        "dec:improve-mute-news",
        "decision",
        owner=OWNER_ACTOR,
        state="dropped",
        closed_at=stamp(store, 10),
    )
    item(
        store,
        "dec:improve-old",
        "decision",
        owner=OWNER_ACTOR,
        state="dropped",
        closed_at=stamp(store, 40),
    )
    item(store, "dec:holiday", "decision", owner=OWNER_ACTOR)

    found = signals(store)
    proposals = run(store, "proposals")

    assert found["route"] == "proposals"
    assert proposals == {
        "total": 2,
        "listed": 2,
        "text": "- dec:improve-parcel-check | open | Add a parcel check\n"
        "- dec:improve-mute-news | dropped | dec:improve-mute-news",
    }
    prompt = propose_prompt(store, found)
    assert proposals["text"] in prompt and "(2 of 2 listed)" in prompt
    assert f"`{JOURNAL}`" in prompt and "| parcel mail | 1" in prompt


def test_a_busy_week_still_reaches_the_review_agent(tmp_path: Path) -> None:
    # data_sql drops a row past its result budget and the engine refuses an oversized
    # prompt; four-byte characters and escaped ones everywhere are the worst case.
    store = journal(tmp_path)
    long = '\U0001f4ec"\\\t\x7f' * 100
    store.sql(
        [
            "INSERT INTO j.checks SELECT 'check-' || i || $long, $long, NULL, NULL, NULL, $tool, "
            "'{}', 'SELECT 1 WHERE false', false, 30, true, 'riker', NULL, false, NULL, $long, "
            "now() - INTERVAL 10 DAY, i % 2 FROM range(30) r(i)",
            "INSERT INTO j.items SELECT 'rem:' || i || $long, 'reminder', $long, 'riker', "
            "'agent:riker', 'chat', $long, NULL, 'open', 'digest', NULL, NULL, NULL, NULL, NULL, "
            "TIMESTAMPTZ '2026-01-01', 'riker', TIMESTAMPTZ '2026-01-01', 'riker', NULL "
            "FROM range(30) r(i)",
            "INSERT INTO j.events SELECT now() - INTERVAL 1 DAY, 'rem:' || i || $long, 'riker', "
            "a, $long FROM range(30) r(i), (VALUES ('snooze'), ('snooze'), ('snooze'), "
            "('check_gap')) v(a)",
            "INSERT INTO j.items SELECT 'health:' || i || '-' || k, 'crew_health', $long, 'riker', "
            "'agent:riker', 'check:' || $long, i || $long, NULL, 'open', 'digest', NULL, NULL, "
            "NULL, NULL, NULL, now() - INTERVAL 1 DAY, 'riker', TIMESTAMPTZ '2026-01-01', "
            "'riker', NULL FROM range(30) r(i), range(2) s(k)",
            "INSERT INTO j.items SELECT 'mail:' || i || '-' || k, 'triage', $long, 'riker', "
            "'agent:riker', 'check:gmail-triage', i || '-' || k, NULL, 'done', 'silent', NULL, "
            "NULL, NULL, to_json({sender: i || $long}), NULL, TIMESTAMPTZ '2026-01-01', 'riker', "
            "TIMESTAMPTZ '2026-01-01', 'riker', now() - INTERVAL 1 DAY "
            "FROM range(30) r(i), range(3) s(k)",
            "INSERT INTO j.items SELECT 'dec:improve-' || i || $long, 'decision', $long, 'riker', "
            "$owner, 'review', NULL, NULL, 'open', 'digest', NULL, NULL, NULL, NULL, NULL, "
            "TIMESTAMPTZ '2026-01-01', 'riker', TIMESTAMPTZ '2026-01-01', 'riker', NULL "
            "FROM range(40) r(i)",
            # Newer short proposals whose one-byte DEL characters JSON-escape to six bytes.
            "INSERT INTO j.items SELECT 'dec:improve-del' || i, 'decision', $dels, 'riker', "
            "$owner, 'review', NULL, NULL, 'open', 'digest', NULL, NULL, NULL, NULL, NULL, "
            "TIMESTAMPTZ '2026-01-01', 'riker', TIMESTAMPTZ '2026-01-02', 'riker', NULL "
            "FROM range(40) r(i)",
        ],
        {"long": long, "dels": "\x7f" * 100, "tool": TOOL, "owner": OWNER_ACTOR},
        actor=OWNER_ACTOR,
        commit="busy week",
    )

    result = signals(store)

    # 30 gaps, 15 failing, 15 quiet, 30 pushed, 30 health, 30 noisy sources.
    assert result["route"] == "proposals" and result["count"] == 150
    assert "- check_gap | " in result["outputs"]["evidence"]
    proposals = run(store, "proposals")
    assert proposals["total"] == 80 and 40 < proposals["listed"] < 80
    prompt = propose_prompt(store, result)
    assert f"({proposals['listed']} of 80 listed)" in prompt
    assert "\t" not in prompt and "\x7f" not in prompt


NEW = (
    "SELECT id FROM j.v_notice WHERE kind IN ('decision', 'deadline') "
    "AND first_shown[$channel] IS NULL ORDER BY id"
)
DUE_AGAIN = (
    "SELECT id FROM j.v_notice WHERE kind IN ('decision', 'deadline') AND due_today "
    "AND last_shown[$channel] < today_start ORDER BY id"
)


def shown(store: JournalStore, item_id: str, channel: str, days_ago: float) -> None:
    store.sql(
        "INSERT INTO j.notify_log VALUES (now() - $days * INTERVAL 1 DAY, $item, $channel, "
        "'digest', NULL)",
        {"days": days_ago, "item": item_id, "channel": channel},
        actor="riker",
        commit="shown",
    )


def ids(store: JournalStore, sql: str, channel: str) -> list[str]:
    return [row["id"] for row in store.query(sql, {"channel": channel})]


def test_notice_view_tells_each_channel_what_is_new_and_what_is_due_again(
    tmp_path: Path,
) -> None:
    store = journal(tmp_path)
    tomorrow_noon = store.query(
        "SELECT CAST(timezone('Europe/Prague', date_trunc('day', timezone('Europe/Prague', now())) "
        "+ INTERVAL 36 HOUR) AS VARCHAR) AS t"
    )[0]["t"]
    item(store, "dec:new", "decision")
    item(store, "dl:overdue", "deadline", due_at=stamp(store, 2))
    item(store, "dl:later", "deadline", due_at=tomorrow_noon)
    item(store, "dl:seen-today", "deadline", due_at=stamp(store, 2))
    item(store, "dec:done", "decision", state="done", closed_at=stamp(store, 1))
    item(store, "rem:other-kind", "reminder")
    shown(store, "dl:overdue", "daily_brief", 3)
    shown(store, "dl:overdue", "daily_brief", 2)
    shown(store, "dl:later", "daily_brief", 2)
    shown(store, "dl:seen-today", "daily_brief", 0)

    assert ids(store, NEW, "daily_brief") == ["dec:new"]
    assert ids(store, DUE_AGAIN, "daily_brief") == ["dl:overdue"]
    # Another channel has its own history, with no setup.
    assert ids(store, NEW, "evening_summary") == [
        "dec:new",
        "dl:later",
        "dl:overdue",
        "dl:seen-today",
    ]
    assert ids(store, DUE_AGAIN, "evening_summary") == []
    [row] = store.query(
        "SELECT CAST(first_shown['daily_brief'] AS VARCHAR) AS first, "
        "CAST(last_shown['daily_brief'] AS VARCHAR) AS last FROM j.v_notice WHERE id = 'dl:overdue'"
    )
    assert row["first"] < row["last"]
