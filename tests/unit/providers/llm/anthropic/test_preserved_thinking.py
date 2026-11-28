"""Preserved thinking on the native Messages wire, per Anthropic's published contract.

Expected values come from the per-model tables in
https://platform.claude.com/docs/en/build-with-claude/thinking and
https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks,
from real /v1/messages behaviour recorded on 2026-11-19 (noted per test), and
from the thinking blocks each simulated response actually saw on the wire.
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from cognis.core.inference_preparation import prepare_native_account_replay
from cognis.models.config import ModelInfo
from cognis.models.usage import UsageAttemptStarted, UsageAttribution, UsageIdentity
from cognis.providers.llm.anthropic.integration import (
    NATIVE_CONTINUATION_REQUIRED_KWARG,
    NATIVE_REQUEST_CONTEXT_KWARG,
    NATIVE_TOOL_BUNDLE_KWARG,
    build_native_chain,
    build_native_request,
)
from cognis.providers.llm.anthropic.model_policy import validate_model_request
from cognis.providers.llm.anthropic.thinking_replay import seal_thinking_replay
from cognis.providers.llm.anthropic.transport import (
    AnthropicMessagesClient,
    _envelope_from_message,
    _payload,
    _request_headers,
)
from cognis.providers.llm.usage_binding import UsageBinding
from cognis.providers.llm.usage_capture import UsageCapture

OPUS = "claude-opus-5-5"
OPUS_5 = "claude-opus-5"
SONNET = "claude-sonnet-5-5"
GATEWAY = "https://gateway.example.test/v1/messages"
HAIKU = "claude-haiku-5-5"
FABLE = "claude-fable-5-2"
BINDING_BETA = "thinking-binding-controls-2026-08-01"
DROP_BLOCK = {"prefix_mismatch_behavior": "drop_block"}
TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
}


def _provider(
    provider_id: str = "anthropic", *, oauth: bool = False, api_base: str | None = None
) -> Any:
    config: dict[str, Any] = {
        "preset": "anthropic",
        "auth_config": {"mode": "oauth" if oauth else "secret"},
    }
    if api_base is not None:
        config |= {"api_base": api_base, "protocol": "anthropic_messages"}
    return SimpleNamespace(provider_id=provider_id, location="controller", config=config)


def _native(
    model: str,
    request_kwargs: dict[str, Any],
    *,
    messages: list[dict[str, Any]] | None = None,
    provider: Any = None,
) -> tuple[Any, dict[str, Any], dict[str, str]]:
    context, request, bundle = build_native_request(
        provider=provider or _provider(),
        model=model,
        model_info=ModelInfo(model_id=model),
        messages=messages or [{"role": "user", "content": "hello"}],
        request_kwargs=request_kwargs,
        credential_ref="$credential:anthropic",
    )
    wire = _payload(context, request, bundle, stream=False)
    return context, wire, _request_headers(context, "credential", request, wire)


class Conversation:
    """Drive a session through the native request builder and wire boundary.

    ``produced_after`` records, for every signature, the thinking block that
    preceded it on the wire when the model produced it. That is the documented
    "unbroken run" oracle: a block sent back must follow the same block again.
    """

    def __init__(self, model: str, *, frozen: bool = False) -> None:
        self.model = model
        self.history: list[dict[str, Any]] = [
            {"role": "system", "content": "Stable instructions"},
            {"role": "user", "content": "Turn 1"},
        ]
        self.produced_after: dict[str, str | None] = {}
        # The agent loop freezes one context and tool bundle per chain and
        # requires the latest native envelope to continue it exactly.
        self.frozen: dict[str, Any] | None = None
        if frozen:
            context, bundle = build_native_chain(
                provider=_provider(),
                model=model,
                model_info=ModelInfo(model_id=model),
                exposed_tools=[deepcopy(TOOL)],
                alias_map={},
                stable_id_map={"read_file": "read_file"},
                argument_alias_map={},
                thinking={"type": "adaptive"},
                credential_ref="$credential:anthropic",
            )
            self.frozen = {
                NATIVE_CONTINUATION_REQUIRED_KWARG: True,
                NATIVE_REQUEST_CONTEXT_KWARG: context.to_dict(),
                NATIVE_TOOL_BUNDLE_KWARG: bundle.to_dict(),
            }

    def wire(
        self,
        *,
        model: str | None = None,
        provider_id: str = "anthropic",
        api_base: str | None = None,
    ) -> Any:
        chain = self.frozen or {}
        context, request, bundle = build_native_request(
            provider=_provider(provider_id, api_base=api_base),
            model=model or self.model,
            model_info=ModelInfo(model_id=model or self.model),
            messages=self.history,
            request_kwargs={
                "tools": [deepcopy(TOOL)],
                "thinking": {"type": "adaptive"},
                **chain,
            },
            credential_ref="$credential:anthropic",
        )
        if self.frozen:
            assert context.to_dict() == self.frozen[NATIVE_REQUEST_CONTEXT_KWARG]
        return context, _payload(context, request, bundle, stream=False), bundle

    def sent_thinking(self, **kwargs: Any) -> list[str]:
        _, wire, _ = self.wire(**kwargs)
        return _thinking(wire)

    def respond(
        self,
        signature: str,
        *,
        calls: tuple[str, ...] = (),
        stop_reason: str | None = None,
        model: str | None = None,
        provider_id: str = "anthropic",
        api_base: str | None = None,
    ) -> None:
        context, wire, bundle = self.wire(model=model, provider_id=provider_id, api_base=api_base)
        sent = _thinking(wire)
        self.produced_after[signature] = sent[-1] if sent else None
        blocks: list[dict[str, Any]] = [
            {"type": "thinking", "thinking": "", "signature": signature}
        ]
        blocks += [
            {
                "type": "tool_use",
                "id": call_id,
                "name": bundle.bindings[0].wire_name,
                "input": {"path": f"{call_id}.md"},
            }
            for call_id in calls
        ]
        if not calls:
            blocks.append({"type": "text", "text": f"Text after {signature}"})
        envelope = _envelope_from_message(
            {
                "id": f"msg_{signature}",
                "model": context.model,
                "content": blocks,
                "stop_reason": stop_reason or ("tool_use" if calls else "end_turn"),
            },
            bundle=bundle,
            provider_fingerprint=context.chain_id,
            model_fingerprint=context.model,
            thinking_fingerprint=context.thinking_fingerprint,
        )
        sealed = seal_thinking_replay(envelope, context, wire).to_dict()
        self.history.append(
            {
                "role": "assistant",
                "content": None if calls else f"Text after {signature}",
                "_anthropic_native_envelope": sealed,
            }
        )

    def tool_result(self, call_id: str, content: str) -> None:
        self.history.append({"role": "tool", "tool_call_id": call_id, "content": content})

    def user(self, text: str) -> None:
        self.history.append({"role": "user", "content": text})

    def rewrite_result(self, call_id: str) -> None:
        message = next(
            item
            for item in self.history
            if item.get("role") == "tool" and item.get("tool_call_id") == call_id
        )
        message["content"] = f"[Tool result cleared. read_tool_output(call_id='{call_id}')]"

    def assert_unbroken(self, sent: list[str]) -> None:
        assert self.produced_after[sent[0]] is None
        for previous, block in zip(sent, sent[1:], strict=False):
            assert self.produced_after[block] == previous


def _thinking(wire: dict[str, Any]) -> list[str]:
    return [
        block["signature"]
        for message in wire["messages"]
        for block in message["content"]
        if block.get("type") == "thinking"
    ]


def _block_ids(wire: dict[str, Any], kind: str, key: str) -> list[str]:
    return [
        block[key]
        for message in wire["messages"]
        for block in message["content"]
        if block.get("type") == kind
    ]


def _two_turns(model: str, *, frozen: bool = False) -> Conversation:
    conversation = Conversation(model, frozen=frozen)
    conversation.respond("A1", calls=("call_1",))
    conversation.tool_result("call_1", "result one " * 50)
    conversation.respond("A2")
    conversation.user("Turn 2")
    conversation.respond("B1", calls=("call_2",))
    conversation.tool_result("call_2", "result two " * 50)
    conversation.respond("B2")
    conversation.user("Turn 3")
    return conversation


@pytest.mark.parametrize("model", [OPUS, SONNET, FABLE])
@pytest.mark.parametrize(
    ("rewritten", "kept"),
    [("call_1", ["A1"]), ("call_2", ["A1", "A2", "B1"])],
)
def test_projection_drops_only_thinking_after_the_rewritten_result(
    model: str, rewritten: str, kept: list[str]
) -> None:
    conversation = _two_turns(model)
    assert conversation.sent_thinking() == ["A1", "A2", "B1", "B2"]

    conversation.rewrite_result(rewritten)

    assert conversation.sent_thinking() == kept


def test_tool_loop_after_a_projection_keeps_its_thinking_without_a_gap() -> None:
    conversation = _two_turns(OPUS)
    conversation.rewrite_result("call_2")
    conversation.respond("C1", calls=("call_3",))
    conversation.tool_result("call_3", "result three")

    sent = conversation.sent_thinking()
    assert sent == ["A1", "A2", "B1", "C1"]
    conversation.assert_unbroken(sent)

    conversation.respond("C2")
    conversation.user("Turn 4")
    sent = conversation.sent_thinking()
    assert sent == ["A1", "A2", "B1", "C1", "C2"]
    conversation.assert_unbroken(sent)


def test_valid_open_loop_thinking_is_sent_back_unchanged() -> None:
    conversation = _two_turns(OPUS)
    conversation.respond("C1", calls=("call_3",))
    conversation.tool_result("call_3", "result three")
    conversation.respond("C2", calls=("call_4",))
    conversation.tool_result("call_4", "result four")

    _, wire, _ = conversation.wire()

    assert wire["messages"][-2]["content"][0] == {
        "type": "thinking",
        "thinking": "",
        "signature": "C2",
    }
    assert _thinking(wire) == ["A1", "A2", "B1", "B2", "C1", "C2"]
    conversation.assert_unbroken(_thinking(wire))


@pytest.mark.parametrize("model", [OPUS, SONNET])
def test_rewrite_inside_the_open_tool_loop_leaves_out_only_the_invalidated_blocks(
    model: str,
) -> None:
    """A within-turn projection invalidates the open loop's later thinking.

    Real API, Opus 5.5 and Sonnet 5.5: after clearing the loop's first tool
    result, (a) leaving the stale block out, (b) sending it with drop_block and
    (c) sending it without block_binding all returned 200 with identical input
    tokens; (b) and (c) reported it as thinking_dropped/prefix_binding_mismatch,
    and every continuation re-fetched the cleared result. Leaving it out
    locally is that same input, and needs no beta on any endpoint.
    """
    conversation = _two_turns(model)
    conversation.respond("C1", calls=("call_3",))
    conversation.tool_result("call_3", "result three " * 50)
    conversation.respond("C2", calls=("call_4",))
    conversation.tool_result("call_4", "result four")

    conversation.rewrite_result("call_3")
    _, wire, _ = conversation.wire()

    assert _thinking(wire) == ["A1", "A2", "B1", "B2", "C1"]
    assert _block_ids(wire, "tool_use", "id")[-2:] == ["call_3", "call_4"]
    assert _block_ids(wire, "tool_result", "tool_use_id")[-2:] == ["call_3", "call_4"]


@pytest.mark.parametrize("frozen", [False, True])
def test_parallel_tool_results_continue_with_the_calling_thinking(frozen: bool) -> None:
    conversation = _two_turns(OPUS, frozen=frozen)
    conversation.respond("P1", calls=("call_a", "call_b"))
    conversation.tool_result("call_a", "result a " * 50)
    conversation.tool_result("call_b", "result b " * 50)

    _, wire, _ = conversation.wire()
    assert _thinking(wire) == ["A1", "A2", "B1", "B2", "P1"]
    assert wire["messages"][-1]["content"][0]["tool_use_id"] == "call_a"
    assert wire["messages"][-1]["content"][1]["tool_use_id"] == "call_b"

    conversation.respond("P2", calls=("call_c",))
    conversation.tool_result("call_c", "result c")
    sent = conversation.sent_thinking()
    assert sent == ["A1", "A2", "B1", "B2", "P1", "P2"]
    conversation.assert_unbroken(sent)

    # Clearing either parallel result invalidates only thinking produced after it.
    for call_id in ("call_b", "call_a"):
        conversation.rewrite_result(call_id)
        assert conversation.sent_thinking() == ["A1", "A2", "B1", "B2", "P1"]


@pytest.mark.parametrize("frozen", [False, True])
def test_pause_turn_continuation_keeps_the_paused_thinking(frozen: bool) -> None:
    conversation = _two_turns(OPUS, frozen=frozen)
    conversation.respond("S1", stop_reason="pause_turn")

    _, wire, _ = conversation.wire()
    assert wire["messages"][-1]["role"] == "assistant"
    assert wire["messages"][-1]["content"][0] == {
        "type": "thinking",
        "thinking": "",
        "signature": "S1",
    }

    conversation.respond("S2", calls=("call_s",))
    conversation.tool_result("call_s", "result s")
    sent = conversation.sent_thinking()
    assert sent == ["A1", "A2", "B1", "B2", "S1", "S2"]
    conversation.assert_unbroken(sent)

    conversation.rewrite_result("call_2")
    assert conversation.sent_thinking() == ["A1", "A2", "B1"]


def test_model_and_account_switches_keep_every_block_on_the_wire() -> None:
    """preserved-thinking#switching-models: keep sending the whole conversation.

    Real API: Opus 5.5 blocks went unread by Sonnet 5.5 (model_binding_mismatch)
    and Sonnet 5.5 blocks by another account (end_user_binding_mismatch), both
    200 without an error; Fable 5.2 and another account read Opus 5.5 blocks.
    """
    conversation = _two_turns(OPUS)
    for target in (FABLE, SONNET):
        assert conversation.sent_thinking(model=target) == ["A1", "A2", "B1", "B2"]
    assert conversation.sent_thinking(provider_id="anthropic-lumilens") == [
        "A1",
        "A2",
        "B1",
        "B2",
    ]

    conversation.respond("F1", model=FABLE)
    conversation.user("Back on Opus")
    conversation.respond("O1", provider_id="anthropic-lumilens")
    conversation.user("Continue")

    # Fable 5.2 thinking is account-bound, so O1 was produced without F1 on the
    # other account. Each account keeps an unbroken run of what it saw.
    sent = conversation.sent_thinking()
    assert sent == ["A1", "A2", "B1", "B2", "F1"]
    conversation.assert_unbroken(sent)
    sent = conversation.sent_thinking(provider_id="anthropic-lumilens")
    assert sent == ["A1", "A2", "B1", "B2", "O1"]
    conversation.assert_unbroken(sent)


def test_switch_to_an_earlier_model_leaves_preserved_thinking_out() -> None:
    conversation = _two_turns(OPUS)

    assert conversation.sent_thinking(model=OPUS_5) == []
    assert conversation.sent_thinking() == ["A1", "A2", "B1", "B2"]


def test_switch_from_an_earlier_model_keeps_its_valid_thinking() -> None:
    """Opus 5 blocks carry no prefix binding, so Opus 5.5 gets them unchecked.

    preserved-thinking#earlier-models and #switching-models: keep sending the
    whole conversation; the API decides what the new model reads.
    """
    conversation = _two_turns(OPUS_5)
    assert conversation.sent_thinking() == ["A1", "A2", "B1", "B2"]

    assert conversation.sent_thinking(model=OPUS) == ["A1", "A2", "B1", "B2"]
    conversation.respond("N1", model=OPUS, calls=("call_n",))
    conversation.tool_result("call_n", "result n")
    sent = conversation.sent_thinking(model=OPUS)
    assert sent == ["A1", "A2", "B1", "B2", "N1"]
    conversation.assert_unbroken(sent)

    # Clearing an Opus 5 result leaves the Opus 5 blocks (not prefix-checked)
    # and drops only the Opus 5.5 block produced after the change.
    conversation.rewrite_result("call_1")
    assert conversation.sent_thinking(model=OPUS) == ["A1", "A2", "B1", "B2"]


_SAME_AND_NEWER = [(SONNET, SONNET), (OPUS, OPUS), (OPUS_5, OPUS_5), (OPUS_5, OPUS)]


@pytest.mark.parametrize(("model", "target"), _SAME_AND_NEWER)
def test_thinking_never_crosses_to_another_endpoint(model: str, target: str) -> None:
    """Signed thinking (and its summaries) stays with the endpoint it came from.

    The boundary holds whatever the request model's prefix policy, including an
    Opus 5 conversation moved to a custom native Opus 5 route.
    """
    conversation = _two_turns(model)

    for provider_id in ("anthropic", "anthropic-lumilens"):
        assert (
            conversation.sent_thinking(model=target, provider_id=provider_id, api_base=GATEWAY)
            == []
        )
    # Back on Anthropic's API the conversation's thinking is intact.
    assert conversation.sent_thinking(model=target) == ["A1", "A2", "B1", "B2"]


@pytest.mark.parametrize(("model", "target"), _SAME_AND_NEWER)
def test_gateway_thinking_stays_with_its_provider_and_endpoint(model: str, target: str) -> None:
    conversation = Conversation(model)
    conversation.respond("G1", calls=("call_g",), api_base=GATEWAY)
    conversation.tool_result("call_g", "result g")

    assert conversation.sent_thinking(model=target, api_base=GATEWAY) == ["G1"]
    # Another account on the same gateway is another trust boundary.
    other_account = conversation.sent_thinking(
        model=target, provider_id="other-account", api_base=GATEWAY
    )
    assert other_account == []
    other_gateway = conversation.sent_thinking(
        model=target, api_base="https://other.example.test/v1/messages"
    )
    assert other_gateway == []
    assert conversation.sent_thinking(model=target) == []


@pytest.mark.parametrize("target", [OPUS_5, OPUS])
def test_older_model_thinking_stays_with_its_account_on_anthropics_api(target: str) -> None:
    conversation = _two_turns(OPUS_5)

    assert conversation.sent_thinking(model=target, provider_id="anthropic-lumilens") == []


@pytest.mark.parametrize("model", [SONNET, HAIKU, FABLE])
def test_account_bound_thinking_goes_only_back_to_its_own_account(model: str) -> None:
    """preserved-thinking#account-bound-thinking: these models' blocks work only
    in the producing account. Production, Sonnet 5.5 alternating between two
    OAuth accounts: every block of the other account came back as
    thinking_dropped/end_user_binding_mismatch, so it is left out locally.
    """
    conversation = Conversation(model)
    conversation.respond("A1", calls=("call_1",))
    conversation.tool_result("call_1", "result one")
    conversation.respond("L1", calls=("call_2",), provider_id="anthropic-lumilens")
    conversation.tool_result("call_2", "result two")
    conversation.respond("A2", calls=("call_3",))
    conversation.tool_result("call_3", "result three")
    conversation.respond("L2", calls=("call_4",), provider_id="anthropic-lumilens")
    conversation.tool_result("call_4", "result four")

    on_anthropic = conversation.sent_thinking()
    on_lumilens = conversation.sent_thinking(provider_id="anthropic-lumilens")

    assert on_anthropic == ["A1", "A2"]
    assert on_lumilens == ["L1", "L2"]
    conversation.assert_unbroken(on_anthropic)
    conversation.assert_unbroken(on_lumilens)
    # Tool groups stay complete; only the unreadable reasoning is left out.
    _, wire, _ = conversation.wire()
    assert _block_ids(wire, "tool_use", "id") == ["call_1", "call_2", "call_3", "call_4"]


def test_prefix_tracker_sees_the_sent_blocks_not_the_canonical_replay_fields() -> None:
    """Production: cold replay rebuilt bounded canonical tool-call arguments
    while the native blocks, and the provider cache, stayed unchanged; comparing
    pre-conversion messages reported a false rewrite."""
    from cognis.providers.llm.prefix_divergence import PromptPrefixTracker

    conversation = Conversation(SONNET)
    conversation.respond("S1", calls=("call_1",))
    conversation.tool_result("call_1", "result one")
    tracker = PromptPrefixTracker()

    def observe() -> Any:
        _, wire, _ = conversation.wire()
        return tracker.observe_anthropic_payload(
            session_id="sess_1",
            provider_id="anthropic",
            model=SONNET,
            llm_request_id="llmr_1",
            payload=wire,
        )

    observe()
    conversation.history[-2]["tool_calls"] = [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"[bounded]"}'},
        }
    ]
    assert observe() is None

    conversation.user("Turn 2")
    assert observe() is None
    conversation.rewrite_result("call_1")
    result = observe()
    assert result is not None
    assert result["channel"] == "anthropic_messages"


def test_history_sealed_before_account_binding_loses_its_run_once_without_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollout: a writer without account binding sealed B1 and O1 over a request
    that still carried account A's A1. The documented one-time loss drops that
    run on account B; nothing from A is sent and no kept block follows a gap."""
    from cognis.providers.llm.anthropic import thinking_replay

    current = thinking_replay.anthropic_model_policy
    monkeypatch.setattr(
        thinking_replay,
        "anthropic_model_policy",
        lambda model: replace(current(model), binds_thinking_to_account=False),
    )
    conversation = Conversation(SONNET)
    conversation.respond("A1", calls=("call_1",))
    conversation.tool_result("call_1", "result one")
    conversation.respond("B1", calls=("call_2",), provider_id="anthropic-lumilens")
    conversation.tool_result("call_2", "result two")
    conversation.respond("O1", calls=("call_3",), model=OPUS, provider_id="anthropic-lumilens")
    conversation.tool_result("call_3", "result three")
    # The old writer sent A1 to the other account.
    assert conversation.produced_after["B1"] == "A1"
    monkeypatch.setattr(thinking_replay, "anthropic_model_policy", current)

    assert conversation.sent_thinking(provider_id="anthropic-lumilens") == []
    conversation.respond("B2", calls=("call_4",), provider_id="anthropic-lumilens")
    conversation.tool_result("call_4", "result four")
    _, wire, _ = conversation.wire(provider_id="anthropic-lumilens")
    sent = _thinking(wire)
    assert sent == ["B2"]
    conversation.assert_unbroken(sent)
    # The tool loop itself stays complete.
    assert _block_ids(wire, "tool_use", "id") == ["call_1", "call_2", "call_3", "call_4"]
    assert _block_ids(wire, "tool_result", "tool_use_id") == [
        "call_1",
        "call_2",
        "call_3",
        "call_4",
    ]


