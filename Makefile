# VisionPilot task runner.
#
# The repo is Python-primary with one Next.js app, so a Makefile is the honest top-level
# interface. Turborepo was justified when there were five TypeScript packages to build in
# dependency order; with a single frontend app it was pure overhead.

VENV := .venv
PY   := $(VENV)/bin/python
PIP  := $(VENV)/bin/pip
PYTHON_VERSION ?= python3.11

CORE      := packages/core
API       := apps/api
INGEST    := apps/ingest
INFERENCE := apps/inference
CONNECTOR := apps/connector
WEB       := apps/web
FIRMWARE  := apps/firmware
FW_BUILD  := $(FIRMWARE)/build
FW_SRCS   := $(wildcard $(FIRMWARE)/src/protocol/*.cpp) $(FIRMWARE)/src/safety/safety.cpp \
             $(FIRMWARE)/src/net/topics.cpp $(FIRMWARE)/src/provisioning/provisioning.cpp \
             $(FIRMWARE)/src/ota/ota_policy.cpp $(FIRMWARE)/src/ota/ota_state.cpp \
             $(FIRMWARE)/src/ble/ble_layout.cpp

.DEFAULT_GOAL := help
.PHONY: help install install-web install-models infra infra-down db-upgrade db-downgrade \
        db-revision seed mosquitto-config dev-api dev-web dev-ingest dev-inference test test-py eval test-web firmware-test firmware-vectors \
        lint fmt typecheck verify clean reencrypt reencrypt-apply

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------- setup

$(VENV):
	$(PYTHON_VERSION) -m venv $(VENV)

install: $(VENV) ## Install Python packages (editable) without the heavy ML extras
	$(PIP) install -q --upgrade pip "setuptools>=84.1.0" # venv default setuptools has known CVEs (PYSEC-2026-3447, GHSA-xmj3-9gf7-h52w)
	$(PIP) install -q -e $(CORE) -e $(API) -e $(INGEST) -e $(INFERENCE) -e $(CONNECTOR)
	$(PIP) install -q "ruff>=0.8" "mypy>=1.13" "pytest>=8.3" "pytest-asyncio>=0.24" \
	                  "aiosqlite>=0.20" "httpx>=0.27"
	@echo "Python packages installed. Run 'make install-models' for torch + ultralytics."

install-models: $(VENV) ## Install the inference ML extras (~2GB: torch + ultralytics)
	$(PIP) install -e "$(INFERENCE)[models]"

install-web: ## Install frontend dependencies
	pnpm install

# ---------------------------------------------------------------- infrastructure

infra: ## Start Postgres, Redis, MinIO and the synthetic RTSP camera
	docker compose up -d

infra-down: ## Stop infrastructure
	docker compose down

mosquitto-config: ## Write the broker password and ACL files from the device registry
	cd $(API) && ../../$(PY) -m app.services.mosquitto_export --out ../../infra/mosquitto/generated
	@echo "Reload the broker: docker compose kill -s HUP mosquitto"

# ---------------------------------------------------------------- database

db-upgrade: ## Apply migrations
	cd $(API) && ../../$(VENV)/bin/alembic upgrade head

db-downgrade: ## Roll back one migration
	cd $(API) && ../../$(VENV)/bin/alembic downgrade -1

db-revision: ## Autogenerate a migration: make db-revision m="add widget table"
	cd $(API) && ../../$(VENV)/bin/alembic revision --autogenerate -m "$(m)"

seed: ## Seed a demo tenant, triggers, and model bindings
	$(PY) -m app.seed --chdir $(API)

# ---------------------------------------------------------------- development

dev-api: ## Run the API with reload (also runs consumers and sweeps)
	cd $(API) && ../../$(VENV)/bin/python -m app.main

reencrypt: ## Report encrypted rows still on a retired or untagged key (exit 1 if any)
	cd $(API) && ../../$(VENV)/bin/python -m app.reencrypt

reencrypt-apply: ## Rewrite those rows under the active credential key
	cd $(API) && ../../$(VENV)/bin/python -m app.reencrypt --apply

dev-web: ## Run the Next.js dev server
	pnpm --filter @visionpilot/web dev

dev-ingest: ## Run the ingest worker (needs ffmpeg on PATH)
	$(VENV)/bin/visionpilot-ingest

dev-inference: ## Run the inference worker (needs the models extra)
	$(VENV)/bin/visionpilot-inference

# ---------------------------------------------------------------- quality

test: test-py ## Run all tests

test-py: ## Run the Python suites
	$(PY) -m pytest $(CORE) $(API) $(INGEST) $(INFERENCE) $(CONNECTOR) -q

eval: ## Run the evaluation harness offline on the bundled fixtures (precision, recall, cost per alert)
	$(PY) -m visionpilot_core.eval_cli

test-pg: ## Run the Postgres-only tests: DATABASE_URL=postgresql+asyncpg://... (after `make db-upgrade`)
	@case "$$DATABASE_URL" in postgresql*) ;; *) echo "DATABASE_URL must point at Postgres"; exit 2;; esac
	cd $(API) && ../../$(VENV)/bin/alembic upgrade head
	$(PY) -m pytest $(API) -m pg -q

loadtest-check: ## Syntax-check the load test scripts (they need a staging environment to run)
	$(PY) -m py_compile tools/loadtest/*.py
	@for f in tools/loadtest/*.js; do node --check "$$f" 2>/dev/null || echo "skipped (no node): $$f"; done

firmware-test: ## Host C++ tests for the firmware logic, plus the Python cross-check
	@mkdir -p $(FW_BUILD)
	g++ -std=c++17 -Wall -Wextra -Werror -o $(FW_BUILD)/host_tests $(FIRMWARE)/test/test_main.cpp $(FW_SRCS)
	$(FW_BUILD)/host_tests $(FIRMWARE)/test/vectors.json $(FIRMWARE)/test/ble_layout.json
	$(PY) -m pytest $(FIRMWARE)/tests -q

firmware-vectors: ## Regenerate the firmware cross-check vectors from packages/core
	$(PY) $(FIRMWARE)/tools/gen_vectors.py

test-web: ## Typecheck, unit test and build the frontend
	pnpm --filter @visionpilot/web typecheck
	pnpm --filter @visionpilot/web test
	pnpm --filter @visionpilot/web build

lint: ## Lint Python (including the firmware tools and tests)
	$(VENV)/bin/ruff check $(CORE) $(API) $(INGEST) $(INFERENCE) $(CONNECTOR) $(FIRMWARE)

fmt: ## Format Python
	$(VENV)/bin/ruff format $(CORE) $(API) $(INGEST) $(INFERENCE) $(CONNECTOR)
	$(VENV)/bin/ruff check --fix $(CORE) $(API) $(INGEST) $(INFERENCE) $(CONNECTOR)

typecheck: ## Type-check Python
	$(VENV)/bin/mypy $(CORE)/visionpilot_core $(API)/app

verify: lint typecheck test-py test-web ## Everything CI should run
	@echo "all checks passed"

clean: ## Remove caches and build output
	find . -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true
	find . -name '*.egg-info' -type d -prune -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .ruff_cache .mypy_cache $(WEB)/.next
