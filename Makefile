.PHONY: audit-schema audit-schema-check openlineage-models openlineage-models-check k3s-extra-values-check fga-store-check sbom registry-gc dagger-gc dev-gc help install build test lint lint-imports fmt clean typecheck knip comment-gate check coverage fga-test ci dev dev-k3s frontend-build frontend-check docs-pictures console-image claude-bootstrap k3s-install k3s-fixtures k3s-deps k3s-build k3s-up k3s-values k3s-values-check helm-history helm-rollback k3s-down k9s bootstrap dev-registry prod-render-check chart-docs chart-docs-check alert-rules-check alert-rules-drill audit smoke-rustfs rustfs-lifecycle rustfs-provisioning schema-compat upgrade-from-previous backup-restore governance-chain nats-auth release-handoff go-fmt operator-check operator-lane k3s-operator k3s-tenants scan-config scan-secrets scan-image seed-dev maintain-due e2e-isolation e2e-container-deletes e2e-fga-model

help:
	@echo "Targets:"
	@echo "  install build test lint fmt clean"
	@echo "  typecheck knip check ci   frontend-check frontend-build"
	@echo "  dev                                    — the console (Vite HMR, /api → RASK_EDGE_URL)"
	@echo "  dev-k3s                                — the console against the IN-CLUSTER edge (Traefik, port-forwarded)"
	@echo "  console-image                          — the console's static-file image (web + serve.ts), as an OCI tarball"
	@echo "  docs                                   — the documentation site, into site/"
	@echo "  docs-pictures                          — the console's pictures for the documentation (docs/assets/console)"
	@echo "  dev-gc                                 — reclaim the dev registry + the Dagger cache"
	@echo "  claude-bootstrap                       — install Claude Code skills & verify config"

# `uv sync` without --all-packages installs the root project alone, and `import lakehouse` then fails.
install:
	bun --cwd=frontend install
	uv sync --all-packages
	@# Without --hook-type, prek installs only the pre-commit hook, and the commit-msg hooks never run.
	@command -v prek >/dev/null 2>&1 && prek install --hook-type pre-commit --hook-type commit-msg || echo "  (prek not on PATH — git hooks NOT installed)"
	@# `make test` renders the charts, so it needs their subcharts on disk.
	@command -v helm >/dev/null 2>&1 && $(MAKE) --no-print-directory k3s-deps || echo "  (helm not on PATH — subcharts NOT fetched; the chart tests in make test will fail until make k3s-deps runs)"
	@command -v claude >/dev/null 2>&1 && $(MAKE) --no-print-directory claude-bootstrap || echo "  (claude CLI not on PATH — Claude Code plugins NOT installed; run make claude-bootstrap after installing it)"

build:
	uv sync --all-packages
	bun --cwd=frontend run build

# `make test` runs the offline Python tests. The e2e suites need a deployed stack (`make e2e-ci`, `make e2e-live`), and the
# console's unit tests run with `bun --cwd=frontend run test`.
#
# `make test PYTEST_WORKERS=0` runs in one process, for a readable traceback. Do not move the worker count into pytest's
# `addopts`: a container granted one CPU would then start 16 workers too.
PYTEST_WORKERS ?= 16
PYTEST_PARALLEL = $(if $(filter 0,$(PYTEST_WORKERS)),,-n $(PYTEST_WORKERS))

# The CLI dagger.json names, on the engine `make dagger-engine` creates.
DAGGER = bash scripts/dagger.sh

# The servers and tools below are exported from the images CI uses, and again when the file that holds the pin changes.
#
# The OpenFGA server of the offline suite (root `conftest.py::openfga`).
OPENFGA_BIN := $(CURDIR)/.localbin/openfga
OPENFGA_IMAGE = $(shell sed -n 's/^[[:space:]]*openfgaImage[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' .dagger/governed.go)
$(OPENFGA_BIN): .dagger/governed.go
	@test -n "$(OPENFGA_IMAGE)" || { echo "!! no openfgaImage pin read from .dagger/governed.go"; exit 1; }
	@mkdir -p $(dir $@)
	$(DAGGER) core container from --address=$(OPENFGA_IMAGE) file --path=/openfga export --path=$@
	@chmod +x $@ && touch $@
.PHONY: openfga
openfga: $(OPENFGA_BIN) ## Export the pinned OpenFGA server binary to .localbin, for the suite's authorization tests

# The secret store of the chart suite.
OPENBAO_BIN := $(CURDIR)/.localbin/bao
OPENBAO_IMAGE = $(shell sed -n 's/^image:[[:space:]]*\([^[:space:]]*\).*/\1/p' deploy/fixtures/openbao/chart/values.yaml)
$(OPENBAO_BIN): deploy/fixtures/openbao/chart/values.yaml
	@test -n "$(OPENBAO_IMAGE)" || { echo "!! no image pin read from deploy/fixtures/openbao/chart/values.yaml"; exit 1; }
	@mkdir -p $(dir $@)
	$(DAGGER) core container from --address=$(OPENBAO_IMAGE) file --path=/bin/bao export --path=$@
	@chmod +x $@ && touch $@
.PHONY: openbao
openbao: $(OPENBAO_BIN) ## Export the openbao fixture's pinned server binary to .localbin, for the chart suite's store tests

# The shellcheck of `make lint` (scripts/shellcheck.sh).
SHELLCHECK_BIN := $(CURDIR)/.localbin/shellcheck
SHELLCHECK_IMAGE = $(shell sed -n 's/^const shellcheckImage[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' .dagger/checks.go)
$(SHELLCHECK_BIN): .dagger/checks.go
	@test -n "$(SHELLCHECK_IMAGE)" || { echo "!! no shellcheckImage pin read from .dagger/checks.go"; exit 1; }
	@mkdir -p $(dir $@)
	$(DAGGER) core container from --address=$(SHELLCHECK_IMAGE) file --path=/bin/shellcheck export --path=$@
	@chmod +x $@ && touch $@
.PHONY: shellcheck
shellcheck: $(SHELLCHECK_BIN) ## Export the pinned shellcheck binary to .localbin, for make lint

# The Postgres server of the offline suite (root `conftest.py::postgres`), as a directory that runs from anywhere. The stamp
# is written last, so an interrupted export is done again.
POSTGRES_HOME := $(CURDIR)/.localbin/postgres
POSTGRES_STAMP := $(POSTGRES_HOME)/.exported
$(POSTGRES_STAMP): deploy/fixtures/postgres/chart/values.yaml .dagger/postgres.go
	@rm -rf $(POSTGRES_HOME)
	$(DAGGER) call postgres-install export --path=$(POSTGRES_HOME)
	@touch $@
.PHONY: postgres
postgres: $(POSTGRES_STAMP) ## Export the development fixture's pinned Postgres server to .localbin, for the suite's databases

test: $(OPENFGA_BIN) $(POSTGRES_STAMP) $(OPENBAO_BIN)
	uv run pytest -m "not e2e" $(PYTEST_PARALLEL)