def test_account_fallback_leaves_out_the_active_groups_account_bound_thinking() -> None:
    """A fallback rebinds the open tool group to the new account; its Sonnet 5.5
    thinking is still the old account's and must not be sent there."""
    conversation = Conversation(SONNET, frozen=True)
    conversation.respond("A1", calls=("call_1",))
    conversation.tool_result("call_1", "result one")
    assert conversation.frozen is not None
    source = {
        key: conversation.frozen[key]
        for key in (NATIVE_REQUEST_CONTEXT_KWARG, NATIVE_TOOL_BUNDLE_KWARG)
    }
    context, bundle = build_native_chain(
        provider=_provider("anthropic-lumilens"),
        model=SONNET,
        model_info=ModelInfo(model_id=SONNET),
        exposed_tools=[deepcopy(TOOL)],
        alias_map={},
        stable_id_map={"read_file": "read_file"},
        argument_alias_map={},
        thinking={"type": "adaptive"},
        credential_ref="$credential:anthropic",
    )
    target = {
        NATIVE_REQUEST_CONTEXT_KWARG: context.to_dict(),
        NATIVE_TOOL_BUNDLE_KWARG: bundle.to_dict(),
    }

    replay = prepare_native_account_replay(
        conversation.history, source, target, continuation_required=True
    )
    context, request, bundle = build_native_request(
        provider=_provider("anthropic-lumilens"),
        model=SONNET,
        model_info=ModelInfo(model_id=SONNET),
        messages=replay,
        request_kwargs={
            "tools": [deepcopy(TOOL)],
            "thinking": {"type": "adaptive"},
            NATIVE_CONTINUATION_REQUIRED_KWARG: True,
            **target,
        },
        credential_ref="$credential:anthropic",
    )
    wire = _payload(context, request, bundle, stream=False)

    assert _thinking(wire) == []
    assert _block_ids(wire, "tool_use", "id") == ["call_1"]
    assert _block_ids(wire, "tool_result", "tool_use_id") == ["call_1"]
    # Back on the producing account the block is intact.
    assert conversation.sent_thinking() == ["A1"]


