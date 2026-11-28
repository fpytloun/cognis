# Specifications

These documents are internal design references, architecture notes, and implementation history. User-facing documentation lives in [`docs/guide/`](../guide/) and the repository [README](../../README.md).

Some specs describe future or partially shipped work. Treat current code and user guides as product truth when they differ from older planning documents.

Spec 35 documents canonical post-append invalidation, equivalent-scope acquisition,
and immutable API-provider ownership for shared browser timelines.

| File | Content |
|---|---|
| `00-vision.md` | Project vision, design principles, phased delivery |
| `01-architecture.md` | System architecture, DB schema, session cache, package structure |
| `02-agent-model.md` | Agent definitions, personality, delegation, and runtime/execution model |
| `03-session-model.md` | Session model, turn lifecycle, context assembly, recovery, retention |
| `04-controller-executor.md` | Controller-executor separation, executor placement, and runtime hosting |
| `05-integrations.md` | Mnemory/Intaris/LLM/tool contracts with verified APIs |
| `06-tool-system.md` | Tool routing, permissions, MCP, programmatic tool calling (PTC), and trust model |
| `07-security-identity.md` | JWT auth, bootstrap, cross-service access, threat model |
| `08-federation.md` | Future federation design (A2A, DID) |
| `09-ui-ux.md` | SvelteKit UI, Typer CLI, WebSocket protocol |
| `10-api-spec.md` | REST + WebSocket API surface |
| `11-deployment.md` | Local/Docker/K8s deployment, env var reference |
| `12-mvp-roadmap.md` | 8-week implementation plan |
| `13-nfr-operations.md` | NFRs, SLOs, metrics, degraded modes, retention |
| `14-workflow-engine.md` | Workflow templates, step types, completion protocol, evaluation, gates |
| `15-browser-credentials.md` | Browser automation, credential records, auth request flows, and cloud-native executor behavior |
| `16-document-generation.md` | Internal document-generation pipeline and artifact flow |
| `17-agent-runtimes.md` | First-class agent runtimes, including executor-hosted Claude Code |
| `18-runtime-contract.md` | Normative runtime lifecycle, event, projection, and tool contract |
| `19-runtime-implementation-plan.md` | Phased implementation plan for first-class runtimes |
| `20-auto-routing-implementation-plan.md` | Deterministic agent/workflow auto-routing, execution envelopes, classifier fallback, and rollout plan |
| `21-workflow-deliverables.md` | Typed, versioned deliverables, `write_deliverable` tool, step_complete gate, and once-only channel delivery |
| `22-step-profiles.md` | Step profiles (`unrestricted`, `research`, `coding`), tool classification taxonomy, per-step overrides |
| `23-harness-stabilization.md` | Stabilization and refinement plan for harness correctness, capability parity, prompt caching, memory freshness, and operational resilience |
| `24-provider-stabilization.md` | LLM provider/model handling correctness: reasoning-effort translation, sampling-parameter stripping, capability-flag gating, deterministic provider resolution, Responses bridge hardening |
| `25-harness-polish.md` | Final harness polish pass: MCP image/resource passthrough, skill-load context protection, mid-stream recovery reversal, provider-native tokenizer, session-lock sweeper, EventBus dead-subscriber eviction, dynamic MCP nonexistent-tool prompt, workflow `reasoning_effort` validator |
| `26-llm-exposure-audit.md` | LLM-exposure auditing in Intaris: new `system_message`/`developer_message`/`context_snapshot` event types, per-turn audit of every LLM-exposed message, Intaris-anchored immutable prefix, removal of `memory_stale` and per-field TTL, hard-fail on missing core memories |
| `27-workflow-composer.md` | Workflow-first execution model: main-agent-owned workflow composition, ephemeral workflows, coding workflow family, skill step decomposition, and `compose_and_run_workflow` |
| `28-agent-sharing.md` | User-to-user agent sharing, polymorphic `agent_grants` table (user wired, group reserved), two-headed runtime identity, Mnemory `(user, owner)` memory keying, owner-configurable executor scope per share, and explicit "no admin bypass for user-owned resources" rule |
| `29-harness-benchmarks.md` | Harness benchmark scenarios and evaluation approach |
| `30-projects-and-revisions.md` | First-class Projects (multi-source repos with hint-only paths and credential clues), Project ↔ Workflow bindings, project-aware task/schedule/conversation context, path-touch project context injection, step-completion metadata contracts, conditional gate DSL, task comments with explicit intent, and human-as-evaluator revision flow with classifier-selected re-entry steps |
| `31-voice-mode.md` | Voice mode (TTS/STT/conversation): `LLMProvider.synthesize()`, `text_to_speech` routing slot, per-agent voice with system fallback, web microphone with iMessage-style record-preview-send, speaker button on assistant messages with cached playback, sentence-buffered TTS streaming, and bidirectional conversation-mode overlay |
| `32-conversation-search.md` | Conversation search: Intaris-owned hybrid index (lexical Tier 1 mandatory, embedding Tier 2 optional via pgvector or Qdrant URL/local-mode), feature flag, Cognis proxy + join with conversation metadata, in-conversation Cmd+F with client-first/server-fallback, sidebar promote-to-search with explicit submit, three LLM tools (`list_conversations`, `search_conversations`, `read_conversation_messages` with anchor pagination), `conversation_id` in runtime metadata, no admin bypass |
| `33-orchestration-routing.md` | Context-specific orchestration routing table and runtime invariants for delegate, managed conversations, and tasks across channel, direct/topic, managed, workflow-step, and sub-session surfaces |
| `34-deterministic-workflows.md` | Deterministic workflow steps: constrained Jinja rendering, controller-owned `tool_call`/`condition`/`complete` steps, skip conditions, restart-safe idempotency, silent no-op completion, and workflow-authoring guidance |
| `35-chat-v2-sync-architecture.md` | Chat v2 sync architecture: Matrix-style snapshot/sync over a pluggable session event store, typed timeline projections, cursor-checked realtime, runtime overlays, idempotent sends, local store/outbox, golden fixtures, E2E coverage, and decommission plan |
| `36-local-model-declarative-foundation.md` | Durable local-model desired state, selector authorization/materialization, model-reference safety, managed Ollama operations and reconciliation, target/operation state machines, readiness-aware routing, and provider model upsert |
| `37-workflow-task-cockpit.md` | Approved workflow/task redesign: preserve the current engine, add UI-facing phases and effective-definition pinning, expose a bounded phase projection, and replace task detail and workflow authoring with a Task Cockpit and phase/step builder |
| `implementation/stage-38-btw-side-questions.md` | Side threads (Explain and `/btw`): private read-only forked child sessions sharing the chat's prompt cache, storage in child session metadata, execution fence and restart recovery, privacy and projection rules, and the API contract |
| `implementation/stage-39-workflow-task-cockpit.md` | Planned end-to-end implementation stage for workflow definition pinning, UI-facing phases, deterministic steps, Task Cockpit, workflow authoring redesign, compatibility proof, and legacy UI removal |
| `implementation/stage-42-work-cache-reconstruction.md` | Reconstructable Work caches: Intaris history availability, cache generations, fenced recovery, immutable summaries and Current Files, cache-only foreground reads, lazy file history, and canonical activity listing |
| `knowledgebase.md` | Optional artifact-linked Knowledgebases: ownership and agent assignment, shared-agent use semantics, generic artifact attachment lifecycle, asynchronous Qdrant indexing, hybrid dense/lexical retrieval, metadata filters, source locators, and configuration notes |
| `officecli-tools.md` | Executor-native OfficeCLI runtime certification, Office tool surface, artifact behavior, and version bump checklist |
| `native-binary-transfers.md` | Native raw-binary HTTP data plane: bounded-memory uploads/downloads, scoped grants and receipts, atomic artifact adoption, multi-controller consistency, and local 1 GiB qualification |
| `recordings.md` | Recordings: artifact family and parent-only access, reserved resumable part uploads with completion reconciliation, tombstone retention after delete, bounded media decoding, per-chunk dispatch ledger and evidence-based retry, uploader device keys |
| `work-feedback.md` | Unified anchored feedback, reviewed submissions, context-bound chat composer staging, task/follow-up routing, sharing, and revision/work history |