lint: $(SHELLCHECK_BIN)
	uv run ruff check .
	SHELLCHECK=$(SHELLCHECK_BIN) bash scripts/shellcheck.sh
	uv run python scripts/lakehouse_names_no_client.py
	uv run python scripts/code_names_no_reference_product.py
	uv run python scripts/the_repository_names_no_institution.py
	uv run python scripts/the_lakehouse_runs_no_dapr.py
	uv run python scripts/one_audit_writer.py
	uv run yamllint --strict chart deploy operator/charts
	uv run python scripts/every_ci_lane_has_a_make_target.py
	uv run python scripts/every_e2e_suite_runs_in_a_lane.py
	bun --cwd=frontend run lint

# The import contracts in `.importlinter`, then those a workspace member declares in its own pyproject.toml.
lint-imports:
	uv run --with import-linter==2.15 lint-imports
	@for config in $$(grep -l '^\[tool\.importlinter\]' services/*/pyproject.toml packages/*/pyproject.toml); do \
		echo "lint-imports --config $$config"; \
		uv run --with import-linter==2.15 lint-imports --config "$$config" || exit 1; \
	done

fmt:
	uv run ruff format .
	bun --cwd=frontend run fmt

# Refuses a comment that tells history, in the lines this tree adds alone, so it is not part of `make check`.
comment-gate:
	uv run python scripts/comment_history_gate.py --worktree

clean:
	rm -rf .venv node_modules **/node_modules **/dist **/.svelte-kit

# ---- python (uv workspace) -------------------------------------------------
typecheck:
	uv run --frozen ty check

# ---- OpenAPI contract (docs/*-openapi.json) --------------------------------
# Regenerates the committed document and the console's TypeScript client, which is generated from it. The operator's
# client is generated by `go generate`.
openapi:
	uv sync --all-packages
	uv run --no-sync scripts/gen_openapi.py
	bun --cwd=frontend run gen:types

# `git diff` without HEAD compares with the index, so a stale document that is staged would pass.
openapi-check: openapi
	@git diff HEAD --exit-code -- docs/catalog-openapi.json frontend/console/src/lib/api/generated/catalog.ts \
	  || { echo "!! OpenAPI drift: a route changed without refreshing the spec or its client. Commit the diff above."; exit 1; }
	@echo "OpenAPI specs match the committed contract"

# ---- OpenLineage models (packages/lakehouse/src/lakehouse/events/openlineage_models.py) -------------------------------
openlineage-models:
	bash scripts/openlineage_models.sh

openlineage-models-check: openlineage-models
	@git diff HEAD --exit-code -- packages/lakehouse/src/lakehouse/events/openlineage_models.py \
	  || { echo "!! OpenLineage model drift: a schema or the generator changed without regenerating the models. Commit the diff above."; exit 1; }
	@echo "OpenLineage models match the committed schemas"

# ---- the audit record's schema (docs/audit-records.schema.json) -------------------------------------------------------
audit-schema: ## Regenerate docs/audit-records.schema.json from the audit record's models
	uv run --no-sync scripts/gen_audit_schema.py

audit-schema-check: audit-schema ## Fail when docs/audit-records.schema.json is not what the models generate
	@git diff HEAD --exit-code -- docs/audit-records.schema.json \
	  || { echo "!! Audit schema drift: a record's model changed without regenerating the document. Commit the diff above."; exit 1; }
	@echo "The audit record's schema matches its models"

# ---- the console image -----------------------------------------------------
CONSOLE_TAG ?= dev

console-image: ## Build the console's image as an OCI tarball (web-console:$(CONSOLE_TAG), build/web-console.tar)
	VERSION="$(CONSOLE_TAG)" bash scripts/dagger-image.sh --name frontend --tag web-console:$(CONSOLE_TAG) --out build/web-console.tar

# ---- chart gates (prod overlay + alert rules) -------------------------------
# `dagger call charts` runs these two targets by name (.dagger/charts.go).
prod-render-check: ## Render values-prod.yaml and check that its availability and security switches are on
	./scripts/prod_render_check.sh

alert-rules-check: ## promtool: the alert rules are valid and fire on synthetic series
	@PROMTOOL=$$(command -v promtool 2>/dev/null || echo $(LOCALBIN)/promtool); \
	  [ -x "$$PROMTOOL" ] || { echo "!! promtool not found on PATH or in $(LOCALBIN) — run 'make bootstrap'"; exit 1; }; \
	  "$$PROMTOOL" check rules deploy/alerting/rules.yml && \
	  "$$PROMTOOL" test rules deploy/alerting/rules_test.yml

# The rules run on GreptimeDB, which refuses some PromQL that promtool accepts, and a refused rule never fires. Run this
# before shipping a rule change. The script exits 2 when it finds no GreptimeDB, which counts as a skip.
alert-rules-drill: ## Replay every alert rule against the cluster's GreptimeDB (skips with no cluster)
	@uv run python scripts/alert_rules_drill.py; s=$$?; case $$s in 0|2) exit 0;; *) exit $$s;; esac

# ---- frontend dead-code + dep gate (knip, workspace-wide; see knip.json) ---------
knip:
	bun --cwd=frontend run knip

coverage: $(OPENFGA_BIN) $(POSTGRES_STAMP) $(OPENBAO_BIN) ## The offline suite with a coverage report over every source file, whichever tests ran
	uv run pytest -m "not e2e" --cov --cov-report=term-missing:skip-covered

check: fmt lint lint-imports typecheck knip fga-test go-fmt operator-check chart-docs-check openlineage-models-check audit-schema-check

chart-docs: ## Regenerate chart/README.md and chart/values.schema.json from values.yaml (helm-docs, helm-schema)
	@bash scripts/chart_docs.sh

chart-docs-check: ## Fail when chart/README.md or values.schema.json is stale, or a chart value has no `# --` description
	@bash scripts/chart_docs.sh --check

fga-store-check: ## Check that the running store holds this repository's authorization model (needs a cluster)
	@bash scripts/fga-store-check.sh

# `model.fga` is the source, `model.fga.yaml` holds its tests, and the services read `model.json`. With fga v0.6.4,
# `model validate` exits 0 on an invalid model, so `.is_valid` is read, and `model transform` writes JSON for one, so
# validation comes first.
fga-test: ## The OpenFGA model is valid, passes its tests, and model.json matches it
	@set -e; AUTH=packages/lakehouse/src/lakehouse/governed/auth; \
	FGA=$$(command -v fga 2>/dev/null || echo $(LOCALBIN)/fga); \
	test -x "$$FGA" || { echo "fga not found — run 'make bootstrap'"; exit 1; }; \
	"$$FGA" model validate --file $$AUTH/model.fga > $(LOCALBIN)/model.validate.json; \
	jq -e '.is_valid == true' $(LOCALBIN)/model.validate.json > /dev/null \
	  || { echo "model.fga is INVALID:"; cat $(LOCALBIN)/model.validate.json; exit 1; }; \
	"$$FGA" model test --tests $$AUTH/model.fga.yaml || { echo "model.fga.yaml: the model's own suite failed"; exit 1; }; \
	"$$FGA" model transform --file $$AUTH/model.fga > $(LOCALBIN)/model.transformed.json; \
	jq -S . $(LOCALBIN)/model.transformed.json > $(LOCALBIN)/model.a.json; \
	jq -S . $$AUTH/model.json > $(LOCALBIN)/model.b.json; \
	diff -u $(LOCALBIN)/model.b.json $(LOCALBIN)/model.a.json || { echo "model.json drifted from model.fga"; exit 1; }