def test_legacy_thinking_without_provenance_never_reaches_an_earlier_model() -> None:
    legacy = [
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": "answer",
            "_anthropic_thinking_blocks": [
                {"type": "thinking", "thinking": "", "signature": "old-signature"}
            ],
        },
        {"role": "user", "content": "continue"},
    ]
    for api_base in (None, GATEWAY):
        _, wire, _ = _native(
            OPUS_5,
            {"thinking": {"type": "adaptive"}},
            messages=legacy,
            provider=_provider(api_base=api_base),
        )
        assert wire["messages"][1]["content"] == [{"type": "text", "text": "answer"}]


@pytest.mark.parametrize("oauth", [False, True])
@pytest.mark.parametrize("thinking", [None, {"type": "adaptive"}])
@pytest.mark.parametrize("model", [OPUS, FABLE, "claude-fable-5-1", HAIKU])
def test_official_endpoint_sends_drop_block_with_the_binding_beta(
    model: str, thinking: dict[str, Any] | None, oauth: bool
) -> None:
    _, wire, headers = _native(
        model, {"thinking": thinking} if thinking else {}, provider=_provider(oauth=oauth)
    )

    assert wire["thinking"] == {"type": "adaptive", "block_binding": DROP_BLOCK}
    assert BINDING_BETA in headers["anthropic-beta"].split(",")


