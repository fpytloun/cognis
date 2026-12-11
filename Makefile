# Cognis development and e2e test targets
#
# E2E test workflow:
#   make e2e-up      # Start the deterministic e2e stack
#   make e2e-seed    # Seed e2e agent + scenarios
#   make e2e-events  # Run L2 golden event-stream tests (fast, no browser)
#   make e2e-browser # Run L3 Playwright browser tests
#   make e2e-down    # Stop the e2e stack
#
# Interactive debugging workflow:
#   make e2e-up && make e2e-seed
#   # Attach Playwright MCP to http://localhost:8080
#   # Use POST http://localhost:8090/__mock/active to inject scenarios
#   # Edit code, run: make e2e-ui-build (or make e2e-ui-dev for hot-reload)
#   make e2e-down

# Use docker-compose (v1 standalone) if available, otherwise docker compose (v2 plugin)
DOCKER_COMPOSE := $(shell which docker-compose 2>/dev/null || echo "docker compose")
COMPOSE_BASE := $(DOCKER_COMPOSE) -f compose.local.yml
COMPOSE_E2E  := $(COMPOSE_BASE) -f compose.e2e.yml
HA_E2E_PROJECT ?= cognis-ha-e2e
COMPOSE_HA_E2E := $(DOCKER_COMPOSE) --project-name $(HA_E2E_PROJECT) --env-file .local/cognis-ha-e2e/current/compose.env -f compose.local.yml -f compose.e2e.yml -f compose.ha-e2e.yml
COMPOSE_REDIS_HA_E2E := $(COMPOSE_HA_E2E) -f compose.redis-ha-e2e.yml
PYTHON ?= python3
# Match Vitest: half the available CPUs, rounded down, with at least one worker.
PYTEST_XDIST_WORKERS ?= $(shell $(PYTHON) -c 'import os; cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1; print(max(1, cpus // 2))')
# One heavy validation command per host/user, including other worktrees.
# Cheap static checks (lint, formatting, changelog, diff) do not need this lock.
# The helper reports its owner PID while waiting and never expires a live lock.
VALIDATION_LOCK_TIMEOUT ?= 3600
VALIDATION_LOCK = $(PYTHON) "$(abspath scripts/with_validation_lock.py)" --timeout $(VALIDATION_LOCK_TIMEOUT) --
PYTEST_ARGS ?= tests/unit/ -v
# Test runs yield CPU and IO to long-lived services on the same host. macOS has no ionice.
TEST_PRIORITY ?= nice -n 10 $(if $(shell command -v ionice 2>/dev/null),ionice -c2 -n7)
# A focused run skips the shared lock and uses at most two workers so a few
# tests never wait behind another worktree's full run. It must be unambiguous:
# every option is a known flag, a known value-taking option (its value is
# skipped), or written as --option=value; every remaining positional argument
# is an explicit selection, and there is at least one. Anything else, including
# any unknown option without "=", shell syntax that whitespace splitting cannot
# interpret, or a path spelled with "."/".." components or "//", takes the lock.
# $(call shell_unsafe,ARGS) is non-empty for quotes, escapes, globs or expansions.
shell_unsafe = $(or $(findstring ',$(1)),$(findstring ",$(1)),$(findstring \,$(1)),$(findstring *,$(1)),$(findstring ?,$(1)),$(findstring [,$(1)),$(findstring $$,$(1)),$(findstring `,$(1)),$(findstring ~,$(1)))
# $(call path_aliases,POSITIONALS) is non-empty when a selection is not spelled
# canonically, so equivalent spellings of a suite root cannot look focused.
path_aliases = $(or $(findstring /.,$(1)),$(findstring //,$(1)),$(filter . .. ../%,$(1)))
# $(call positional_args,ARGS,VALUE_OPTIONS) pairs each word with its predecessor.
positional_args = $(foreach pair,$(join $(addsuffix |,_ $(1)),$(1)),$(if $(filter-out -%,$(word 2,$(subst |, ,$(pair)))),$(if $(filter $(2),$(word 1,$(subst |, ,$(pair)))),,$(word 2,$(subst |, ,$(pair))))))
# $(call unknown_options,ARGS,KNOWN_OPTIONS) lists option words that are neither
# known nor in --option=value form.
unknown_options = $(filter-out $(2),$(foreach word,$(filter -%,$(1)),$(if $(findstring =,$(word)),,$(word))))
PYTEST_FLAG_OPTIONS := -q -qq -v -vv -vvv -x -s -l --lf --ff --nf --sw --last-failed --failed-first --new-first --stepwise --exitfirst --quiet --verbose --showlocals --no-header --no-summary --strict-markers --runxfail --setup-show --full-trace
PYTEST_VALUE_OPTIONS := -k -m -p -o -c -n -r -W --deselect --ignore --ignore-glob --rootdir --confcutdir --basetemp --override-ini --junitxml --junit-xml --log-file --log-level --log-cli-level --tb --maxfail --durations --dist --import-mode --capture --cov --cov-report --cov-config
PYTEST_SUITE_ROOTS := tests/ ./tests/ tests/unit tests/unit/ ./tests/unit ./tests/unit/
PYTEST_POSITIONALS = $(strip $(call positional_args,$(PYTEST_ARGS),$(PYTEST_VALUE_OPTIONS)))
# Selections are paths or test nodes below tests/, never a whole suite root.
# Alternate configuration or extra argument sources can add selections that the
# classifier cannot see, so they always take the lock.
PYTEST_CONFIG_OVERRIDE = $(or $(PYTEST_ADDOPTS),$(findstring addopts,$(PYTEST_ARGS)),$(findstring --config-file,$(PYTEST_ARGS)),$(findstring --rootdir,$(PYTEST_ARGS)),$(filter -c -c=%,$(PYTEST_ARGS)))
PYTEST_FOCUSED = $(and $(PYTEST_POSITIONALS),$(if $(PYTEST_CONFIG_OVERRIDE),,1),$(if $(call shell_unsafe,$(PYTEST_ARGS)),,1),$(if $(call path_aliases,$(PYTEST_POSITIONALS)),,1),$(if $(call unknown_options,$(PYTEST_ARGS),$(PYTEST_FLAG_OPTIONS) $(PYTEST_VALUE_OPTIONS)),,1),$(if $(filter-out tests/% ./tests/%,$(PYTEST_POSITIONALS)),,1),$(if $(filter $(PYTEST_SUITE_ROOTS),$(PYTEST_POSITIONALS)),,1))
FOCUSED_PYTEST_WORKERS = $(if $(filter 0 1,$(PYTEST_XDIST_WORKERS)),$(PYTEST_XDIST_WORKERS),2)
# Tests create many file-backed SQLite databases, and each DDL statement syncs to
# disk. Keep their temporary files in RAM when the host has /dev/shm.
PYTEST_TMPDIR ?= $(if $(wildcard /dev/shm),/dev/shm/cognis-pytest-$(shell id -u))
PYTEST_ENV = $(if $(PYTEST_TMPDIR),env TMPDIR=$(PYTEST_TMPDIR))
VITEST_ARGS ?=
# Selections are test files. --maxWorkers/--minWorkers are deliberately not
# listed: only their --option=value form runs focused.
VITEST_FLAG_OPTIONS := --run --silent --passWithNoTests --allowOnly --no-color --hideSkippedTests --clearScreen --update -u
VITEST_VALUE_OPTIONS := -t -c -r --testNamePattern --config --root --dir --project --reporter --outputFile --environment --pool --mode --shard --exclude --testTimeout --hookTimeout --retry --bail
VITEST_POSITIONALS = $(strip $(call positional_args,$(VITEST_ARGS),$(VITEST_VALUE_OPTIONS)))
VITEST_CONFIG_OVERRIDE = $(or $(findstring --config,$(VITEST_ARGS)),$(findstring --root,$(VITEST_ARGS)),$(findstring --dir,$(VITEST_ARGS)),$(filter -c -c=% -r -r=%,$(VITEST_ARGS)))
VITEST_FOCUSED = $(and $(VITEST_POSITIONALS),$(if $(VITEST_CONFIG_OVERRIDE),,1),$(if $(call shell_unsafe,$(VITEST_ARGS)),,1),$(if $(call path_aliases,$(VITEST_POSITIONALS)),,1),$(if $(call unknown_options,$(VITEST_ARGS),$(VITEST_FLAG_OPTIONS) $(VITEST_VALUE_OPTIONS)),,1),$(if $(filter-out %.test.ts %.test.js %.spec.ts %.spec.js,$(VITEST_POSITIONALS)),,1))

# ---------------------------------------------------------------------------
# E2E stack lifecycle
# ---------------------------------------------------------------------------

.PHONY: e2e-up
e2e-up:
	$(VALIDATION_LOCK) $(COMPOSE_E2E) up -d --build
	@echo ""
	@echo "E2E stack started:"
	@echo "  Cognis:   http://localhost:8080"
	@echo "  Mock LLM: http://localhost:8090"
	@echo "  Mock LLM control plane: http://localhost:8090/__mock/scenarios"
	@echo ""
	@echo "Next: make e2e-seed"

.PHONY: e2e-seed
e2e-seed:
	COGNIS_LOCAL_HOST_TOKEN_UID=$$(id -u) COGNIS_LOCAL_HOST_TOKEN_GID=$$(id -g) $(COMPOSE_E2E) run --rm seed-e2e
	$(COMPOSE_E2E) up -d --force-recreate --no-deps cognis-executor
	@EMAIL=$${COGNIS_LOCAL_ADMIN_EMAIL:-admin@cognis-e2e.localdev.me}; \
	PASSWORD=$${COGNIS_LOCAL_ADMIN_PASSWORD:-cognis-local-admin}; \
	COOKIE_JAR=$$(mktemp); \
	trap 'rm -f "$$COOKIE_JAR"' EXIT; \
	READY=0; \
	for i in $$(seq 1 24); do \
		curl -s -c "$$COOKIE_JAR" -X POST http://localhost:8080/api/auth/login -H 'Content-Type: application/json' --data "{\"email\":\"$$EMAIL\",\"password\":\"$$PASSWORD\"}" >/dev/null; \
		STATE=$$(curl -s -b "$$COOKIE_JAR" http://localhost:8080/api/v1/executors | $(PYTHON) -c 'import json,sys; data=json.load(sys.stdin); print(next((e.get("runtime_state") for e in data if e.get("executor_id")=="local-compose-executor"), "missing"))' 2>/dev/null || true); \
		echo "E2E executor state: $$STATE"; \
		if [ "$$STATE" = "active" ]; then READY=1; break; fi; \
		sleep 5; \
	done; \
	if [ "$$READY" != "1" ]; then \
		echo "Timed out waiting for local-compose-executor to become active"; \
		exit 1; \
	fi
	$(PYTHON) scripts/wait_e2e_chat_ready.py
	@echo "E2E environment seeded."

.PHONY: e2e-seed-work-conformance
e2e-seed-work-conformance:
	$(COMPOSE_E2E) run --rm -e WORK_CONFORMANCE_CONFIGURE_ONLY=true seed-work-conformance
	$(COMPOSE_E2E) restart cognis
	$(COMPOSE_E2E) up -d --wait --no-deps cognis
	$(COMPOSE_E2E) run --rm seed-work-conformance
	@echo "Work Activity conformance fixtures seeded."

.PHONY: e2e-down
# Destructive: use only for a disposable Compose project you created.
e2e-down:
	@restore_status=0; \
	$(COMPOSE_E2E) run --rm --no-deps -e WORK_CONFORMANCE_RESTORE_ONLY=true seed-work-conformance || restore_status=$$?; \
	$(COMPOSE_E2E) down -v --remove-orphans || exit $$?; \
	exit $$restore_status

.PHONY: e2e-logs
e2e-logs:
	$(COMPOSE_E2E) logs -f

.PHONY: e2e-status
e2e-status:
	$(COMPOSE_E2E) ps

# ---------------------------------------------------------------------------
# L2: Canonical Chat v2 event-stream tests (fast, no browser)
# ---------------------------------------------------------------------------

.PHONY: e2e-events
e2e-events: e2e-events-capture e2e-events-replay

.PHONY: e2e-events-capture
e2e-events-capture:
	@echo "Capturing golden event streams from live stack..."
	$(VALIDATION_LOCK) uv run pytest tests/e2e/ -m e2e -v --tb=short

.PHONY: e2e-events-replay
e2e-events-replay:
	@echo "Replaying every promoted canonical Chat v2 capture through the production sync engine..."
	cd ui && $(VALIDATION_LOCK) npm test -- --reporter=verbose --run \
		src/lib/chat-v2/capture-replay.invariants.test.ts \
		src/lib/chat-v2/sync-engine.invariants.test.ts

# ---------------------------------------------------------------------------
# L3: Playwright browser tests
# ---------------------------------------------------------------------------

.PHONY: e2e-browser
e2e-browser:
	@MOCK_CONTAINER=$$($(COMPOSE_E2E) ps -q mock-llm) || exit 1; \
	if [ "$${#MOCK_CONTAINER}" -ne 64 ]; then \
		printf '%s\n' "Expected exactly one running mock-llm container in this Compose project" >&2; \
		exit 1; \
	fi; \
	COGNIS_E2E_MOCK_LLM_CONTROL=container \
	COGNIS_E2E_MOCK_LLM_CONTAINER_ID="$$MOCK_CONTAINER" \
	$(VALIDATION_LOCK) uv run python scripts/run_browser_matrix.py

.PHONY: e2e-browser-ui
e2e-browser-ui:
	cd ui && $(VALIDATION_LOCK) npx playwright test e2e/ --ui

# ---------------------------------------------------------------------------
# UI iteration during interactive debugging
# ---------------------------------------------------------------------------

.PHONY: e2e-ui-build
e2e-ui-build:
	@echo "Building UI (served by Cognis)..."
	cd ui && $(VALIDATION_LOCK) npm run build
	@echo "UI built. Cognis serves the updated assets at http://localhost:8080"

.PHONY: e2e-ui-dev
e2e-ui-dev:
	@echo "Starting Vite dev server (hot-reload, proxies /api to localhost:8080)..."
	cd ui && npm run dev -- --port 5173

# ---------------------------------------------------------------------------
# Promote an interactively-reproduced scenario to a static test
# ---------------------------------------------------------------------------

.PHONY: e2e-promote
e2e-promote:
	@if [ -z "$(SCENARIO)" ]; then \
		echo "Usage: make e2e-promote SCENARIO=my-scenario-name"; \
		exit 1; \
	fi
	python scripts/promote_e2e_scenario.py $(SCENARIO)

# ---------------------------------------------------------------------------
# Regular test targets
# ---------------------------------------------------------------------------

.PHONY: test test-serial
test:
	$(if $(PYTEST_TMPDIR),mkdir -p $(PYTEST_TMPDIR))
	$(TEST_PRIORITY) $(if $(PYTEST_FOCUSED),,$(VALIDATION_LOCK)) $(PYTEST_ENV) uv run pytest $(PYTEST_ARGS) -n $(if $(PYTEST_FOCUSED),$(FOCUSED_PYTEST_WORKERS),$(PYTEST_XDIST_WORKERS))

test-serial:
	$(if $(PYTEST_TMPDIR),mkdir -p $(PYTEST_TMPDIR))
	$(TEST_PRIORITY) $(if $(PYTEST_FOCUSED),,$(VALIDATION_LOCK)) $(PYTEST_ENV) uv run pytest $(PYTEST_ARGS) -n 0

.PHONY: test-ui
test-ui:
	cd ui && $(TEST_PRIORITY) $(if $(VITEST_FOCUSED),npm test -- $(filter-out --maxWorkers=%,$(VITEST_ARGS)) --maxWorkers=2,$(VALIDATION_LOCK) npm test -- $(VITEST_ARGS))

.PHONY: check-ui build-ui build-standalone validate
check-ui:
	cd ui && NODE_OPTIONS="--max-old-space-size=6144 $$NODE_OPTIONS" $(VALIDATION_LOCK) npm run check

build-ui: e2e-ui-build

build-standalone:
	cd ui && $(VALIDATION_LOCK) npm run build:standalone

# Wrap custom heavy checks: make validate COMMAND='uv run mypy cognis/'
# Use an explicit sh -c for pipelines or compound commands.
validate:
	$(if $(strip $(COMMAND)),$(VALIDATION_LOCK) $(COMMAND),$(error Usage: make validate COMMAND='command args'))

.PHONY: lint
lint:
	uv run --no-sync ruff check cognis/ tests/
	uv run --no-sync ruff format --check cognis/ tests/

.PHONY: deployment-validate
deployment-validate:
	$(VALIDATION_LOCK) ./scripts/validate_deployment.sh

.PHONY: ha-e2e-prepare
ha-e2e-prepare:
	uv run python scripts/prepare_ha_e2e.py

.PHONY: ha-e2e-up
ha-e2e-up: ha-e2e-prepare
	$(VALIDATION_LOCK) $(COMPOSE_HA_E2E) up -d --build

.PHONY: ha-e2e-down
ha-e2e-down:
	$(COMPOSE_HA_E2E) down

.PHONY: redis-ha-e2e-up
redis-ha-e2e-up: ha-e2e-prepare
	$(VALIDATION_LOCK) $(COMPOSE_REDIS_HA_E2E) up -d --build

.PHONY: redis-ha-e2e-down
redis-ha-e2e-down:
	$(COMPOSE_REDIS_HA_E2E) down

.PHONY: redis-ha-e2e-clean
redis-ha-e2e-clean:
	$(COMPOSE_REDIS_HA_E2E) down --volumes --remove-orphans

.PHONY: redis-ha-e2e-config
redis-ha-e2e-config: ha-e2e-prepare
	$(COMPOSE_REDIS_HA_E2E) config

.PHONY: redis-ha-e2e-qualify
redis-ha-e2e-qualify:
	COGNIS_REDIS_HA_E2E_URL=http://localhost:$${COGNIS_HA_E2E_PORT:-18080} \
		$(VALIDATION_LOCK) uv run pytest tests/e2e/test_redis_ha_live.py -m e2e -v --tb=short

.PHONY: ha-e2e-qualify
ha-e2e-qualify:
	$(VALIDATION_LOCK) ./scripts/qualify_ha_e2e.sh

.PHONY: typecheck
typecheck:
	$(VALIDATION_LOCK) uv run mypy cognis/
	cd ui && $(VALIDATION_LOCK) npm run check