ci: check test

# ---- the CI lanes, each run as CI runs it ------------------------------------
# Every `dagger call` in .github/workflows/ci.yml has a target here, which `make lint` checks. It is `ci-<function>` where a
# target that runs on this host has the plain name. `ci-comment-gate` reads the lines added since BASE.
BASE ?= origin/main
.PHONY: k3s-images-check ci-test ci-lint ci-typecheck ci-openapi ci-alert-rules-drill ci-comment-gate docs charts chart-tests frontend install-from-empty gitops-from-empty
ci-test: ## The offline suite as CI runs it (dagger call test)
	$(DAGGER) call test
ci-lint: ## The lint gates as CI runs them (dagger call lint)
	$(DAGGER) call lint
ci-typecheck: ## ty as CI runs it (dagger call typecheck)
	$(DAGGER) call typecheck
ci-openapi: ## The published OpenAPI documents' drift check as CI runs it (dagger call openapi)
	$(DAGGER) call openapi
ci-alert-rules-drill: ## Every alert rule replayed against a GreptimeDB of the lane's own (dagger call alert-rules-drill)
	$(DAGGER) call alert-rules-drill
ci-comment-gate: ## The comment rule on the lines this tree adds since BASE, as CI judges a push (dagger call comment-gate)
	@mkdir -p .localbin
	git diff --unified=0 --no-color --no-ext-diff --src-prefix=a/ --dst-prefix=b/ "$$(git merge-base HEAD $(BASE))" > .localbin/changes.diff
	$(DAGGER) call comment-gate --changes=.localbin/changes.diff
docs: ## Build the documentation site into site/, and fail on a dead link or a missing picture (dagger call docs)
	$(DAGGER) call docs export --path=site
charts: ## The chart gate: lint, render checks, chart docs and promtool (dagger call charts)
	$(DAGGER) call charts
chart-tests: ## The chart's render tests (dagger call chart-tests)
	$(DAGGER) call chart-tests
frontend: ## The console's gates and build (dagger call frontend)
	$(DAGGER) call frontend
install-from-empty: ## The fixtures, then the chart, onto an empty k3s until every workload is Ready (dagger call install-from-empty)
	$(DAGGER) call install-from-empty
gitops-from-empty: ## The estate reconciled from git onto an empty cluster (dagger call gitops-from-empty)
	$(DAGGER) call gitops-from-empty

# ---- supply chain (.dagger/scan.go) ----------------------------------------
# These fetch advisory data from the network, so they are not part of `check`.
#
# audit       osv-scanner over every lockfile and .dagger/go.mod
# scan-config trivy over .docker/ and the chart's production render, and secret detection over the repository
# scan-image  trivy over an image it builds first. NAME is the .docker/<stem>.dockerfile stem (`frontend` is the console).
audit:
	$(DAGGER) call audit

go-fmt: ## gofmt gate over the .dagger Go plane (fix: dagger call go-fmt-fixed export --path=.dagger)
	$(DAGGER) call go-fmt

operator-check: ## The operator's gate: generated code current, gofmt, vet, tests, golangci-lint (fix: dagger call operator-fixed export --path=operator)
	$(DAGGER) call operator-check

operator-lane: ## The operator's lane: its resources reconciled against a real API server and a real catalog
	$(DAGGER) call operator-lane

scan-config:
	$(DAGGER) call scan-config

# Reads the whole git history, since a credential that was committed and deleted is still public. Only one its provider
# confirms still works fails it.
scan-secrets:
	$(DAGGER) call scan-secrets

scan-image:
	@test -n "$(NAME)" || { echo "  !! usage: make scan-image NAME=rest-catalog"; exit 1; }
	$(DAGGER) call scan-image --name=$(NAME)

sbom: ## Write one image's CycloneDX SBOM (NAME=rest-catalog) to ./sbom-<name>.cdx.json
	@test -n "$(NAME)" || { echo "  !! usage: make sbom NAME=rest-catalog"; exit 1; }
	$(DAGGER) call sbom --name=$(NAME) export --path=./sbom-$(NAME).cdx.json
	@echo "  -> ./sbom-$(NAME).cdx.json"

# ---- claude code -----------------------------------------------------------
claude-bootstrap:
	@command -v claude  >/dev/null 2>&1 || { echo "  !! claude CLI not found — install Claude Code first"; exit 1; }
	@command -v bunx    >/dev/null 2>&1 || { echo "  !! bunx not found — install bun first (https://bun.sh)"; exit 1; }
	@command -v python3 >/dev/null 2>&1 || { echo "  !! python3 not found"; exit 1; }
	@echo "==> Svelte MCP server (local scope, project section of ~/.claude.json)..."
	@claude mcp add -t stdio -s local svelte -- bunx -y @sveltejs/mcp || echo "    (already installed — skipping)"
	@echo
	@echo "==> Adding marketplaces declared in .claude/settings.json (idempotent)..."
	@python3 -c 'import json; print("\n".join(v["source"]["repo"] for v in json.load(open(".claude/settings.json")).get("extraKnownMarketplaces",{}).values()))' \
		| while read -r repo; do echo "    + $$repo"; claude plugin marketplace add "$$repo" >/dev/null 2>&1 || true; done
	@echo
	@echo "==> Installing enabled plugins at project scope (idempotent)..."
	@python3 -c 'import json; print("\n".join(k for k,v in json.load(open(".claude/settings.json")).get("enabledPlugins",{}).items() if v))' \
		| while read -r plugin; do echo "    + $$plugin"; claude plugin install "$$plugin" -s project >/dev/null 2>&1 || true; done
	@echo
	@echo "==> Done — re-run anytime (idempotent). Skills come from the ra-skills marketplace; see .claude/README.md."
	@echo "    Authenticate any MCP servers if prompted on first use."

# ---- the console (one SvelteKit single-page app) --------------------------
# Vite serves `frontend/console/dev/config.json` as /config.json, and its issuer must be DEV_ISSUER, the one the estate's
# tokens name. RASK_EDGE_URL (default :8080) must serve both the issuer and /api/*.
dev:                  # the console with Vite HMR, /api → RASK_EDGE_URL, signing in at the issuer dev/config.json names
	bun --cwd=frontend run dev