def test_custom_endpoint_gets_no_unnegotiated_binding_controls() -> None:
    _, wire, headers = _native(
        OPUS,
        {"thinking": {"type": "adaptive"}},
        provider=_provider(api_base="https://gateway.example.test/v1/messages"),
    )

    assert wire["thinking"] == {"type": "adaptive"}
    assert BINDING_BETA not in headers.get("anthropic-beta", "")


@pytest.mark.parametrize("api_base", [None, "https://gateway.example.test/v1/messages"])
def test_caller_supplied_block_binding_is_sent_as_is_with_its_beta(api_base: str | None) -> None:
    binding = {"prefix_mismatch_behavior": "error"}
    _, wire, headers = _native(
        OPUS,
        {"thinking": {"type": "adaptive", "block_binding": binding}},
        provider=_provider(api_base=api_base),
    )

    assert wire["thinking"] == {"type": "adaptive", "block_binding": binding}
    assert BINDING_BETA in headers["anthropic-beta"].split(",")


@pytest.mark.parametrize(
    ("model", "thinking", "output_config"),
    [
        (SONNET, {"type": "between_tools"}, {"effort": "high"}),
        (HAIKU, {"type": "disabled"}, None),
    ],
)
def test_block_binding_is_not_sent_with_thinking_off(
    model: str, thinking: dict[str, Any], output_config: dict[str, Any] | None
) -> None:
    kwargs = {"thinking": thinking, **({"output_config": output_config} if output_config else {})}
    _, wire, headers = _native(model, kwargs)

    assert wire["thinking"] == thinking
    assert BINDING_BETA not in headers.get("anthropic-beta", "")
    with pytest.raises(ValueError, match="block_binding is rejected while thinking is off"):
        validate_model_request(
            model, {**kwargs, "thinking": {**thinking, "block_binding": DROP_BLOCK}}
        )