# Seconds dev-k3s waits for the issuer and the edge. The route publishes no health probe, so the edge counts as up when the
# catalog's commit feed answers through it, a 401 included.
DEV_K3S_WAIT ?= 60
dev-k3s:              # the console with Vite HMR against the cluster's edge and Dex, both through k3s Traefik on :8080
	@serves() { curl -sf http://localhost:8080/dex/.well-known/openid-configuration >/dev/null 2>&1 && \
	    case "$$(curl -s -o /dev/null -w '%{http_code}' 'http://localhost:8080/api/catalog/management/v1/commit-events?limit=1')" in 200|401) ;; *) false ;; esac; }; \
	if serves; then \
	  echo "==> :8080 already serves the issuer and the edge; using it"; \
	  RASK_EDGE_URL=http://localhost:8080 bun --cwd=frontend run dev; \
	else \
	  echo "==> port-forward kube-system/traefik → http://localhost:8080 (Ctrl-C stops both)"; \
	  $(KUBECTL) -n kube-system port-forward svc/traefik 8080:80 >/dev/null 2>&1 & \
	  PF=$$!; trap 'kill $$PF 2>/dev/null' EXIT INT TERM; \
	  deadline=$$(( $$(date +%s) + $(DEV_K3S_WAIT) )); \
	  until serves; do \
	    kill -0 $$PF 2>/dev/null || { echo "!! the port-forward exited (is :8080 held by something that is not the estate's edge?)"; exit 1; }; \
	    [ "$$(date +%s)" -lt "$$deadline" ] || { echo "!! :8080 did not serve both the issuer and the catalog's /api/catalog/management/v1/commit-events within $(DEV_K3S_WAIT) s"; exit 1; }; \
	    sleep 1; done; \
	  echo "==> issuer and edge reachable; starting the console (Vite HMR)"; \
	  RASK_EDGE_URL=http://localhost:8080 bun --cwd=frontend run dev; \
	fi

frontend-build:       # production-build the console
	bun --cwd=frontend run build

frontend-check:       # svelte-check, lint, format, unit tests and knip over the console
	bun --cwd=frontend run check && bun --cwd=frontend run lint && bun --cwd=frontend run fmt:check && \
	  bun --cwd=frontend run test && bun --cwd=frontend run knip

# On the ports of the console's browser suite, so the two cannot run at once.
docs-pictures: frontend-build ## Take the documentation's pictures of the built console, on the browser suite's mocks (docs/assets/console)
	cd frontend/console && bunx playwright test --config playwright.pictures.config.ts

# ---- dev seeding -----------------------------------------------------------
seed-dev: ## Seed the dev estate's projects, warehouses, namespaces and grants through the catalog (needs a running cluster; TOKEN_FILE=<bearer file> when auth is on)
	uv run python scripts/seed_estate.py $(if $(TOKEN_FILE),--token-file $(TOKEN_FILE),)

# For an estate with no scheduled maintenance job, which its operators bring themselves (docs/MAINTENANCE-JOBS.md).
maintain-due: ## Run every due table's maintenance jobs in order, as the person whose bearer TOKEN_FILE holds (ONLY=<namespace> to narrow)
	uv run python scripts/maintain_due_tables.py $(if $(TOKEN_FILE),--token-file $(TOKEN_FILE),) $(if $(ONLY),--only $(ONLY),)

# ---- rustfs (S3-compatible object storage) smoke ---------------------------
smoke-rustfs: ## lakehouse.storage and pylance against a RustFS server
	$(DAGGER) call smoke-rustfs

rustfs-lifecycle: ## The catalog's lifecycle e2e with its tables on RustFS
	$(DAGGER) call rustfs-lifecycle

# The previous release is the commit deploy/upgrade-from.yaml pins, read from the repository's history. `--repo` names the
# common git directory, so this also runs from a linked worktree.
schema-compat: ## The previous release's catalog serves through this tree's migration, and restarts as the schema's floor allows
	$(DAGGER) call schema-compat --repo="$$(git rev-parse --path-format=absolute --git-common-dir)"

upgrade-from-previous: ## The previous release upgraded to this tree, every kind of record read and written through both images during the rollout
	$(DAGGER) call upgrade-from-previous --repo="$$(git rev-parse --path-format=absolute --git-common-dir)"

backup-restore: ## The estate backed up, its stores lost, and restored by scripts/estate_backup.sh
	$(DAGGER) call backup-restore

rustfs-provisioning: ## The store's identities and policies against a RustFS server: the provisioning hook, a reclaim session and a writer's session
	$(DAGGER) call rustfs-provisioning

# `dagger call governance-chain --demo` prints a walkthrough on the same stack.
governance-chain: ## Authorization, provenance and lineage e2e, with tokens from Dex
	$(DAGGER) call governance-chain

# `dagger call nats-auth --values=<file>` reads the permission table (`nats.auth.users`) from another values file.
nats-auth: ## NATS auth e2e: each bus client is admitted to its own subjects alone (operator-mode broker)
	$(DAGGER) call nats-auth

release-handoff: ## A release signs only the images its scan returned, and a chart installs only as its verified digest
	$(DAGGER) call release-handoff

# ---- local k3s ------------------------------------------------------------
# `make k3s-install` writes this copy of the admin kubeconfig.
KUBECONFIG ?= $(HOME)/.kube/k3s.yaml
# The fixtures rask reaches by name (rask-rustfs, rask-dex, rask-openbao, rask-nats) install into `default`, so the release
# must be there too, whatever namespace the kubeconfig's context names.
RELEASE_NAMESPACE ?= default
# scripts/helm.sh and scripts/fixtures.sh refuse a kubeconfig whose context is not this one, instead of installing on
# another cluster. For another estate, name both: `make k3s-up KUBECONFIG=<file> K3S_CONTEXT=<ctx>`.
K3S_CONTEXT ?= default
HELM ?= KUBECONFIG=$(KUBECONFIG) RASK_EXPECT_CONTEXT=$(K3S_CONTEXT) HELM_NAMESPACE=$(RELEASE_NAMESPACE) ./scripts/helm.sh
FIXTURES_SH ?= KUBECONFIG=$(KUBECONFIG) RASK_EXPECT_CONTEXT=$(K3S_CONTEXT) ./scripts/fixtures.sh
KUBECTL ?= KUBECONFIG=$(KUBECONFIG) kubectl --namespace $(RELEASE_NAMESPACE)
# The images k3s-up deploys. The catalog and maintenance both run lance-rest-catalog.
K3S_IMAGES = web-console lance-rest-catalog

# Subchart repos (Chart.yaml dependencies). An OCI dependency would need no repo add.
K3S_DEP_REPOS = openfga=https://openfga.github.io/helm-charts

k3s-install: ## One-time host bootstrap: k3s + helm only (everything else is the chart; sudo)
	./scripts/k3s-install.sh