def test_models_without_preserved_thinking_get_no_binding_controls() -> None:
    _, wire, headers = _native("claude-opus-5", {"thinking": {"type": "adaptive"}})

    assert wire["thinking"] == {"type": "adaptive"}
    assert "anthropic-beta" not in headers


# build-with-claude/thinking#configuring-thinking (per-model table) and
# #response-prefill-and-forced-tool-use.
_NO_DISABLED = [OPUS, SONNET, FABLE, "claude-mythos-5-2", "claude-fable-5-1", "claude-mythos-5-1"]
_NO_FORCED_TOOLS = _NO_DISABLED
_NO_MANUAL = [
    *_NO_DISABLED,
    HAIKU,
    "claude-fable-5",
    "claude-mythos-5",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
]
_MANUAL = ["claude-mythos-preview", "claude-opus-4-6", "claude-sonnet-4-6", "claude-opus-4-5"]
_MANUAL_THINKING = {"type": "enabled", "budget_tokens": 2048}


@pytest.mark.parametrize("model", _NO_DISABLED)
def test_models_that_cannot_turn_thinking_off_reject_disabled(model: str) -> None:
    with pytest.raises(ValueError):
        validate_model_request(model, {"thinking": {"type": "disabled"}})
    with pytest.raises(ValueError):
        validate_model_request(model, {"reasoning_effort": "none"})