k3s-deps: ## Add subchart repos + vendor chart dependencies into chart/charts/, and each local fixture chart's
	@for r in $(K3S_DEP_REPOS); do n=$${r%%=*}; u=$${r#*=}; helm repo add $$n $$u >/dev/null 2>&1 || true; done
	@helm repo update >/dev/null
	@# `helm dependency build` never removes an archive, and helm renders every one it finds, so a subchart Chart.yaml
	@# no longer names would still be rendered.
	rm -f chart/charts/*.tgz deploy/fixtures/*/chart/charts/*.tgz
	helm dependency build ./chart
	./scripts/fixtures.sh --vendor

k3s-build: ## Build each image git pins that the dev registry lacks, from the commit its tag names, and push it
	@K3S_REGISTRY=$(K3S_REGISTRY) bash scripts/k3s-build.sh

# The issuer the estate's tokens name. Another origin needs the console's sign-in callbacks changed too (`console` in the dex
# fixture's values).
DEV_ISSUER          ?= http://localhost:8080/dex
# The store address in a vended credential, which both a pod and this host must reach.
DEV_NODE_IP         ?= $(shell $(KUBECTL) get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' 2>/dev/null)
DEV_STORE_NODE_PORT := $(shell sed -n 's/^nodePort: *//p' deploy/fixtures/rustfs/chart/values.yaml)
DEV_VENDED_ENDPOINT ?= http://$(DEV_NODE_IP):$(DEV_STORE_NODE_PORT)

# nats, postgres, rustfs and openbao start only once rask is installed, which renders their credentials and seed scripts.
FIXTURES ?= external-secrets nats postgres dex rustfs openbao observability

# The CA of the dev bus's client port, over which the object store publishes its events.
DEV_BUS_CA := rask-nats-ca

# Values files from outside this repository, for what a client needs an install to carry: for the rask release, the Dex
# fixture (a sign-in client), the secret store fixture (a `clients` entry) and the operator (a namespace to watch). Each
# is a list of paths, and every `make k3s-up` must name them again. A value k3s-up passes with `--set` wins over them.
K3S_EXTRA_VALUES ?=
K3S_DEX_EXTRA_VALUES ?=
K3S_OPENBAO_EXTRA_VALUES ?=
K3S_OPERATOR_EXTRA_VALUES ?=
# A client's file for the secret store may set `clients` alone: the fixture's other keys bound what a client gets and name
# scripts that run with the store's administrator token. The chart cannot tell which file set a key, so it is checked here.
define OPENBAO_CLIENT_FILE_CHECK
import sys, yaml
with open(sys.argv[1]) as f:
    keys = sorted(set(yaml.safe_load(f) or {}) - {"clients"})
if keys:
    sys.exit(f"{sys.argv[1]} (K3S_OPENBAO_EXTRA_VALUES) sets {keys}: a client's file for the secret store declares only `clients`")
endef
export OPENBAO_CLIENT_FILE_CHECK

k3s-extra-values-check: ## Refuse a values file K3S_EXTRA_VALUES, K3S_DEX_EXTRA_VALUES, K3S_OPENBAO_EXTRA_VALUES or K3S_OPERATOR_EXTRA_VALUES names that cannot be read
	@for f in $(K3S_EXTRA_VALUES) $(K3S_DEX_EXTRA_VALUES) $(K3S_OPENBAO_EXTRA_VALUES) $(K3S_OPERATOR_EXTRA_VALUES); do [ -r "$$f" ] || { echo "values file '$$f' (K3S_EXTRA_VALUES / K3S_DEX_EXTRA_VALUES / K3S_OPENBAO_EXTRA_VALUES / K3S_OPERATOR_EXTRA_VALUES) is not readable from $(CURDIR)" >&2; exit 1; }; done
	@for f in $(K3S_OPENBAO_EXTRA_VALUES); do uv run --no-sync python -c "$$OPENBAO_CLIENT_FILE_CHECK" "$$f" || exit 1; done

k3s-fixtures: k3s-extra-values-check ## Install the development fixtures (FIXTURES) as their own releases, before the rask chart
	$(if $(filter-out dex nats rustfs openbao,$(FIXTURES)),$(FIXTURES_SH) $(filter-out dex nats rustfs openbao,$(FIXTURES)))
	$(if $(filter nats,$(FIXTURES)),$(FIXTURES_SH) nats -- --set nats.auth.server=true)
	$(if $(filter rustfs,$(FIXTURES)),$(FIXTURES_SH) rustfs -- --set-string events.busCa=$(DEV_BUS_CA))
	$(if $(filter dex,$(FIXTURES)),$(FIXTURES_SH) dex -- --set-string issuer=$(DEV_ISSUER) $(foreach f,$(K3S_DEX_EXTRA_VALUES),-f $(f)))
	$(if $(filter openbao,$(FIXTURES)),$(FIXTURES_SH) openbao $(if $(K3S_OPENBAO_EXTRA_VALUES),-- $(foreach f,$(K3S_OPENBAO_EXTRA_VALUES),-f $(f))))

# Each upgrade starts from the chart's defaults and passes K3S_VALUES, so a value set only on the live release is dropped.
#
# K3S_REGISTRY is the registry k3s pulls from.
K3S_REGISTRY ?= localhost:5000
# The image tags, set with `make k3s-pins TAGS=` and committed. An image without a pin would fall back to the chart's `dev`
# tag, which the registry may not hold, so K3S_PINS_CHECK refuses it.
K3S_PINS = deploy/values-live-pins.yaml
K3S_PINS_CHECK = for s in $(K3S_IMAGES); do grep -q "^    $$s: " $(K3S_PINS) 2>/dev/null || { echo "!! $(K3S_PINS) pins no tag for $$s: the release would pull $(K3S_REGISTRY)/$$s:dev. Name the build with make k3s-pins TAGS=\"$$s=<tag>\"" >&2; exit 1; }; done
# The estate's admin, without whom nobody can create a project. The `eval` runs the script once, and only for a target that
# uses the value.
DEV_ADMIN_EMAIL ?= alice@example.com
DEV_ADMIN = $(eval DEV_ADMIN := $(shell uv run --no-project --with pyyaml python scripts/dex_principal.py $(DEV_ADMIN_EMAIL)))$(DEV_ADMIN)
K3S_VALUES = --reset-values \
  -f deploy/values-local.yaml \
  -f deploy/values-e2e-suites.yaml \
  --set-string image.repository=$(K3S_REGISTRY) \
  -f $(K3S_PINS) \
  $(foreach f,$(K3S_EXTRA_VALUES),-f $(f)) \
  --set-string auth.oidc.issuer=$(DEV_ISSUER) \
  --set-string vending.endpoint=$(DEV_VENDED_ENDPOINT) \
  --set-string auth.bootstrapAdmin=$(DEV_ADMIN)

k3s-values-check: k3s-extra-values-check ## Refuse to compose the release's values when a derived one came out empty
	@case '$(DEV_VENDED_ENDPOINT)' in http://:*|*:) echo "DEV_VENDED_ENDPOINT '$(DEV_VENDED_ENDPOINT)' names no node address or port: is kubectl pointed at the cluster?" >&2; exit 1;; esac
	@case '$(DEV_ADMIN)' in dex~?*) ;; *) echo "the estate admin '$(DEV_ADMIN)' is no Dex principal: scripts/dex_principal.py $(DEV_ADMIN_EMAIL) failed" >&2; exit 1;; esac

k3s-up: k3s-fixtures k3s-deps k3s-stem-check k3s-values-check ## Install fixtures, vendor deps, then install/upgrade the release from git's values and wait for the catalog
	@$(K3S_PINS_CHECK)
	$(HELM) upgrade --install rask ./chart --wait --wait-for-jobs --timeout 20m --take-ownership $(K3S_VALUES)
	$(KUBECTL) rollout status deploy/rask-catalog --timeout=300s
	$(KUBECTL) rollout status deploy/rask-catalog-rows --timeout=300s
	@# The bus fixture's install does not wait for the bus, whose pods start once rask is installed.
	$(if $(filter nats,$(FIXTURES)),$(KUBECTL) rollout status statefulset/rask-nats --timeout=300s)
	$(if $(filter nats,$(FIXTURES)),$(KUBECTL) rollout status deploy/rask-nats-signer --timeout=300s)
	@$(MAKE) --no-print-directory k3s-images-check
	@echo "API → http://<node-ip>/api/catalog/v1/… and /api/catalog/management/v1/commit-events   (host-less routes on Traefik's Gateway; over VS Code/ssh -L forward port 80 → http://localhost:<port>/)"