@pytest.mark.parametrize("model", [HAIKU, "claude-opus-5"])
def test_disabled_thinking_is_limited_to_high_effort_or_below(model: str) -> None:
    for effort in ("low", "medium", "high"):
        validate_model_request(
            model, {"thinking": {"type": "disabled"}, "output_config": {"effort": effort}}
        )
    for effort in ("xhigh", "max"):
        with pytest.raises(ValueError, match="high effort or below"):
            validate_model_request(
                model, {"thinking": {"type": "disabled"}, "output_config": {"effort": effort}}
            )


@pytest.mark.parametrize("model", _NO_MANUAL)
def test_adaptive_only_models_reject_manual_budgets(model: str) -> None:
    with pytest.raises(ValueError, match="manual thinking budgets"):
        validate_model_request(model, {"thinking": _MANUAL_THINKING})


@pytest.mark.parametrize("model", _MANUAL)
def test_manual_budgets_pass_where_documented(model: str) -> None:
    validate_model_request(model, {"thinking": _MANUAL_THINKING})


_FORCED = ("required", {"type": "any"}, {"type": "tool", "name": "read_file"})


@pytest.mark.parametrize("model", _NO_FORCED_TOOLS)
def test_models_that_reject_forced_tool_choice_on_every_request(model: str) -> None:
    for choice in _FORCED:
        with pytest.raises(ValueError, match="forced tool choice"):
            validate_model_request(model, {"thinking": {"type": "adaptive"}, "tool_choice": choice})