# k3s-up must have run first: it gives the operator's ServiceAccount its role on the catalog (`operator` in
# deploy/values-local.yaml).
K3S_OPERATOR_VALUES ?= deploy/operator/values-local.yaml
K3S_OPERATOR_NAMESPACES ?= deploy/operator/namespaces-local.yaml
k3s-operator: k3s-extra-values-check ## Install or upgrade the operator's CRD release and its own release from deploy/operator/values-local.yaml and K3S_OPERATOR_EXTRA_VALUES, after the namespaces it watches
	$(KUBECTL) apply $(foreach f,$(K3S_OPERATOR_NAMESPACES),-f $(f))
	$(HELM) upgrade --install rask-operator-crds ./operator/charts/rask-operator-crds --reset-values --wait
	$(HELM) upgrade --install rask-operator ./operator/charts/rask-operator --reset-values -f $(K3S_OPERATOR_VALUES) $(foreach f,$(K3S_OPERATOR_EXTRA_VALUES),-f $(f)) --wait --timeout 5m

K3S_TENANTS ?= deploy/tenants/local.yaml deploy/tenants/e2e-suites.yaml

k3s-tenants: ## Apply the estate's tenant resources (K3S_TENANTS) for the rask operator to reconcile, and wait until each is Ready
	$(KUBECTL) apply $(foreach f,$(K3S_TENANTS),-f $(f))
	$(KUBECTL) wait --for=condition=Ready --timeout=5m $(foreach f,$(K3S_TENANTS),-f $(f))

helm-history: ## The release's last MAX=10 revisions
	$(HELM) history rask --max $(or $(MAX),10)

helm-rollback: ## Roll the release back to REV=<revision> (a killed upgrade leaves it pending-upgrade until this runs)
	@test -n "$(REV)" || { echo "!! make helm-rollback REV=<revision>   (make helm-history lists them)" >&2; exit 1; }
	$(HELM) rollback rask $(REV) --wait

k3s-values: k3s-values-check ## Print the values `make k3s-up` supplies, as `helm get values rask -o json` reads them (a server dry run: writes nothing)
	@$(K3S_PINS_CHECK)
	@$(HELM) upgrade --install rask ./chart --dry-run=server -o json $(K3S_VALUES) | jq -S .config

k3s-images-check: ## Check that every running pod's own images are the ones deploy/values-live-pins.yaml pins
	@$(KUBECTL) get pods -l app.kubernetes.io/instance=rask -o json | uv run python scripts/k3s_pods_run_the_pinned_images.py $(K3S_PINS)

k3s-stem-check: ## Refuse an upgrade while any image stem runs more than one tag
	@# The chart takes one tag per image stem, so an upgrade would silently revert a workload that `kubectl set image` had
	@# moved to another tag.
	@KUBECONFIG=$(KUBECONFIG) RELEASE_NAMESPACE=$(RELEASE_NAMESPACE) ./scripts/k3s-pins.sh --check-only

k3s-pins: ## Set TAGS="<stem>=<tag> ..." in the committed deploy/values-live-pins.yaml, the images the estate runs
	@# Do not pass $(KUBECTL) here: it holds an assignment and a command, and the script takes one program name.
	@KUBECONFIG=$(KUBECONFIG) RELEASE_NAMESPACE=$(RELEASE_NAMESPACE) ./scripts/k3s-pins.sh $(foreach t,$(TAGS),--tag $(t)) $(K3S_PINS)
	@echo ">> now: make k3s-up"

k3s-converge: k3s-values-check ## Move every workload of an image stem to one tag and upgrade, after k3s-stem-check refused k3s-up. STEM=lance-rest-catalog TAG=main-<sha>
	@test -n "$(TAG)" || { echo "!! TAG is required, e.g. make k3s-converge TAG=main-$$(git rev-parse --short=8 HEAD)"; exit 2; }
	@./scripts/k3s-pins.sh --tag $(or $(STEM),lance-rest-catalog)=$(TAG) $(K3S_PINS)
	@$(K3S_PINS_CHECK)
	$(HELM) upgrade --install rask ./chart --wait --wait-for-jobs --timeout 20m --take-ownership $(K3S_VALUES)
	@# The check reads every stem, and another one being split does not make this upgrade a failure, so it only reports.
	@# No backticks in these messages: the shell would run what they hold.
	@if KUBECONFIG=$(KUBECONFIG) ./scripts/k3s-pins.sh --check-only; then \
	  echo ">> every stem converged — 'make k3s-up' will now pass its own check"; \
	else \
	  echo ">> this deploy SUCCEEDED, but another stem is still split (named above)."; \
	  echo ">> 'make k3s-up' will keep refusing until that one is converged too — same fix, different TAG/STEM."; \
	fi

k9s: bootstrap ## Browse the k3s cluster in k9s (the chart's NOTES.txt points here)
	@KUBECONFIG=$(KUBECONFIG) $(LOCALBIN)/k9s

k3s-down: ## Uninstall the rask release (the fixtures and their volumes stay)
	$(HELM) uninstall rask --ignore-not-found --wait

# ---- kind (a throwaway cluster for the e2e lane) ----
# kind starts its nodes on a container runtime, so these targets need one on the host. `make bootstrap` does not.
.PHONY: bootstrap kind-up kind-down e2e-ci e2e-release e2e-isolation e2e-container-deletes e2e-fga-model

LOCALBIN     := $(CURDIR)/.localbin
KIND         := $(LOCALBIN)/kind
KIND_CLUSTER := rask
# A shell `case` would not work here: its `)` closes make's $(shell …).
HOST_OS   := $(shell uname -s | tr '[:upper:]' '[:lower:]')
HOST_ARCH := $(shell uname -m | sed -e 's/x86_64/amd64/' -e 's/aarch64/arm64/')
KIND_V    := v0.25.0
KUBECTL_V := v1.31.3
FGA_V     := 0.6.4
K9S_V     := v0.32.7
HELM_DOCS_V := 1.14.2
# The `schema` binary of helm-values-schema-json.
HELM_SCHEMA_V := 2.6.0
# A new version needs its digest in scripts/toolchain.sha256.
FETCH := bash scripts/fetch_pinned.sh
# helm-docs names its assets Linux/Darwin and x86_64/arm64.
HELM_DOCS_ARCH := $(shell uname -m | sed -e 's/aarch64/arm64/')
# k9s tags its assets Linux/Darwin (capitalised), unlike everything else above.
K9S_OS    := $(shell uname -s)

# Each install leaves `.<tool>-<version>` beside the binary, so a tool is fetched again when its pin changes.
pinned = { test -x $(LOCALBIN)/$(1) && test -e $(LOCALBIN)/.$(1)-$(2); }
stamp  = rm -f $(LOCALBIN)/.$(1)-* && touch $(LOCALBIN)/.$(1)-$(2)

bootstrap: ## Download kind/kubectl/fga/k9s/helm-docs/helm-schema into .localbin at their pinned versions. helm must be on PATH
	@mkdir -p $(LOCALBIN)
	@test -n "$(HOST_ARCH)" || { echo "!! unsupported CPU '$$(uname -m)' — need x86_64 or arm64"; exit 1; }
	@$(call pinned,kind,$(KIND_V)) || { echo "kind ->"; $(FETCH) "https://kind.sigs.k8s.io/dl/$(KIND_V)/kind-$(HOST_OS)-$(HOST_ARCH)" $(KIND) && chmod +x $(KIND) && $(call stamp,kind,$(KIND_V)); }
	@$(call pinned,kubectl,$(KUBECTL_V)) || { echo "kubectl ->"; $(FETCH) "https://dl.k8s.io/release/$(KUBECTL_V)/bin/$(HOST_OS)/$(HOST_ARCH)/kubectl" $(LOCALBIN)/kubectl && chmod +x $(LOCALBIN)/kubectl && $(call stamp,kubectl,$(KUBECTL_V)); }
	@$(call pinned,fga,$(FGA_V)) || { echo "fga ->"; $(FETCH) "https://github.com/openfga/cli/releases/download/v$(FGA_V)/fga_$(FGA_V)_$(HOST_OS)_$(HOST_ARCH).tar.gz" $(LOCALBIN)/.fga.tgz && tar xzf $(LOCALBIN)/.fga.tgz -C $(LOCALBIN) fga && rm $(LOCALBIN)/.fga.tgz && $(call stamp,fga,$(FGA_V)); }
	@$(call pinned,k9s,$(K9S_V)) || { echo "k9s ->"; $(FETCH) "https://github.com/derailed/k9s/releases/download/$(K9S_V)/k9s_$(K9S_OS)_$(HOST_ARCH).tar.gz" $(LOCALBIN)/.k9s.tgz && tar xzf $(LOCALBIN)/.k9s.tgz -C $(LOCALBIN) k9s && rm $(LOCALBIN)/.k9s.tgz && $(call stamp,k9s,$(K9S_V)); }
	@$(call pinned,helm-docs,$(HELM_DOCS_V)) || { echo "helm-docs ->"; $(FETCH) "https://github.com/norwoodj/helm-docs/releases/download/v$(HELM_DOCS_V)/helm-docs_$(HELM_DOCS_V)_$(K9S_OS)_$(HELM_DOCS_ARCH).tar.gz" $(LOCALBIN)/.helm-docs.tgz && tar xzf $(LOCALBIN)/.helm-docs.tgz -C $(LOCALBIN) helm-docs && rm $(LOCALBIN)/.helm-docs.tgz && $(call stamp,helm-docs,$(HELM_DOCS_V)); }
	@$(call pinned,helm-schema,$(HELM_SCHEMA_V)) || { echo "helm-schema ->"; $(FETCH) "https://github.com/losisin/helm-values-schema-json/releases/download/v$(HELM_SCHEMA_V)/helm-values-schema-json_$(HELM_SCHEMA_V)_$(HOST_OS)_$(HOST_ARCH).tgz" $(LOCALBIN)/.helm-schema.tgz && tar xzf $(LOCALBIN)/.helm-schema.tgz -C $(LOCALBIN) schema && mv $(LOCALBIN)/schema $(LOCALBIN)/helm-schema && rm $(LOCALBIN)/.helm-schema.tgz && $(call stamp,helm-schema,$(HELM_SCHEMA_V)); }
	@command -v helm   >/dev/null || { echo "!! helm not on PATH — install https://helm.sh/docs/intro/install/"; exit 1; }
	@echo "toolchain ready in .localbin ($(HOST_OS)/$(HOST_ARCH))"

kind-up: bootstrap ## Create the rask kind cluster (idempotent; deploy/kind/kind-config.yaml)
	@$(KIND) get clusters 2>/dev/null | grep -qx $(KIND_CLUSTER) || \
	  $(KIND) create cluster --name $(KIND_CLUSTER) --config deploy/kind/kind-config.yaml --wait 150s

kind-down: ## Delete the rask kind cluster
	$(KIND) delete cluster --name $(KIND_CLUSTER)

e2e-live: ## Run the e2e suites against the deployed k3s release, reading its addresses and credentials from the cluster
	@bash scripts/e2e_live.sh $(ARGS)

e2e-ci: bootstrap ## Install the governed stack on kind and run every e2e session on it (CI's e2e-stack job)
	CLUSTER=$(KIND_CLUSTER) RELEASE=rask bash scripts/e2e_stack.sh

e2e-release: bootstrap ## Phase 1 on kind against a published release (VERSION=0.6.0 CHARTS=oci://<registry>/charts)
	@test -n "$(VERSION)" || { echo "  !! e2e-release needs VERSION=<release> and CHARTS=oci://<registry>/charts"; exit 2; }
	@test -n "$(CHARTS)" || { echo "  !! e2e-release needs VERSION=<release> and CHARTS=oci://<registry>/charts"; exit 2; }
	CLUSTER=$(KIND_CLUSTER) RELEASE=rask E2E_SESSIONS=phase1 PUBLISHED_VERSION=$(VERSION) PUBLISHED_CHARTS=$(CHARTS) bash scripts/e2e_stack.sh

e2e-isolation: ## A tenant's vended credential against another tenant's tables, on a deployed release (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-isolation needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3, or run: bash scripts/e2e_live.sh tests/e2e-py/test_credential_isolation_e2e.py"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-isolation needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3, or run: bash scripts/e2e_live.sh tests/e2e-py/test_credential_isolation_e2e.py"; exit 1; }
	@test -n "$(LANCE_E2E_S3)" || { echo "  !! e2e-isolation needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3, or run: bash scripts/e2e_live.sh tests/e2e-py/test_credential_isolation_e2e.py"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_S3=$(LANCE_E2E_S3) uv run pytest tests/e2e-py/test_credential_isolation_e2e.py -m e2e -v --require-live

# `bash scripts/e2e_live.sh <file>` runs any of these suites with the addresses and credentials of the running release.
e2e-fga-model: ## The deployed OpenFGA model matches this repository's
	@test -n "$(LANCE_E2E_FGA)" || { echo "  !! set LANCE_E2E_FGA (a deployed OpenFGA), or run: bash scripts/e2e_live.sh tests/e2e-py/test_the_deployed_model_is_the_one_the_code_reasons_about.py"; exit 1; }
	uv run pytest tests/e2e-py/test_the_deployed_model_is_the_one_the_code_reasons_about.py -m e2e -v --require-live

e2e-container-deletes: ## A recoverable namespace cascade and its undrop, vs a deployed release
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! set LANCE_E2E_CATALOG_URL and LANCE_E2E_CREDENTIALS (a directory holding the token file), or run: bash scripts/e2e_live.sh tests/e2e-py/test_the_container_tier_deletes_are_driven.py"; exit 1; }
	uv run pytest tests/e2e-py/test_the_container_tier_deletes_are_driven.py -m e2e -v --require-live

# ---- one target per e2e suite marker -----------------------------------------
# Each needs a deployed release and fails without its variables. A suite's marker, its target and its E2E_SUITES entry go
# together. This .PHONY must follow the assignment, because make expands prerequisites as it reads them.
E2E_SUITES = byo-branch byo-erasure byo-pipeline cas chaos cleanup compaction edge load observability phase1 soak
.PHONY: $(addprefix e2e-,$(E2E_SUITES))

e2e-byo-branch:     ## A stock client commits on a branch with a vended credential, and main is unchanged
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-byo-branch needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-byo-branch needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) uv run pytest tests/e2e-py -m byo_branch -v --require-live
e2e-byo-erasure:    ## A client's job carries out an erasure the catalog recorded, and the catalog releases what it verified
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-byo-erasure needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-byo-erasure needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) uv run pytest tests/e2e-py -m byo_erasure -v --require-live
e2e-byo-pipeline:   ## A stock client's pipeline seeds a table, derives another with provenance, and is followed on the commit feed
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-byo-pipeline needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-byo-pipeline needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) uv run pytest tests/e2e-py -m byo_pipeline -v --require-live
e2e-cas:            ## The store's conditional writes (LANCE_E2E_CREDENTIALS is a directory that holds the store-token file)
	@test -n "$(LANCE_E2E_S3_ENDPOINT)" || { echo "  !! e2e-cas needs LANCE_E2E_S3_ENDPOINT, LANCE_E2E_CREDENTIALS"; exit 1; }
	@test -n "$(LANCE_E2E_CREDENTIALS)" || { echo "  !! e2e-cas needs LANCE_E2E_S3_ENDPOINT, LANCE_E2E_CREDENTIALS"; exit 1; }
	LANCE_E2E_S3_ENDPOINT=$(LANCE_E2E_S3_ENDPOINT) LANCE_E2E_CREDENTIALS=$(LANCE_E2E_CREDENTIALS) uv run pytest tests/e2e-py -m cas -v --require-live