@pytest.mark.parametrize("model", [HAIKU, "claude-opus-5", "claude-fable-5", "claude-sonnet-5"])
def test_adaptive_thinking_accepts_forced_tool_choice(model: str) -> None:
    for choice in _FORCED:
        validate_model_request(model, {"thinking": {"type": "adaptive"}, "tool_choice": choice})
        validate_model_request(model, {"tool_choice": choice})
    _native(model, {"tools": [deepcopy(TOOL)], "tool_choice": "required"})


@pytest.mark.parametrize("model", _MANUAL)
def test_manual_thinking_rejects_forced_tool_choice(model: str) -> None:
    for choice in _FORCED:
        with pytest.raises(ValueError, match="Manual extended thinking"):
            validate_model_request(model, {"thinking": _MANUAL_THINKING, "tool_choice": choice})


@pytest.mark.parametrize("model", [OPUS, HAIKU, FABLE, "claude-opus-5"])
def test_between_tools_is_only_a_sonnet_55_setting(model: str) -> None:
    with pytest.raises(ValueError):
        validate_model_request(model, {"thinking": {"type": "between_tools"}})


async def _credential(_ref: str) -> str:
    return "test-key"


_TRANSFORMATIONS = [
    {
        "type": "thinking_dropped",
        "path": "messages.1.content.0",
        "reason": "prefix_binding_mismatch",
    },
    {
        "type": "thinking_dropped",
        "path": "messages.3.content.0",
        "reason": "prefix_binding_mismatch",
    },
    {
        "type": "thinking_dropped",
        "path": "messages.5.content.0",
        "reason": "model_binding_mismatch",
    },
    {"type": "thinking_dropped", "path": "messages.7.content.0", "reason": "secret <reason>"},
    {"type": "<arbitrary upstream text>", "path": "messages.9", "reason": "model_binding_mismatch"},
    "not an object",
    # Malformed upstream fields: unhashable values must not break the request.
    {"type": {"nested": "object"}, "reason": "prefix_binding_mismatch"},
    {"type": "thinking_dropped", "reason": ["array"]},
    {"type": ["thinking_dropped"], "reason": {"a": 1}},
]


ANTHROPIC_REQUEST_ID = "req_011Cgwajt6cY4w59aJs8gBqc"


class _UsageSink:
    def __init__(self) -> None:
        self.offers: list[Any] = []

    def try_emit(self, observation: Any) -> bool:
        self.offers.append(observation)
        return True


def _usage_binding(sink: _UsageSink) -> UsageBinding:
    capture = UsageCapture(
        sink=sink, controller_owner_id="controller-test", coverage_epoch_id="coverage-test"
    )
    request = capture.request(
        attribution=UsageAttribution(
            identity=UsageIdentity(
                principal_subject="actor@example.com",
                principal_type="user",
                usage_subject_kind="user",
                usage_subject_id="actor@example.com",
            ),
            purpose="chat",
        ),
        request_id="llmr_test",
    )
    return UsageBinding(request, "anthropic", OPUS)