e2e-chaos:          ## Outage drills: each takes one dependency of the live release down, calls the doors, and restores it (needs kubectl on the release's cluster)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster"; exit 1; }
	@test -n "$(LANCE_E2E_S3)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_S3=$(LANCE_E2E_S3) uv run pytest tests/e2e-py -m chaos -v --require-live --chaos
e2e-cleanup:        ## Maintenance's removal of a table's old versions and the event it leaves, which waits fifteen minutes for them to stop being readable
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-cleanup needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-cleanup needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-cleanup needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	@test -n "$(LANCE_E2E_GREPTIME_URL)" || { echo "  !! e2e-cleanup needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_GREPTIME_URL=$(LANCE_E2E_GREPTIME_URL) uv run pytest tests/e2e-py -m cleanup -v --require-live
e2e-compaction:     ## The deployed maintenance worker's pass over a table after a commit, and what the owner's compaction of it leaves
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-compaction needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-compaction needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-compaction needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	@test -n "$(LANCE_E2E_CREDENTIALS)" || { echo "  !! e2e-compaction needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_CREDENTIALS=$(LANCE_E2E_CREDENTIALS) uv run pytest tests/e2e-py -m compaction -v --require-live
# `--dist loadfile` keeps a file's tests on one worker. Some files share process-wide state between their tests, such as
# the `lance.audit` logger.
check-fast: $(OPENFGA_BIN) $(POSTGRES_STAMP) $(OPENBAO_BIN) ## The root unit, chart and integration tests in parallel
	uv run pytest tests/unit tests/chart tests/integration -q -n 16 --dist loadfile

e2e-edge:           ## Each /api prefix through the cluster's Gateway: refused without a token or with another audience's, and an idle connection stays open
	@test -n "$(RASK_E2E_EDGE_URL)" || { echo "set RASK_E2E_EDGE_URL, e.g. make e2e-edge RASK_E2E_EDGE_URL=http://10.16.51.55 LANCE_E2E_DEX=http://localhost:8080/dex"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "set LANCE_E2E_DEX, the Dex the estate's issuer names, e.g. http://localhost:8080/dex"; exit 1; }
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "set LANCE_E2E_CATALOG_URL, the catalog's Service address, e.g. http://<cluster ip>:2333"; exit 1; }
	RASK_E2E_EDGE_URL=$(RASK_E2E_EDGE_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) uv run pytest tests/e2e-py -m edge -v --require-live
e2e-load:           ## Load through the Gateway at 1 and then 2 catalog replicas, which scales the live catalog and puts it back. RASK_LOAD_SECONDS (600) and RASK_LOAD_WORKERS (16) size it, and RASK_LOAD_REPORT names a file for the numbers (needs kubectl on the release's cluster)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	@test -n "$(RASK_E2E_EDGE_URL)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	@test -n "$(LANCE_E2E_GREPTIME_URL)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) RASK_E2E_EDGE_URL=$(RASK_E2E_EDGE_URL) LANCE_E2E_GREPTIME_URL=$(LANCE_E2E_GREPTIME_URL) uv run pytest tests/e2e-py -m load -v -s --require-live --load
e2e-observability:  ## One table create leaves its metric, its trace from the catalog to maintenance, and logs in GreptimeDB
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-observability needs LANCE_E2E_CATALOG_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	@test -n "$(LANCE_E2E_GREPTIME_URL)" || { echo "  !! e2e-observability needs LANCE_E2E_CATALOG_URL, LANCE_E2E_GREPTIME_URL"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_GREPTIME_URL=$(LANCE_E2E_GREPTIME_URL) uv run pytest tests/e2e-py -m observability -v --require-live
e2e-phase1:         ## Phase 1's acceptance: one run of a client's pipeline and every criterion read off it. LANCE_E2E_CREDENTIALS is a directory that holds the service-token file. `bash scripts/e2e_live.sh -m phase1 --require-live --chaos --keep-drive PATH` adds the outage drills and keeps the run for `make e2e-soak`
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	@test -n "$(LANCE_E2E_CREDENTIALS)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_CREDENTIALS=$(LANCE_E2E_CREDENTIALS) uv run pytest tests/e2e-py -m phase1 -v --require-live
e2e-soak:           ## Phase 1's soak: read the run an acceptance kept at SOAK=PATH again five minutes later, then remove its tenant
	@test -n "$(SOAK)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3"; exit 1; }
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3"; exit 1; }
	@test -n "$(LANCE_E2E_S3)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_S3=$(LANCE_E2E_S3) uv run pytest tests/e2e-py -m soak -v --require-live --soak $(SOAK)

# ---- the local image path (registry + Dagger engine) ------------------------
# Run `make dev-registry` once per host, and `make dagger-engine` once per host and again when dagger.json's engineVersion
# moves.
dagger-engine: ## Create the Dagger engine, which may push to the plain-HTTP dev registry
	@bash scripts/dagger-engine.sh

# ---- reclaiming the dev loop's disk -----------------------------------------
# Nothing else removes old images from the dev registry. Everything these delete can be built again.
registry-gc: ## Delete the dev registry's old images, keeping those in use, pinned or newest
	@bash scripts/registry-gc.sh

dagger-gc: ## Prune the Dagger engine's build cache to its configured ceiling
	@$(DAGGER) core engine local-cache prune

dev-gc: registry-gc dagger-gc ## Reclaim both the registry and the Dagger cache
	@df -h / | tail -1 | awk '{print ">> disk: "$$4" free, "$$5" used"}'

dev-registry: ## One-time: local image registry + point k3s at it (sudo; restarts k3s)
	bash scripts/k3s-registry.sh