async def _generate(
    streaming: bool,
    transformations: Any,
    *,
    request_id_header: str | None = ANTHROPIC_REQUEST_ID,
    usage_binding: UsageBinding | None = None,
    api_base: str | None = None,
) -> dict[str, Any]:
    """One native generation whose response reports ``transformations``."""
    response_headers = {"request-id": request_id_header} if request_id_header else {}
    thinking: dict[str, Any] = {"type": "adaptive"}
    if api_base is not None:
        # A custom endpoint gets the beta only on explicit opt-in.
        thinking["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
    context, request, bundle = build_native_request(
        provider=_provider(api_base=api_base),
        model=OPUS,
        model_info=ModelInfo(model_id=OPUS),
        messages=[{"role": "user", "content": "hello"}],
        request_kwargs={"thinking": thinking},
        credential_ref="$credential:anthropic",
    )
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": OPUS,
        "content": [{"type": "text", "text": "Done"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }

    def handler(http_request: httpx.Request) -> httpx.Response:
        assert BINDING_BETA in http_request.headers["anthropic-beta"]
        if not streaming:
            return httpx.Response(
                200,
                json={**message, "input_transformations": transformations},
                headers=response_headers,
            )
        events = [
            # A mid-stream fallback replaces the message_start value.
            {
                "type": "message_start",
                "message": {
                    **message,
                    "content": [],
                    "stop_reason": None,
                    "input_transformations": [],
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Done"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 2},
                "input_transformations": transformations,
            },
            {"type": "message_stop"},
        ]
        return httpx.Response(
            200,
            text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events),
            headers=response_headers,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = AnthropicMessagesClient(_credential, http_client=http)
        call: dict[str, Any] = dict(
            provider_fingerprint=context.chain_id,
            model_fingerprint=OPUS,
            usage_binding=usage_binding,
        )
        if streaming:
            chunks = [chunk async for chunk in client.stream(context, request, bundle, **call)]
            return chunks[-1]
        return await client.complete(context, request, bundle, **call)


def _transformation_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "Anthropic input transformations"]


@pytest.mark.parametrize("streaming", [False, True])
async def test_input_transformations_are_logged_as_allowlisted_counts_only(
    streaming: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="cognis.providers.llm.anthropic.transport")
    sink = _UsageSink()

    result = await _generate(streaming, _TRANSFORMATIONS, usage_binding=_usage_binding(sink))

    assert result["anthropic_native_envelope"]["native_blocks"] == [
        {"type": "text", "text": "Done"}
    ]
    [started] = [o for o in sink.offers if isinstance(o, UsageAttemptStarted)]
    records = _transformation_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].extra_data == {
        "provider_id": "anthropic",
        "model": OPUS,
        "llm_request_id": "llmr_test",
        "attempt_id": started.context.trace.attempt_id,
        "provider_request_id": ANTHROPIC_REQUEST_ID,
        "transformations": 9,
        "transformation_counts": {
            "thinking_dropped:model_binding_mismatch": 1,
            "thinking_dropped:prefix_binding_mismatch": 2,
            "unknown": 6,
        },
    }


@pytest.mark.parametrize(
    "request_id_header",
    [None, "gateway-request <customer@example.com>", "req_short", f"{ANTHROPIC_REQUEST_ID} x"],
)
@pytest.mark.parametrize("streaming", [False, True])
async def test_only_an_anthropic_format_request_id_is_logged(
    streaming: bool, request_id_header: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="cognis.providers.llm.anthropic.transport")

    await _generate(streaming, _TRANSFORMATIONS, request_id_header=request_id_header)

    [record] = _transformation_records(caplog)
    assert record.extra_data["provider_request_id"] is None
    assert record.extra_data["llm_request_id"] is None


@pytest.mark.parametrize("streaming", [False, True])
async def test_a_custom_endpoint_request_id_is_never_logged(
    streaming: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A gateway can hide request content behind an Anthropic-shaped ID."""
    caplog.set_level(logging.INFO, logger="cognis.providers.llm.anthropic.transport")

    await _generate(
        streaming,
        _TRANSFORMATIONS,
        request_id_header=ANTHROPIC_REQUEST_ID,
        api_base="https://gateway.example.com",
    )

    [record] = _transformation_records(caplog)
    assert record.extra_data["provider_request_id"] is None


@pytest.mark.parametrize("transformations", [{"not": "a list"}, "text", 7, [None, [], {}]])
@pytest.mark.parametrize("streaming", [False, True])
async def test_malformed_input_transformations_never_fail_the_generation(
    streaming: bool, transformations: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="cognis.providers.llm.anthropic.transport")

    result = await _generate(streaming, transformations)

    assert result["anthropic_native_envelope"]["native_blocks"] == [
        {"type": "text", "text": "Done"}
    ]
    records = _transformation_records(caplog)
    if isinstance(transformations, list):
        assert records[0].extra_data["transformation_counts"] == {"unknown": 3}
    else:
        assert records == []


@pytest.mark.parametrize("streaming", [False, True])
async def test_a_failing_transformation_log_never_fails_the_generation(
    streaming: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from cognis.providers.llm.anthropic import transport

    def broken_log(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("log handler failed")

    monkeypatch.setattr(transport.logger, "log", broken_log)
    caplog.set_level(logging.DEBUG, logger="cognis.providers.llm.anthropic.transport")

    result = await _generate(streaming, _TRANSFORMATIONS)

    assert result["anthropic_native_envelope"]["native_blocks"] == [
        {"type": "text", "text": "Done"}
    ]
    debug = [r for r in caplog.records if r.getMessage().startswith("Anthropic input transf")]
    assert [(r.levelno, r.getMessage()) for r in debug] == [
        (logging.DEBUG, "Anthropic input transformations not logged: RuntimeError")
    ]
