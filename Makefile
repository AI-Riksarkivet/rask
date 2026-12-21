.PHONY: openlineage-models openlineage-models-check k3s-extra-values-check fga-store-check sbom registry-gc dagger-gc dev-gc help install build test lint lint-imports fmt clean typecheck knip comment-gate check coverage fga-test ci dev dev-k3s frontend-build frontend-check console-image claude-bootstrap k3s-install k3s-fixtures k3s-deps k3s-build k3s-import k3s-up k3s-values k3s-values-check helm-history helm-rollback k3s-down k3s-purge k9s bootstrap dev-registry prod-render-check chart-docs chart-docs-check alert-rules-check alert-rules-drill audit smoke-rustfs rustfs-lifecycle rustfs-provisioning schema-compat upgrade-from-previous backup-restore governance-chain nats-auth release-handoff go-fmt operator-check operator-lane k3s-operator k3s-tenants scan-config scan-secrets scan-image seed-dev maintain-due e2e-isolation e2e-container-deletes e2e-fga-model

help:
	@echo "Targets:"
	@echo "  install build test lint fmt clean"
	@echo "  typecheck knip check ci   frontend-check frontend-build"
	@echo "  dev                                    — the console (Vite HMR, /api → RASK_EDGE_URL)"
	@echo "  dev-k3s                                — the console against the IN-CLUSTER edge (Traefik, port-forwarded)"
	@echo "  console-image                          — the console's static-file image (web + serve.ts), as an OCI tarball"
	@echo "  dev-gc                                 — reclaim the dev registry + the Dagger cache"
	@echo "  claude-bootstrap                       — install Claude Code skills & verify config"

# --all-packages, not a bare `uv sync`: a bare sync installs the ROOT project only and
# omits every workspace member, so a fresh clone gets a venv where `import lakehouse`
# fails. Same flag as .dagger — one behaviour everywhere.
install:
	bun --cwd=frontend install
	uv sync --all-packages
	@# BOTH hook types, and the second one is the reason this line exists. `prek install` with no
	@# --hook-type writes only `.git/hooks/pre-commit`, so every hook declared `stages = ["commit-msg"]`
	@# is configured and never runs. Measured 2026-09-10: `conventional-pre-commit` and
	@# `no-co-authored-by-claude` had both been dead the whole time, and 108 commits in 24 hours carried
	@# the trailer the second one exists to refuse. A gate that cannot fire is worse than no gate — it
	@# reads as enforcement in the config while the rule goes unheld.
	@command -v prek >/dev/null 2>&1 && prek install --hook-type pre-commit --hook-type commit-msg || echo "  (prek not on PATH — git hooks NOT installed)"
	@# The Claude Code plugins (ra-skills, the mattpocock skills) and the svelte MCP server install here too,
	@# so a new machine does not depend on someone remembering a second command.
	@# The chart tests render chart/ and the fixture charts, so `make test` needs their subcharts on disk.
	@command -v helm >/dev/null 2>&1 && $(MAKE) --no-print-directory k3s-deps || echo "  (helm not on PATH — subcharts NOT fetched; the chart tests in make test will fail until make k3s-deps runs)"
	@command -v claude >/dev/null 2>&1 && $(MAKE) --no-print-directory claude-bootstrap || echo "  (claude CLI not on PATH — Claude Code plugins NOT installed; run make claude-bootstrap after installing it)"

build:
	uv sync --all-packages
	bun --cwd=frontend run build

# Python tests via pytest. The console has its own unit suite (vitest): `bun --cwd=frontend run test` runs it, and CI
# runs both, so this target covers ONE plane.
# `not e2e`: tests/e2e-py is collectable (so the collection gate in
# tests/unit/test_e2e_collection_gate.py can see it) but its suites need a LIVE deployed
# stack — run them via `make e2e-ci` / the per-suite targets.
# PARALLEL BY DEFAULT, and it is the difference between a loop someone runs and a loop someone skips.
# Measured 2026-09-24 on this host (nproc 64): the default testpaths take **854 s** in one process and
# **102 s** at `-n 16` — 8.4x, with identical results (10,357 passed / 161 skipped / 2 xfailed both
# ways). `pytest-xdist` was already a dependency and nothing used it.
#
# NOT IN `addopts`, deliberately. That would also force sixteen workers on every in-container run,
# where `nproc` reads the HOST's core count while `cpu.max` grants one — the same
# mismatch `chart/values.yaml` records for the maintenance pod. A target-level default an operator can
# override is the honest shape: `make test PYTEST_WORKERS=4`, or `PYTEST_WORKERS=0` for one process
# when a failure needs a readable traceback.
PYTEST_WORKERS ?= 16
PYTEST_PARALLEL = $(if $(filter 0,$(PYTEST_WORKERS)),,-n $(PYTEST_WORKERS))

# Every dagger call in this file names the engine it runs on. An unscoped CLI that provisions an engine of its own
# removes the other `dagger-engine-*` containers, the estate's `dagger-engine-rask` among them (measured on dagger
# 0.21.8 and 1.0), so a call goes to the engine `make dagger-engine` creates or fails. CI calls dagger directly, on the
# engine its runner provisions, never through these targets.
DAGGER_ENGINE_NAME ?= dagger-engine-rask
DAGGER = _EXPERIMENTAL_DAGGER_RUNNER_HOST=docker-container://$(DAGGER_ENGINE_NAME) dagger

# The OpenFGA server the offline suite asserts authorization outcomes against (root `conftest.py::openfga`, [[LH-235]]):
# the static binary out of the very image `.dagger/governed.go` pins and `dagger call test` copies onto PATH, so a
# developer box and CI evaluate the model with one server. It depends on that file, so a bumped pin re-exports it.
OPENFGA_BIN := $(CURDIR)/.localbin/openfga
OPENFGA_IMAGE = $(shell sed -n 's/^[[:space:]]*openfgaImage[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' .dagger/governed.go)
$(OPENFGA_BIN): .dagger/governed.go
	@test -n "$(OPENFGA_IMAGE)" || { echo "!! no openfgaImage pin read from .dagger/governed.go"; exit 1; }
	@mkdir -p $(dir $@)
	$(DAGGER) core container from --address=$(OPENFGA_IMAGE) file --path=/openfga export --path=$@
	@chmod +x $@ && touch $@
.PHONY: openfga
openfga: $(OPENFGA_BIN) ## Export the pinned OpenFGA server binary to .localbin, for the suite's authorization tests

# The secret store the chart suite converges a client's declarations against
# (`tests/chart/test_the_dev_store_converges_what_a_clients_values_declare.py`): the static binary out of the image the
# openbao fixture pins (`deploy/fixtures/openbao/chart/values.yaml`, the one pin), which `dagger call chart-tests` copies
# onto PATH. It depends on the pin, so a bumped image re-exports it.
OPENBAO_BIN := $(CURDIR)/.localbin/bao
OPENBAO_IMAGE = $(shell sed -n 's/^image:[[:space:]]*\([^[:space:]]*\).*/\1/p' deploy/fixtures/openbao/chart/values.yaml)
$(OPENBAO_BIN): deploy/fixtures/openbao/chart/values.yaml
	@test -n "$(OPENBAO_IMAGE)" || { echo "!! no image pin read from deploy/fixtures/openbao/chart/values.yaml"; exit 1; }
	@mkdir -p $(dir $@)
	$(DAGGER) core container from --address=$(OPENBAO_IMAGE) file --path=/bin/bao export --path=$@
	@chmod +x $@ && touch $@
.PHONY: openbao
openbao: $(OPENBAO_BIN) ## Export the openbao fixture's pinned server binary to .localbin, for the chart suite's store tests

# The shellcheck `make lint` judges every shell script with (scripts/shellcheck.sh): the static binary out of the image
# `.dagger/checks.go` pins and `dagger call lint` runs, so a developer box and CI judge the scripts with one binary.
SHELLCHECK_BIN := $(CURDIR)/.localbin/shellcheck
SHELLCHECK_IMAGE = $(shell sed -n 's/^const shellcheckImage[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' .dagger/checks.go)
$(SHELLCHECK_BIN): .dagger/checks.go
	@test -n "$(SHELLCHECK_IMAGE)" || { echo "!! no shellcheckImage pin read from .dagger/checks.go"; exit 1; }
	@mkdir -p $(dir $@)
	$(DAGGER) core container from --address=$(SHELLCHECK_IMAGE) file --path=/bin/shellcheck export --path=$@
	@chmod +x $@ && touch $@
.PHONY: shellcheck
shellcheck: $(SHELLCHECK_BIN) ## Export the pinned shellcheck binary to .localbin, for make lint

# The Postgres server the offline suite's databases live on (root `conftest.py::postgres`, `tests/postgres_server.py`):
# the server of the image the development fixture pins (`deploy/fixtures/postgres/chart/values.yaml`, the one pin), laid
# out by `.dagger/postgres.go` as one directory that runs from anywhere as an ordinary user, with the shared libraries
# of the image's own architecture. `dagger call test` copies the same directory to the same path. It depends on the pin
# and the layout, so a bumped image or a changed layout re-exports it; the stamp is written last, so an interrupted
# export is redone.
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

# The import-layer contracts in `.importlinter` (the lakehouse's, which name no client module), then each member's
# own: every workspace member whose pyproject declares `[tool.importlinter]`, none today. A member's contract travels
# with its tree, so this target names no member and holds with any member's tree deleted (XC-188). `uv run --with` layers the pinned
# import-linter over the workspace venv, so the graph it walks is the workspace's own editable installs.
lint-imports:
	uv run --with import-linter==2.15 lint-imports
	@for config in $$(grep -l '^\[tool\.importlinter\]' services/*/pyproject.toml packages/*/pyproject.toml); do \
		echo "lint-imports --config $$config"; \
		uv run --with import-linter==2.15 lint-imports --config "$$config" || exit 1; \
	done

fmt:
	uv run ruff format .
	bun --cwd=frontend run fmt

# ---- comment rule (forward-only; docs/adr/0044-comments-carry-rationale-and-provenance-never-a-changelog.md) -------------------------
# Kind (3) prose — a comment whose subject is a previous comment — is banned in NEW code. The 35,279
# lines already written are deliberately left alone, so this reads ADDED lines only and is green at
# HEAD by construction. `prek` runs the same script on `--staged`; CI runs it as `dagger call comment-gate` on the diff
# of exactly what a push or pull request adds (ci.yml's ms-comment-gate). `--report` prints the standing population and
# always exits 0.
# NOT wired into `make check`: check is a whole-tree gate and this one is a diff gate, and pretending
# otherwise is how a diff gate ends up either red for everyone or scoped to nothing.
comment-gate:
	uv run python scripts/comment_history_gate.py --worktree

clean:
	rm -rf .venv node_modules **/node_modules **/dist **/.svelte-kit

# ---- python (uv workspace) -------------------------------------------------
typecheck:
	uv run --frozen ty check

# ---- OpenAPI contract (docs/*-openapi.json) --------------------------------
# The committed specs ARE the reviewable contract, generated from the live FastAPI
# apps. CI enforces drift via `dagger call openapi` (.dagger/openapi.go, ci.yml) —
# these targets are the same gate, reachable locally. Both scripts/gen_openapi.py
# and .dagger/openapi.go referenced them by name for months before they existed.
# `--all-packages` is load-bearing: the root pyproject has `dependencies = []`, so a plain
# `uv run` installs no workspace member and `import catalog.main` fails. CI gets this via
# .dagger/test.go's `uv sync --all-packages`; locally we do the same.
#
# THE SPEC HAS TWO READERS and the generator writes both: the JSON, and the TypeScript client
# openapi-typescript derives from it. Regenerating only the JSON leaves the client naming a value set
# the bus no longer sends — which is unobservable to every Python gate, so the target does both and
# the check diffs all four files.
openapi:
	uv sync --all-packages
	uv run --no-sync scripts/gen_openapi.py
	bun --cwd=frontend run gen:types

# Diffs against HEAD, not the index: `git diff` alone compares to the index, so a *staged*
# drifted spec would pass falsely. CI's dagger function snapshots the committed files and
# diffs the regenerated output back, which is what `git diff HEAD` reproduces.
openapi-check: openapi
	@git diff HEAD --exit-code -- docs/catalog-openapi.json frontend/console/src/lib/api/generated/catalog.ts \
	  || { echo "!! OpenAPI drift: a route changed without refreshing the spec or its client. Commit the diff above."; exit 1; }
	@echo "OpenAPI specs match the committed contract"

# ---- OpenLineage models (packages/lakehouse/src/lakehouse/events/openlineage_models.py) -------------------------------
# Every lineage event is built from models generated from the OpenLineage schemas `spec/lakehouse-events.json` gathers;
# the module is committed, and the check regenerates it and diffs against HEAD, as `openapi-check` does for the specs.
openlineage-models:
	bash scripts/openlineage_models.sh

openlineage-models-check: openlineage-models
	@git diff HEAD --exit-code -- packages/lakehouse/src/lakehouse/events/openlineage_models.py \
	  || { echo "!! OpenLineage model drift: a schema or the generator changed without regenerating the models. Commit the diff above."; exit 1; }
	@echo "OpenLineage models match the committed schemas"

# ---- the console image -----------------------------------------------------
# The console is one static single-page app served by its own `serve.ts` (.docker/frontend.dockerfile). The build goes
# through DAGGER (scripts/dagger-image.sh -> `dagger call image --name=frontend`), like every image in this repository;
# the helper supplies the OCI provenance args (BUILD_DATE / VCS_REF / VERSION), because a Dagger Function is sandboxed
# and cannot read git. The image lands as an OCI tarball named web-console:$(CONSOLE_TAG), which `make k3s-import` or
# `kind load image-archive` loads with no docker daemon.
CONSOLE_TAG ?= dev

console-image: ## Build the console's image as an OCI tarball (web-console:$(CONSOLE_TAG), $(K3S_IMAGE_DIR)/web-console.tar)
	VERSION="$(CONSOLE_TAG)" bash scripts/dagger-image.sh --name frontend --tag web-console:$(CONSOLE_TAG) --out $(K3S_IMAGE_DIR)/web-console.tar

# ---- chart gates (prod overlay + alert rules) -------------------------------
# CI enforces both via `dagger call charts` (.dagger/charts.go), which shells out to these two
# targets BY NAME — and neither existed, so `dagger call charts` died at the first of them and the
# prod-overlay HA/security invariants and the alert-rule proofs had never once run. Exactly the
# defect the OpenAPI note above records ("referenced them by name for months before they existed"),
# repeated one section down; and both assets already specify their own commands — scripts/
# prod_render_check.sh's header says "Run: `make prod-render-check`", and deploy/alerting/
# rules_test.yml's says this target runs check-then-test. Only the wrappers were missing.
#
# Bare `helm`/`promtool` on purpose: the Dagger container curls both to /usr/local/bin and
# deliberately excludes .localbin so a host-downloaded binary cannot shadow the pinned one.
prod-render-check: ## Render values-prod.yaml and assert its HA + security switches are ON
	./scripts/prod_render_check.sh

# `promtool` is resolved, not assumed. A bare `promtool` had never been on PATH here: `make bootstrap`
# installs it into .localbin and NOTHING prepends that to PATH — `.dagger/charts.go` asserted in a
# comment that "the Makefile's `export PATH := $(LOCALBIN):…` prepend" existed, and `git log -S` finds
# no such line has EVER been in this file. So this target died with "make: promtool: No such file or
# directory" on any box without a globally-installed promtool, and it died in CI too for a different
# reason (it is step 7 of charts.go's chain, and step 2 had been failing since 2026-08-04). Nothing has
# run these alert rules in either place.
# PATH first, .localbin second, deliberately: inside the Dagger gate container the pinned
# /usr/local/bin/promtool is on PATH and .localbin is excluded from the mount, so PATH wins there and
# the pinned binary stays the single source of truth — which is what that charts.go comment MEANT.
alert-rules-check: ## promtool: the alert rules are valid AND actually fire on synthetic series
	@PROMTOOL=$$(command -v promtool 2>/dev/null || echo $(LOCALBIN)/promtool); \
	  [ -x "$$PROMTOOL" ] || { echo "!! promtool not found on PATH or in $(LOCALBIN) — run 'make bootstrap'"; exit 1; }; \
	  "$$PROMTOOL" check rules deploy/alerting/rules.yml && \
	  "$$PROMTOOL" test rules deploy/alerting/rules_test.yml

# promtool is PROMETHEUS. Production is vmalert -> GreptimeDB, and the two do not accept the same
# PromQL: two rules shipped that promtool called SUCCESS and GreptimeDB answered 400/500, so they
# could never fire and nothing reported it. This replays every rule against the real engine.
# Exit 2 (no datasource) is a SKIP so a laptop without a cluster is not a red build — which means it
# is the k3s/CI run that actually proves anything. Run it before shipping a rule change.
alert-rules-drill: ## replay every alert rule against a REAL GreptimeDB (skips with no cluster)
	@uv run python scripts/alert_rules_drill.py; s=$$?; case $$s in 0|2) exit 0;; *) exit $$s;; esac

# ---- frontend dead-code + dep gate (knip, workspace-wide; see knip.json) ---------
# Analyses the whole JS graph at once, so it runs once over the workspace rather than per package.
knip:
	bun --cwd=frontend run knip

# Coverage ON REQUEST, not on every run. `--cov` used to sit in pytest's `addopts`, so every
# invocation in the estate — local, CI, Dagger — computed a report that nothing read: no `fail_under`,
# no xml, no artifact upload, no threshold anywhere. Pure cost on the merge path.
#
# The denominator is every src file of every workspace member, whichever tests ran: `[tool.coverage.run]
# source` names the two workspace directories and `[tool.coverage.report] include_namespace_packages`
# makes discovery walk their src-layout members (without it, a single package's test run discovered 3
# files against 427), and `omit` keeps every `__init__.py`, where several members keep real
# implementation (an app factory, a route table).
#
# NO `fail_under` HERE ON PURPOSE. Picking the number is an owner's decision, and a threshold invented
# by whoever fixed the plumbing is how a gate ends up ratcheted to whatever happened to be true that
# afternoon. The report is honest now; the policy is a separate call.
coverage: $(OPENFGA_BIN) $(POSTGRES_STAMP) $(OPENBAO_BIN) ## The coverage report, computed on request against a correct denominator
	uv run pytest -m "not e2e" --cov --cov-report=term-missing:skip-covered

# `go-fmt` IS IN HERE because a gate that runs nowhere is not a gate. It gated the Go plane from no
# caller at all: not this target, not the CI gate matrix, only a `make go-fmt` nobody types — and
# `.dagger/storage.go` was sitting unformatted in a pushed commit when that was measured (2026-09-24).
check: fmt lint lint-imports typecheck knip fga-test go-fmt operator-check chart-docs-check openlineage-models-check

chart-docs: ## Regenerate chart/README.md and chart/values.schema.json from values.yaml (helm-docs, helm-schema)
	@bash scripts/chart_docs.sh

chart-docs-check: ## Fail when chart/README.md or values.schema.json is stale, or a chart value has no `# --` description
	@bash scripts/chart_docs.sh --check

# The authorization model's OWN suite, plus the drift check between its three copies. Both halves lived
# ONLY in `.github/workflows/ci.yml`, so `make ci` could be fully green on a machine where the model's
# evaluation semantics had never been evaluated — and "runs only in CI" is a synonym for "runs when
# that job happens to be one of the green ones". Wired into `check` so the default developer gate
# covers it; `fga` is already pinned into .localbin by `make bootstrap`.
#
# THE MODEL EXISTS IN THREE COPIES and only one of them is what the app loads: `model.fga` is authored,
# `model.fga.yaml` is what `fga model test` evaluates, and `model.json` is what the service reads at
# runtime. Testing the yaml while shipping the json is how a tested model and a deployed model drift
# apart in silence, so the transform-and-diff is not optional decoration — it is the half that makes
# the other half mean anything.
# `validate` reads `.is_valid` rather than the exit code: measured with fga v0.6.4, an INVALID model
# prints `{"is_valid":false,...}` and exits 0, so gating on `$$?` passes on one. It runs FIRST because
# `model test` does fail on an invalid model (exit 1) but reports it as an rpc error from the test
# runner; and because `model transform` does NOT — it emits well-formed JSON from an invalid model, so
# regenerating `model.json` as `model.fga.yaml`'s header instructs makes the drift check agree.
fga-store-check: ## Does the RUNNING store hold the model this repo declares? (needs a cluster)
	@bash scripts/fga-store-check.sh

# THE FOURTH COPY. `fga-test` below diffs `model.fga` against `model.json` — two files in the repo
# that agree with each other — and the estate already killed a three-copy lie once. The copy it still
# cannot see is the one in the STORE, which is where every live check is answered from.
# Measured 2026-09-22: with both repo files declaring `type estate`, `make fga-test` green and
# `ms-authz` green in CI, the store held ten types and no `estate`. Nothing in the repo could tell
# that state from the one after the hook ran. `fga-store-check` is the only thing that can, and it is
# deliberately NOT in `check`: it needs a live cluster, and `check` is offline.
fga-test: ## The OpenFGA model's validity + its own suite + the three-copy drift check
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
# Every `dagger call` .github/workflows/ci.yml runs is a recipe here (scripts/every_ci_lane_has_a_make_target.py, in
# `make lint`), so a lane CI holds a push to can be run before the push. A lane whose name a local gate already holds
# (`make lint` runs the tools on this host) is `ci-<function>`. BASE names what `ci-comment-gate` judges the change
# against, as CI judges a push against its previous tip.
BASE ?= origin/main
.PHONY: k3s-images-check ci-test ci-lint ci-typecheck ci-openapi ci-alert-rules-drill ci-comment-gate charts chart-tests frontend install-from-empty gitops-from-empty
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
# Same contract as every other gate here: `make audit` == `dagger call audit`, one definition, no
# second description of it. Deliberately NOT folded into `check` — check is offline and fast, these
# reach osv.dev and ghcr for advisory data, and a laptop on a train should not fail `make check`.
#
# audit       osv-scanner over every lockfile + .dagger/go.mod. No build, seconds.
# scan-config trivy misconfig over .docker/ + the chart's production render, and secret detection repo-wide. No build.
# scan-image  trivy over an image DAGGER BUILT — needs the build first, so it is minutes, not seconds.
#             NAME is the .docker/<stem>.dockerfile stem (`frontend` is the console).
audit:
	$(DAGGER) call audit

# The Go plane's formatting gate. `.dagger/` implements every CI gate in this estate and nothing
# checked its own formatting — `gofmt -l` reported two tracked hand-written files unformatted. Same
# contract as `audit` above: one definition, `make go-fmt` == `dagger call go-fmt`.
#
# It runs in a container because there is NO Go toolchain on the developer PATH here, and the
# repository rule is absolute: every container goes through Dagger. `go-fmt-fixed` is the write half —
# `dagger call go-fmt-fixed export --path=.dagger` — because a gate with no paired fixer is a gate
# people work around, and here the only alternative would be installing a toolchain.
go-fmt: ## gofmt gate over the .dagger Go plane (fix: dagger call go-fmt-fixed export --path=.dagger)
	$(DAGGER) call go-fmt

# The operator's Go module (operator/, ADR 0235): what `go generate` writes is current, then gofmt, vet, its tests and
# golangci-lint, all in Dagger (.dagger/operator.go).
operator-check: ## The operator's gate: generated code current, gofmt, vet, tests, golangci-lint (fix: dagger call operator-fixed export --path=operator)
	$(DAGGER) call operator-check

# The operator against a real API server and a real catalog (.dagger/operator.go): a declared project becomes Ready, a
# refused id is reported in status, and the catalog's audit trail names the operator's identity.
operator-lane: ## The operator's lane: a LakehouseProject reconciled against a real catalog
	$(DAGGER) call operator-lane

scan-config:
	$(DAGGER) call scan-config

# scan-secrets reads the full GIT HISTORY, not the working tree — a credential committed and later
# deleted is still public on a public repo. Gates on VERIFIED results only (trufflehog asks the
# provider whether the key works), so it blocks in CI where the other two legs are report-only.
scan-secrets:
	$(DAGGER) call scan-secrets

scan-image:
	@test -n "$(NAME)" || { echo "  !! usage: make scan-image NAME=rest-catalog"; exit 1; }
	$(DAGGER) call scan-image --name=$(NAME)

# THE INVENTORY, not a gate. `scan-image` answers "is this image clean today"; this answers "what is
# IN it", which is the question a new CVE asks and the one nothing here could answer. Emitted from the
# same tarball the scanner reads, so the SBOM describes the exact bytes that were scanned.
sbom: ## CycloneDX SBOM for one image (NAME=rest-catalog) — writes ./sbom-<name>.cdx.json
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
# `frontend/console` builds to static files: no server of its own, the browser signs in to Dex with PKCE and calls the
# lakehouse's /api/* with its bearer. In development Vite serves `frontend/console/dev/config.json` as
# /config.json: the issuer `http://localhost:8080/dex` (the value DEV_ISSUER defaults to, so the token's `iss` is the one
# `make k3s-up` gives the estate) and the client `rask-console`. It proxies /api/* to RASK_EDGE_URL (default :8080): one
# origin on the host that serves both the issuer and the API, as k3s Traefik's Service does. The design system,
# `@ui-kit/core`, is a dependency pinned to a commit and compiled from its source with the app.
dev:                  # the console with Vite HMR, /api → RASK_EDGE_URL, signing in at the issuer dev/config.json names
	bun --cwd=frontend run dev

# How long dev-k3s waits for the port-forwarded Traefik to serve both the issuer and the edge before it gives up. The
# edge serves when the catalog's commit feed door answers through it, 200 or its own 401: the route publishes doors, not
# probes.
DEV_K3S_WAIT ?= 60
dev-k3s:              # the console with Vite HMR against the IN-CLUSTER edge and Dex, both through k3s Traefik on :8080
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

frontend-build:       # production-build the console and the design system
	bun --cwd=frontend run build

frontend-check:       # svelte-check, lint, format, unit tests and knip over the console and its packages
	bun --cwd=frontend run check && bun --cwd=frontend run lint && bun --cwd=frontend run fmt:check && \
	  bun --cwd=frontend run test && bun --cwd=frontend run knip

# ---- dev seeding -----------------------------------------------------------
# The demo estate through the catalog's real doors, in hierarchy order (scripts/seed_estate.py): projects, warehouses,
# namespaces and grants a fresh install shows nothing of.
seed-dev: ## Seed the dev estate's projects, warehouses, namespaces and grants through the catalog (needs a running cluster; TOKEN_FILE=<bearer file> when auth is on)
	uv run python scripts/seed_estate.py $(if $(TOKEN_FILE),--token-file $(TOKEN_FILE),)

# Each table's due maintenance jobs, run by hand through the catalog's doors as the bearer in TOKEN_FILE
# (scripts/maintain_due_tables.py, docs/MAINTENANCE-JOBS.md). A scheduled maintenance job is bring-your-own (ADR 0174)
# and lives outside this repository; this is the same caller run by a person on an estate that has none.
maintain-due: ## Run every due table's maintenance jobs in order, as the person whose bearer TOKEN_FILE holds (ONLY=<namespace> to narrow)
	uv run python scripts/maintain_due_tables.py $(if $(TOKEN_FILE),--token-file $(TOKEN_FILE),) $(if $(ONLY),--only $(ONLY),)

# ---- rustfs (S3-compatible object storage) smoke ---------------------------
# Prove lakehouse.storage and pylance work against a REAL rustfs backend (not moto).
# rustfs serves the S3 API on :9000; rask is storage-agnostic, so this is env-only.
# ONE command, not three. This replaced `rustfs-up` (a DETACHED `docker run`), `smoke-rustfs` and
# `rustfs-down` — the last of which an operator had to remember. The service is bound for exactly the
# life of the smoke: nothing is detached, nothing leaks when it fails, and no host port is taken, so it
# cannot collide with a `make dev-*` stack or a second developer on the same box.
#
# The old shape's `docker run` was one of the estate's last three, and the stated objection to
# converting it was that `as-service up` holds a terminal where `up -d` does not. That is true of a
# two-step shape and irrelevant to a one-step one.
smoke-rustfs: ## Storage smoke vs a REAL rustfs S3 backend (round-trip + a pylance table over s3://)
	$(DAGGER) call smoke-rustfs

# The storage-AGNOSTIC proof: the catalog lifecycle e2e with the bytes on a RustFS service bound to one
# exec, the catalog's records in a database provisioned and migrated as a release does it.
rustfs-lifecycle: ## Catalog lifecycle e2e with the bytes on RustFS (proves S3-agnosticism)
	$(DAGGER) call rustfs-lifecycle

# The previous release's catalog against this tree's schema (ADR 0230 § 11): it keeps serving through the migration and
# runs its own lifecycle e2e, and its restart starts exactly when the schema's floor allows. The previous release is the
# commit deploy/upgrade-from.yaml pins, read from the repository's history; `--repo` names the common git directory, so
# the target runs from a linked worktree too.
schema-compat: ## The previous release's catalog serves through this tree's migration, and restarts as the schema's floor allows
	$(DAGGER) call schema-compat --repo="$$(git rev-parse --path-format=absolute --git-common-dir)"

# A release upgraded from the previous one (ADR 0230 § 11): the previous release installed on an empty k3s, an estate made
# through its doors (grants, a role, the trash, labels, a contract, provenance), this tree's chart and image rolled over
# it with both images serving side by side, and every record read back. The previous release is the commit
# deploy/upgrade-from.yaml pins, read from the repository's history, as schema-compat reads it.
upgrade-from-previous: ## The previous release upgraded to this tree, every kind of record read and written through both images during the rollout
	$(DAGGER) call upgrade-from-previous --repo="$$(git rev-parse --path-format=absolute --git-common-dir)"

# The restore point the platform's backups must make together (docs/runbooks/RUNBOOK-restore.md): this tree installed on
# an empty k3s, an estate made through its doors and backed up by scripts/estate_backup.sh inside the read-only window,
# more written, the Postgres server and the object store replaced with empty ones, the estate restored by the same script,
# and every record read back as it was backed up.
backup-restore: ## The estate backed up, its stores lost, and restored to the backup's point by the development form of the runbook's steps
	$(DAGGER) call backup-restore

# The provisioning hook's script against a throwaway RustFS that boots as the fixture does (root pair from files): a
# policy the store refuses fails the run and leaves the stored one (XC-163).
rustfs-provisioning: ## Store IAM vs a REAL RustFS (a refused policy fails the hook; a reclaim session ends one record and nothing else; a writer's session is refused a final manifest)
	$(DAGGER) call rustfs-provisioning

# The dataops loop: authorization + provenance AUTHORSHIP + derivation lineage the catalog records, with real Dex tokens
# and not one hand-written tuple.
#
# `dagger call governance-chain --demo` runs the narrated walkthrough against the SAME stack, because a
# demo that stands up its own is how a demo drifts from what the tests prove.
governance-chain: ## Governance e2e — authz + provenance authorship + lineage (add --demo for the walkthrough)
	$(DAGGER) call governance-chain

# The NATS permission table (`nats.auth.users`) on a real broker: the chart's nats-server in operator mode
# with test-only keys, every bus client driven as its own user and refused on every subject it does not
# own ([[XC-078]]); each service's own connection publishing, pulling its durable consumer and following its topic,
# and the stream Job's declare and retire phases run with their rendered scripts ([[XC-199]]); on the same rig,
# maintenance's worker shares the work queue the stream Job declares, a killed replica's task goes to another, and its
# commit lane settles each announcement ([[LH-494]]). `dagger call nats-auth --values=<file>` reads the table from
# another values file, e.g. a copy with one allowance deleted.
nats-auth: ## NATS auth e2e — each bus client admitted only to its own subjects, each lane on its own connection (operator-mode broker)
	$(DAGGER) call nats-auth

release-handoff: ## A release signs only the images its scan returned, and a chart installs only as its verified digest
	$(DAGGER) call release-handoff

# ---- local k3s ------------------------------------------------------------
# An image that is not in $(K3S_IMAGES) is never built by `make k3s-build` and never
# side-loaded by `make k3s-import`, so a hand-built image lands outside CONTAINERD and k3s answers
# ErrImagePull. Measured 2026-08-06: a Dagger build succeeded (exit 0), `kubectl set image` ->
# ErrImagePull, rolled back.
# The invoking user's own copy of the k3s admin kubeconfig, owner-only, which `make k3s-install` writes.
KUBECONFIG ?= $(HOME)/.kube/k3s.yaml
# Routed through scripts/helm.sh, NOT bare `helm`: it names the kubeconfig and refuses a call whose declared
# context is not the one kubectl resolves, since `upgrade --install` against the wrong cluster installs there
# WITHOUT erroring. Read-only subcommands pass straight through.
# The release's namespace, stated rather than inherited from the kubeconfig context ([[XC-152]]): the fixtures it reads
# by name (rask-rustfs, rask-dex, rask-openbao, rask-nats) install into `default` (each fixture.env), so the
# release must share it. Helm reads HELM_NAMESPACE; kubectl takes the flag, and a later `-n`/`-A` in a recipe wins.
RELEASE_NAMESPACE ?= default
# The context the k3s kubeconfig names (`default`). Every helm call and every fixture install a target makes DECLARES it,
# so scripts/helm.sh and scripts/fixtures.sh refuse a KUBECONFIG inherited from the shell that resolves another cluster,
# rather than installing there. Another estate is reached by naming both: `make k3s-up KUBECONFIG=<file> K3S_CONTEXT=<ctx>`.
K3S_CONTEXT ?= default
HELM ?= KUBECONFIG=$(KUBECONFIG) RASK_EXPECT_CONTEXT=$(K3S_CONTEXT) HELM_NAMESPACE=$(RELEASE_NAMESPACE) ./scripts/helm.sh
FIXTURES_SH ?= KUBECONFIG=$(KUBECONFIG) RASK_EXPECT_CONTEXT=$(K3S_CONTEXT) ./scripts/fixtures.sh
KUBECTL ?= KUBECONFIG=$(KUBECONFIG) kubectl --namespace $(RELEASE_NAMESPACE)
# lance-rest-catalog is the ONE lakehouse image (catalog + maintenance — chart `image.catalog`);
# the default render runs its containers from it, so the
# build/import set must carry it or kind/k3s deploys ImagePullBackOff on every lakehouse pod. web-console is the
# console's static-file image (chart `image.console`, from .docker/frontend.dockerfile), which the release waits on too.
# The object store fixture runs the upstream RustFS image by digest, which the node pulls; nothing here builds it.
K3S_IMAGES = web-console lance-rest-catalog
# lance-operator is the operator's image (operator/charts/rask-operator, ADR 0235): its own release, which k3s-up does
# not install, so it is built and side-loaded here and pinned by no k3s-up value.
K3S_BUILT = $(K3S_IMAGES) lance-operator
# Where k3s-build leaves each image as an OCI tarball and k3s-import reads it: no docker daemon on either side.
K3S_IMAGE_DIR ?= build/k3s-images

# Subchart repos (Chart.yaml dependencies). An OCI dependency would need no repo add.
K3S_DEP_REPOS = openfga=https://openfga.github.io/helm-charts

k3s-install: ## One-time host bootstrap: k3s + helm only (everything else is the chart; sudo)
	./scripts/k3s-install.sh

k3s-deps: ## Add subchart repos + vendor chart dependencies into chart/charts/, and each local fixture chart's
	@for r in $(K3S_DEP_REPOS); do n=$${r%%=*}; u=$${r#*=}; helm repo add $$n $$u >/dev/null 2>&1 || true; done
	@helm repo update >/dev/null
	@# Every charts/ directory is gitignored and generated. `helm dependency build` adds the archives Chart.lock names
	@# but never removes others, and helm renders every archive it finds there: a subchart left from an older
	@# Chart.yaml (nvidia-device-plugin, measured 2026-10-12 on a second machine) fails `helm template` after a pull.
	rm -f chart/charts/*.tgz deploy/fixtures/*/chart/charts/*.tgz
	helm dependency build ./chart
	./scripts/fixtures.sh --vendor

k3s-build: ## Build the lakehouse, console and operator images as OCI tarballs in K3S_IMAGE_DIR (via Dagger, no docker)
	@# Each dockerfile stem differs from its image name (frontend -> web-console, rest-catalog ->
	@# lance-rest-catalog, operator -> lance-operator), so each is one line.
	bash scripts/dagger-image.sh --name frontend --out $(K3S_IMAGE_DIR)/web-console.tar
	bash scripts/dagger-image.sh --name rest-catalog --out $(K3S_IMAGE_DIR)/lance-rest-catalog.tar
	bash scripts/dagger-image.sh --name operator --out $(K3S_IMAGE_DIR)/lance-operator.tar

k3s-import: ## Side-load the k3s-build tarballs into k3s containerd as <image>:dev (sudo, no docker)
	@for s in $(K3S_BUILT); do \
	  echo ">> importing $$s:dev"; \
	  sudo k3s ctr -n k8s.io images import --digests --index-name docker.io/library/$$s:dev $(K3S_IMAGE_DIR)/$$s.tar || exit 1; \
	done

# The LOCAL dev identity values. auth.enabled is ON in the chart's own defaults (a security default must
# fail closed), and the chart REFUSES to render it without an issuer, so the local loop supplies the dev
# Dex's here. It is not a secret. Override it from the environment for a differently-addressed dev cluster; the
# console's sign-in callbacks are the dex fixture's `console` value.
DEV_ISSUER          ?= http://localhost:8080/dex
# The store address the catalog vends (LH-489): the rustfs fixture's node port on the node's own address, which a pod
# and this host both reach, where `rask-rustfs:9000` resolves only in the cluster.
DEV_NODE_IP         ?= $(shell $(KUBECTL) get nodes -o jsonpath='{.items[0].status.addresses[?(@.type=="InternalIP")].address}' 2>/dev/null)
DEV_STORE_NODE_PORT := $(shell sed -n 's/^nodePort: *//p' deploy/fixtures/rustfs/chart/values.yaml)
DEV_VENDED_ENDPOINT ?= http://$(DEV_NODE_IP):$(DEV_STORE_NODE_PORT)

# The prerequisites a dev estate gets from deploy/fixtures, each its own release, installed before rask's
# (NOT FOR PRODUCTION; deploy/fixtures/README.md). ESO comes first; the NATS bus every service dials follows. Postgres is the
# stock server OpenFGA keeps its store in, which starts once rask is installed (its password is rask's). Dex is the dev OIDC issuer,
# given the issuer rask is given; rustfs and openbao are the dev object and secret stores, which start once
# rask is installed: the object store's root credential and the secret store's seed scripts are rask's; observability is
# the OTLP gateway every service exports to (its Collector), the store, dashboards and alerting.
FIXTURES ?= external-secrets nats postgres dex rustfs openbao observability

# The dev estate's bus enforces what a platform's does: operator mode, TLS on the client port and the stand-in signer
# (deploy/fixtures/nats, `nats.auth.server`), which deploy/values-local.yaml's `nats.url` and `nats.ca` name. The dev
# object store publishes its events there over the same CA.
DEV_BUS_CA := rask-nats-ca

# VALUES FROM OUTSIDE THIS REPOSITORY ([[XC-220]]). What a lakehouse install must carry for something that is not the
# lakehouse (a sign-in client at the dev issuer, a bus user, a store reader, a declared grant) is written where that
# thing lives and named here, so the estate is still composed from git alone and every `make k3s-up` carries it again.
# Each is a list of values files, absolute or relative to this directory, empty by default, appended after rask's own:
# K3S_EXTRA_VALUES for the rask release, K3S_DEX_EXTRA_VALUES for the Dex fixture, K3S_OPENBAO_EXTRA_VALUES for the
# secret store fixture (a client's `clients` entry, XC-230) and K3S_OPERATOR_EXTRA_VALUES for the operator's release (a
# client's namespace in `watchNamespaces`, with the ids it may declare, ADR 0235). Four lists, because the charts take different keys and the rask
# chart refuses a top-level key it does not declare. A value k3s-up derives and passes
# with `--set` (the issuer, the vended endpoint, the estate admin, the registry) wins over any file, these included.
K3S_EXTRA_VALUES ?=
K3S_DEX_EXTRA_VALUES ?=
K3S_OPENBAO_EXTRA_VALUES ?=
K3S_OPERATOR_EXTRA_VALUES ?=
# A client's file for the secret store fixture declares only `clients`: the fixture's other keys (its bounds for clients,
# the ConfigMaps whose scripts its seed runs with the store's administrator token) are the lakehouse's, and a chart
# cannot tell which values file set a key, so the file is refused here, where it enters.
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

# THE RELEASE'S VALUES ARE COMPOSED FROM GIT, NEVER READ BACK FROM THE RELEASE ([[XC-194]]). Each upgrade resets to the
# chart's defaults and supplies exactly these: the estate's overlay, where its images come from, the image tags the pins
# file names, and three values derived here. A value that exists only in the live release is dropped by the next
# `make k3s-up`, so the estate is what git declares, and `make k3s-values` prints the composition that
# `helm get values rask -o json` must equal after it.
#
# K3S_REGISTRY is the registry k3s pulls first-party images from: the dev registry `make dev-registry` points k3s at.
# Set it empty for side-loaded images (`make k3s-build k3s-import`, the `dev` tag, `image.localImages`).
K3S_REGISTRY ?= localhost:5000
# The image tags the development estate runs: set for each build by `make k3s-pins TAGS=`, committed, and read only
# from here, so the estate's images are what git declares ([[XC-164]]). The
# tags name builds in K3S_REGISTRY, so an estate on another host pins its own builds there. Pulling from a registry needs
# it, and K3S_PINS_CHECK refuses a file that pins no tag for an image the release renders, which would otherwise fall
# back to the chart's `dev` and wait out `--wait` in ImagePullBackOff; side-loaded images run at `dev` when it is absent.
K3S_PINS = deploy/values-live-pins.yaml
K3S_PINS_ARG = $(if $(K3S_REGISTRY),-f $(K3S_PINS),$(if $(wildcard $(K3S_PINS)),-f $(K3S_PINS)))
K3S_PINS_CHECK = $(if $(K3S_REGISTRY),for s in $(K3S_IMAGES); do grep -q "^    $$s: " $(K3S_PINS) 2>/dev/null || { echo "!! $(K3S_PINS) pins no tag for $$s: the release would pull $(K3S_REGISTRY)/$$s:dev. Name the build with make k3s-pins TAGS=\"$$s=<tag>\" (or K3S_REGISTRY= for side-loaded images)" >&2; exit 1; }; done,:)
# The estate admin is the Dex fixture's alice, whose principal is derived from the fixture's own values as the live
# lanes derive theirs (scripts/stack_values.sh). The catalog's declaration grants it `admin` on estate:rask; without it
# nobody can mint a project. Expanded once, and only by a target that composes the values.
DEV_ADMIN_EMAIL ?= alice@example.com
DEV_ADMIN = $(eval DEV_ADMIN := $(shell uv run --no-project --with pyyaml python scripts/dex_principal.py $(DEV_ADMIN_EMAIL)))$(DEV_ADMIN)
K3S_VALUES = --reset-values \
  -f deploy/values-local.yaml \
  -f deploy/values-e2e-suites.yaml \
  $(if $(K3S_REGISTRY),--set-string image.repository=$(K3S_REGISTRY),--set image.localImages=true) \
  $(K3S_PINS_ARG) \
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
	@$(MAKE) --no-print-directory k3s-images-check
	@echo "API → http://<node-ip>/api/catalog/v1/… and /api/catalog/management/v1/commit-events   (host-less routes on Traefik's Gateway; over VS Code/ssh -L forward port 80 → http://localhost:<port>/)"

# The operator's two releases (ADR 0235), each its own, from git's values only (--reset-values): its resource definitions
# first, which the chart's own release never renders, then the operator, in the lakehouse's namespace. k3s-up grants its
# ServiceAccount the estate role through deploy/values-local.yaml's `operator`.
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

# THE RECOVERY VERBS GO THROUGH THE SEAM ([[XC-055]]): scripts/helm.sh refuses a kubeconfig the caller did not name, and
# the default one on a developer's machine can be another cluster that answers.
helm-history: ## The release's last MAX=10 revisions through the helm seam; DESCRIPTION names what each deployed
	$(HELM) history rask --max $(or $(MAX),10)

helm-rollback: ## Roll the release back to REV=<revision> through the helm seam (a killed upgrade leaves it pending-upgrade until this runs)
	@test -n "$(REV)" || { echo "!! make helm-rollback REV=<revision>   (make helm-history lists them)" >&2; exit 1; }
	$(HELM) rollback rask $(REV) --wait

k3s-values: k3s-values-check ## Print the values `make k3s-up` supplies, as `helm get values rask -o json` reads them (a server dry run: writes nothing)
	@$(K3S_PINS_CHECK)
	@$(HELM) upgrade --install rask ./chart --dry-run=server -o json $(K3S_VALUES) | jq -S .config

# A converge that exits 0 is not the deploy it was asked for (docs/agents/lessons.md): k3s-up ends by reading back each
# live pod's first-party images against the pins it applied. With no pins file applied (side-loaded, none in the tree)
# there is nothing pinned to compare.
k3s-images-check: ## Read back every live pod of the release: each first-party image is the one deploy/values-live-pins.yaml pins
	@$(if $(K3S_PINS_ARG),$(KUBECTL) get pods -l app.kubernetes.io/instance=rask -o json | uv run python scripts/k3s_pods_run_the_pinned_images.py $(K3S_PINS),echo "no pins file applied: no image to read back")

k3s-stem-check: ## Refuse an upgrade while any image stem runs more than one tag ([[LH-169]])
	@# A PREREQUISITE OF k3s-up, not a courtesy target. The chart carries ONE tag per image stem and ten
	@# workloads share `lance-rest-catalog`, so a `kubectl set image` on part of a stem leaves the release
	@# pinning the other half — and the next `helm upgrade`, even one with byte-identical values, silently
	@# reverts whatever was rolled forward. Measured 2026-09-16: six on main-3803cc1d against four on
	@# main-9e5ff5b3, while the image carrying the fixes was deployed nowhere.
	@#
	@# The detection already existed inside `k3s-pins.sh` and was reachable only by asking for a pin file.
	@# Same script, `--check-only`: one implementation, and it now stands in FRONT of the destructive
	@# operation instead of beside it.
	@KUBECONFIG=$(KUBECONFIG) RELEASE_NAMESPACE=$(RELEASE_NAMESPACE) ./scripts/k3s-pins.sh --check-only

k3s-pins: ## Set TAGS="<stem>=<tag> ..." in the committed deploy/values-live-pins.yaml (#135), the images the estate runs
	@# KUBECTL is deliberately NOT passed through. `KUBECTL ?= KUBECONFIG=$(KUBECONFIG) kubectl` is a
	@# multi-word string carrying its own env assignment, so `KUBECTL=$(KUBECTL) ./script` made the shell
	@# read `KUBECTL=KUBECONFIG=...` as an assignment and then run `kubectl ./scripts/k3s-pins.sh` —
	@# `error: unknown command "./scripts/k3s-pins.sh" for "kubectl"`. The script quotes `"$$KUBECTL"`,
	@# so passing it correctly would fail too: it would exec a binary literally named
	@# `KUBECONFIG=... kubectl`. KUBECONFIG is already in the environment; the script's own `kubectl`
	@# default is the right one.
	@# TAGS="<stem>=<tag> ..." sets those stems' tags in the file and reads no cluster: how a new build reaches the release.
	@KUBECONFIG=$(KUBECONFIG) RELEASE_NAMESPACE=$(RELEASE_NAMESPACE) ./scripts/k3s-pins.sh $(foreach t,$(TAGS),--tag $(t)) $(K3S_PINS)
	@echo ">> now: make k3s-up"

# Make expands a recipe's lines before running the first, so `$(wildcard)` would look for the pins file before this
# recipe writes it: the converge names it unconditionally.
k3s-converge: K3S_PINS_ARG = -f $(K3S_PINS)
k3s-converge: k3s-values-check ## Roll a WHOLE image stem to one tag and upgrade (the resolution k3s-stem-check names). STEM=lance-rest-catalog TAG=main-<sha>
	@# THE DOCUMENTED FIX FOR A SPLIT STEM, made runnable. `k3s-stem-check` refuses `k3s-up` while one
	@# stem runs several tags and tells the operator to "rebuild one image from a commit carrying every
	@# change, roll the whole stem, re-run" — but the rolling half had no command, so it was done by
	@# hand with `kubectl set image` per deployment. That is the SECOND WRITER the chart's own comments
	@# warn about: a partial roll leaves the release pinning the other half, and the next `helm upgrade`
	@# silently reverts it.
	@#
	@# One helm upgrade instead, which converges every workload on the stem in a single transaction and
	@# leaves the release agreeing with the cluster. It deliberately does NOT depend on k3s-stem-check:
	@# this target is what RESOLVES the split the check refuses to proceed through. The tag is written into the pins
	@# file first and the values are k3s-up's, so the next `make k3s-up` deploys the same tag.
	@test -n "$(TAG)" || { echo "!! TAG is required, e.g. make k3s-converge TAG=main-$$(git rev-parse --short=8 HEAD)"; exit 2; }
	@./scripts/k3s-pins.sh --tag $(or $(STEM),lance-rest-catalog)=$(TAG) $(K3S_PINS)
	@$(K3S_PINS_CHECK)
	$(HELM) upgrade --install rask ./chart --wait --wait-for-jobs --timeout 20m --take-ownership $(K3S_VALUES)
	@# SINGLE QUOTES around the suggested command, never backticks: a backtick inside an echo is
	@# COMMAND SUBSTITUTION, so `>> ... `make k3s-up` ...` RAN a full k3s-up as a side effect of
	@# printing advice. Observed 2026-09-22 in this target's own output — "every stem converged —
	@# make[1]: Entering directory" — after which the stem check printed twice because k3s-up ran its
	@# own. Harmless only because k3s-up is idempotent.
	@# EVIDENCE, NOT A GATE — and the difference decides the exit code. The upgrade above already
	@# happened; `--check-only` reads EVERY stem, so an unrelated one being split would fail this
	@# target after a deploy that succeeded, which reads as "the deploy failed". It reports instead,
	@# and says what is still true so the operator's next move is obvious.
	@if KUBECONFIG=$(KUBECONFIG) ./scripts/k3s-pins.sh --check-only; then \
	  echo ">> every stem converged — 'make k3s-up' will now pass its own check"; \
	else \
	  echo ">> this deploy SUCCEEDED, but another stem is still split (named above)."; \
	  echo ">> 'make k3s-up' will keep refusing until that one is converged too — same fix, different TAG/STEM."; \
	fi

k9s: bootstrap ## Browse the k3s cluster in k9s (the chart's NOTES.txt points here)
	@KUBECONFIG=$(KUBECONFIG) $(LOCALBIN)/k9s

k3s-down: ## Uninstall the rask release (keep PVCs)
	$(HELM) uninstall rask --ignore-not-found --wait

k3s-purge: k3s-down ## Uninstall + delete PVCs (clean slate)
	$(KUBECTL) delete pvc -A -l app.kubernetes.io/instance=rask --ignore-not-found || true
	# Stale PVCs left in an old per-component `nats` namespace (NATS runs in the release namespace) that the
	# label-scoped delete above misses.
	-$(KUBECTL) delete pvc -n nats --all --ignore-not-found

# ---- kind (throwaway CI-shaped cluster; k3s above is the long-lived local deploy) ----
# Same chart, same :dev image set, same release name (rask) as k3s — but on a disposable
# kind cluster, which is what the CI live-proof job (e2e-stack) boots. `make e2e-ci` (scripts/e2e_stack.sh) is the one
# path onto it: it builds the image set as Dagger tarballs, loads them with `kind load image-archive` and installs the
# fixtures and the chart with the values the lane renders; `kind-up` and `kind-down` only create and delete the cluster.
# Toolchain is pinned into .localbin by `make bootstrap` (kind/kubectl/fga; helm from PATH), which needs no container
# runtime. This lane alone needs one, the runtime kind starts its nodes on, which its CI runner provides; on a host without
# one the lane stops at its first step, `kind create cluster`.
.PHONY: bootstrap kind-up kind-down e2e-ci e2e-release e2e-isolation e2e-container-deletes e2e-fga-model

LOCALBIN     := $(CURDIR)/.localbin
KIND         := $(LOCALBIN)/kind
KIND_CLUSTER := rask
# OS/arch detection so bootstrap works on Linux/macOS, x86_64/arm64. sed/tr, NOT a shell
# `case`: a `)` inside $(shell …) prematurely closes make's paren-match.
HOST_OS   := $(shell uname -s | tr '[:upper:]' '[:lower:]')
HOST_ARCH := $(shell uname -m | sed -e 's/x86_64/amd64/' -e 's/aarch64/arm64/')
KIND_V    := v0.25.0
KUBECTL_V := v1.31.3
FGA_V     := 0.6.4
K9S_V     := v0.32.7
HELM_DOCS_V := 1.14.2
# helm-values-schema-json's standalone `schema` binary: chart/values.schema.json from values.yaml (scripts/chart_docs.sh).
HELM_SCHEMA_V := 2.6.0
# Every download is held to its digest in scripts/toolchain.sha256 before it is written or unpacked.
FETCH := bash scripts/fetch_pinned.sh
# helm-docs names its assets Linux/Darwin and x86_64/arm64.
HELM_DOCS_ARCH := $(shell uname -m | sed -e 's/aarch64/arm64/')
# k9s tags its assets Linux/Darwin (capitalised), unlike everything else above.
K9S_OS    := $(shell uname -s)

# A TOOL IS FETCHED AGAIN WHEN ITS PIN CHANGES ([[XC-063]]). Each install leaves `.<tool>-<version>` beside the binary,
# and a binary whose stamp is not the pinned version's is replaced, so a checkout that moved a pin does not go on running
# the version an earlier bootstrap installed. A binary with no stamp is one of unknown version and is fetched once more.
pinned = { test -x $(LOCALBIN)/$(1) && test -e $(LOCALBIN)/.$(1)-$(2); }
stamp  = rm -f $(LOCALBIN)/.$(1)-* && touch $(LOCALBIN)/.$(1)-$(2)

bootstrap: ## Download kind/kubectl/fga/k9s/helm-docs/helm-schema into .localbin at their pinned versions (idempotent) — helm must be on PATH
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

# THE guarded live proof — identical to the CI `e2e-stack` job (both shell out
# to the same script, so "green in CI" and "green on my machine" cannot diverge). The
# scripts bring up their own governed kind stack, seed grants/buckets, run the suites, and
# (in CI) tear the cluster down.
e2e-live: ## Run the e2e suites against the DEPLOYED k3s release (discovers addresses + credentials from the cluster)
	@bash scripts/e2e_live.sh $(ARGS)

e2e-ci: bootstrap ## Governed kind stack + every tests/e2e-py module it can serve, then Phase 1's acceptance and its soak == CI e2e-stack
	CLUSTER=$(KIND_CLUSTER) RELEASE=rask bash scripts/e2e_stack.sh

# Phase 1's acceptance and its soak against a PUBLISHED release ([[XC-241]]): the same kind stack, installed from the
# release's three charts at VERSION, whose images the node pulls by the digests those charts pin. Nothing is built.
e2e-release: bootstrap ## Phase 1 on kind against a published release (VERSION=0.6.0 CHARTS=oci://<registry>/charts)
	@test -n "$(VERSION)" || { echo "  !! e2e-release needs VERSION=<release> and CHARTS=oci://<registry>/charts"; exit 2; }
	@test -n "$(CHARTS)" || { echo "  !! e2e-release needs VERSION=<release> and CHARTS=oci://<registry>/charts"; exit 2; }
	CLUSTER=$(KIND_CLUSTER) RELEASE=rask E2E_SESSIONS=phase1 PUBLISHED_VERSION=$(VERSION) PUBLISHED_CHARTS=$(CHARTS) bash scripts/e2e_stack.sh

# The tenant-isolation attack (#74's live half) against an already-deployed estate: the module makes its own two scratch
# tenants per run and removes them, so it needs only the catalog, Dex and the store's address. `e2e-ci` runs it too.
e2e-isolation: ## Cross-tenant credential attack vs a deployed vending-enabled stack (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-isolation needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3, or run: bash scripts/e2e_live.sh tests/e2e-py/test_credential_isolation_e2e.py"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-isolation needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3, or run: bash scripts/e2e_live.sh tests/e2e-py/test_credential_isolation_e2e.py"; exit 1; }
	@test -n "$(LANCE_E2E_S3)" || { echo "  !! e2e-isolation needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_S3, or run: bash scripts/e2e_live.sh tests/e2e-py/test_credential_isolation_e2e.py"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_S3=$(LANCE_E2E_S3) uv run pytest tests/e2e-py/test_credential_isolation_e2e.py -m e2e -v --require-live

# The CONTAINER tier's deletes ([[LH-028]]): table-level drop/protect/force/undrop were proven live and
# warehouse/project delete never were, which is exactly where `force` and cascade interact. Every
# container the suite destroys is one it created, and it never sends `purge_bucket` — the rule worth
# pinning is the refusal, and a customer's bucket is not recoverable.
#
# Prefer `bash scripts/e2e_live.sh <file>`, which discovers the whole environment from the running release and writes
# the credentials the suite reads.
e2e-fga-model: ## The DEPLOYED OpenFGA model matches this repo's — the third copy `fga-test` cannot see
	@# `make fga-test` diffs model.json against model.fga. The store is the third copy and was checked by
	@# nothing, which is how it fell NINE relations behind without a test going red — until a Helm hook
	@# CrashLooped writing a tuple naming one of them and wedged the release ([[LH-174]]). The write is now
	@# a chart hook; this is the other half, because a hook that writes and a check that the write LANDED
	@# are different assertions and only the second notices a hook that silently stopped running.
	@test -n "$(LANCE_E2E_FGA)" || { echo "  !! set LANCE_E2E_FGA (a deployed OpenFGA), or run: bash scripts/e2e_live.sh tests/e2e-py/test_the_deployed_model_is_the_one_the_code_reasons_about.py"; exit 1; }
	uv run pytest tests/e2e-py/test_the_deployed_model_is_the_one_the_code_reasons_about.py -m e2e -v --require-live

e2e-container-deletes: ## Warehouse/project delete, cascade and the gate-before-disclosure rule, vs a deployed release
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! set LANCE_E2E_CATALOG_URL and LANCE_E2E_CREDENTIALS (a directory holding the token file), or run: bash scripts/e2e_live.sh tests/e2e-py/test_the_container_tier_deletes_are_driven.py"; exit 1; }
	uv run pytest tests/e2e-py/test_the_container_tier_deletes_are_driven.py -m e2e -v --require-live

# ---- one target per e2e suite marker (audit H1) ------------------------------
# pyproject.toml declares twelve per-suite markers with the comment "used by the e2e make targets
# (e.g. `pytest -m media`)". NONE of them was selected by any target, script or CI job — measured:
# `grep -rnE '\-m ["']?(cas|compaction|…)' Makefile scripts .github .dagger` returned nothing. So
# eleven live suites ran in no lane at all, and the declarations read as if they drove something.
#
# Every marker has exactly one invocation site, and nothing offline checks it: a change that deletes a
# suite deletes its marker, its target and its `E2E_SUITES` entry with it.
#
# All of them need a live deployed stack (that is what `e2e` means here); they are runnable proofs,
# not a CI lane. `make e2e-ci` remains the governed-kind-stack entry point, and wiring the
# security-shaped ones (edge, cas) into CI is the follow-up — it needs an edit to
# `.github/workflows/ci.yml`, which a concurrent session is holding.
E2E_SUITES = byo-branch byo-erasure byo-pipeline cas chaos compaction edge load observability phase1 soak
.PHONY: $(addprefix e2e-,$(E2E_SUITES))   # declared HERE, not up with the other .PHONY: make
                                          # expands a rule's prerequisites AS IT READS the line,
                                          # so referencing E2E_SUITES before this assignment
                                          # expands to nothing and silently declares no target.

e2e-byo-branch:     ## LH-490 live proof: a branch the owner creates through CreateTableBranch takes a writer's stock append, delete and update through version/create on the table's vended credential, main is unchanged, a refused branch commit answers a typed error, and the store refuses the credential a final manifest and a ref (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX; `bash scripts/e2e_live.sh tests/e2e-py/test_a_stock_client_commits_on_a_branch.py` discovers them)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-byo-branch needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-byo-branch needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) uv run pytest tests/e2e-py -m byo_branch -v --require-live
e2e-byo-erasure:    ## LH-493 live proof: the erasure door records an obligation and commits nothing, a writer+maintainer job rewrites through version/create, a skipped compaction stays named, and the catalog releases what it verified (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX; `bash scripts/e2e_live.sh tests/e2e-py/test_an_erasure_is_rewritten_by_a_bring_your_own_job.py` discovers them)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-byo-erasure needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-byo-erasure needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) uv run pytest tests/e2e-py -m byo_erasure -v --require-live
e2e-byo-pipeline:   ## LH-478 live proof: a stock-client pipeline seeds bronze, derives silver with provenance, tags the version it vetted, and is followed on the catalog's commit feed (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX; `bash scripts/e2e_live.sh tests/e2e-py/test_a_bring_your_own_pipeline_runs_end_to_end.py` discovers them)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-byo-pipeline needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-byo-pipeline needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) uv run pytest tests/e2e-py -m byo_pipeline -v --require-live
e2e-cas:            ## Object-store + registry conditional-write (CAS) proofs (needs LANCE_E2E_S3_ENDPOINT and LANCE_E2E_CREDENTIALS, a directory holding the suites' store-token file)
	@test -n "$(LANCE_E2E_S3_ENDPOINT)" || { echo "  !! e2e-cas needs LANCE_E2E_S3_ENDPOINT, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_CREDENTIALS)" || { echo "  !! e2e-cas needs LANCE_E2E_S3_ENDPOINT, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_S3_ENDPOINT=$(LANCE_E2E_S3_ENDPOINT) LANCE_E2E_CREDENTIALS=$(LANCE_E2E_CREDENTIALS) uv run pytest tests/e2e-py -m cas -v --require-live
e2e-chaos:          ## Criterion 5's dependency-outage drills (XC-095): each takes one dependency of the release down, drives the doors while it is gone, restores it and holds the estate to criteria 1 and 4; they TAKE THE RELEASE'S DEPENDENCIES DOWN, so they run only with --chaos (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on its cluster; `bash scripts/e2e_live.sh -m phase1 --require-live --chaos` discovers them)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_S3)" || { echo "  !! e2e-chaos needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3, and kubectl on the release's cluster — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_S3=$(LANCE_E2E_S3) uv run pytest tests/e2e-py -m chaos -v --require-live --chaos
e2e-compaction:     ## Maintenance proof: a deployed commit's pass (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX and LANCE_E2E_CREDENTIALS; the in-process pass on real S3 runs on `make rustfs-provisioning`)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-compaction needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-compaction needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_CREDENTIALS)" || { echo "  !! e2e-compaction needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_CREDENTIALS=$(LANCE_E2E_CREDENTIALS) uv run pytest tests/e2e-py -m compaction -v --require-live
# THE ITERATION LOOP, and the measurement that made it a target. `tests/unit` + `tests/chart` + `tests/integration` is
# what every change runs before it is pushed, and it took 9m57s serially on a 64-core machine. Measured
# 2026-09-19 at `-n 16 --dist loadfile`: **1m17s, 4,947 passed, zero failures** — 7.7x, because the
# suite is a broad front with no hotspot (the slowest single test is 14.1s).
#
# `--dist loadfile` and not the default: three suites are parallel-unsafe at the FILE level (the
# `lance.audit` process-global logger, `configure_audit`'s level, the registry CAS markers), and
# keeping a file's tests on one worker is what makes them safe. [[XC-037]].
#
# `-n 16` rather than `auto`: `auto` takes all 64 cores and the run is IO-bound long before that —
# measured, 16 workers already reach the wall-clock floor while leaving the machine usable.
check-fast: $(OPENFGA_BIN) $(POSTGRES_STAMP) $(OPENBAO_BIN) ## The pre-push suite in parallel — 1m17s against 9m57s serial
	uv run pytest tests/unit tests/chart tests/integration -q -n 16 --dist loadfile

# REQUIRES its targets, rather than skipping into a green: every test in this suite skips without
# RASK_E2E_EDGE_URL, the other-audience cases without LANCE_E2E_DEX, and a live drive with no live target is a failed
# invocation, not a pass.
e2e-edge:           ## Each /api prefix reaches its service through the cluster Gateway and is refused there anonymously or for another audience, and the catalog keeps an idle connection open past the Gateway's idle timeout (needs RASK_E2E_EDGE_URL, LANCE_E2E_DEX, LANCE_E2E_CATALOG_URL)
	@test -n "$(RASK_E2E_EDGE_URL)" || { echo "set RASK_E2E_EDGE_URL, e.g. make e2e-edge RASK_E2E_EDGE_URL=http://10.16.51.55 LANCE_E2E_DEX=http://localhost:8080/dex"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "set LANCE_E2E_DEX, the Dex the estate's issuer names, e.g. http://localhost:8080/dex"; exit 1; }
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "set LANCE_E2E_CATALOG_URL, the catalog's Service address, e.g. http://<cluster ip>:2333"; exit 1; }
	RASK_E2E_EDGE_URL=$(RASK_E2E_EDGE_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) uv run pytest tests/e2e-py -m edge -v --require-live
e2e-load:           ## The lakehouse under a mixed load of stock clients through the Gateway (XC-244): each leg drives for RASK_LOAD_SECONDS (600) with RASK_LOAD_WORKERS (16), at 1 then 2 catalog replicas, SCALING THE LIVE CATALOG and putting it back; the numbers go to RASK_LOAD_REPORT when set (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL and kubectl on the release's cluster; `bash scripts/e2e_live.sh -m load --require-live --load` discovers them)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(RASK_E2E_EDGE_URL)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_GREPTIME_URL)" || { echo "  !! e2e-load needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, RASK_E2E_EDGE_URL, LANCE_E2E_GREPTIME_URL — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) RASK_E2E_EDGE_URL=$(RASK_E2E_EDGE_URL) LANCE_E2E_GREPTIME_URL=$(LANCE_E2E_GREPTIME_URL) uv run pytest tests/e2e-py -m load -v -s --require-live --load
e2e-observability:  ## OTLP → GreptimeDB observability proof (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_GREPTIME_URL)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-observability needs LANCE_E2E_CATALOG_URL, LANCE_E2E_GREPTIME_URL — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_GREPTIME_URL)" || { echo "  !! e2e-observability needs LANCE_E2E_CATALOG_URL, LANCE_E2E_GREPTIME_URL — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_GREPTIME_URL=$(LANCE_E2E_GREPTIME_URL) uv run pytest tests/e2e-py -m observability -v --require-live
e2e-phase1:         ## Phase 1's acceptance (XC-090): one drive of the bring-your-own scenario, its own claims, and each criterion module read off it; criterion 1, provenance, is XC-091, criterion 2, the catalog, is XC-092, criterion 4, events, is XC-094, and criterion 5's drills (XC-095) run only with --chaos (needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, and LANCE_E2E_CREDENTIALS, a directory holding the service-token file; `bash scripts/e2e_live.sh -m phase1 --require-live` discovers them, and with `--chaos --keep-drive PATH` runs the drills and keeps the drive for `make e2e-soak`)
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_CREDENTIALS)" || { echo "  !! e2e-phase1 needs LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_CREDENTIALS — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_CREDENTIALS=$(LANCE_E2E_CREDENTIALS) uv run pytest tests/e2e-py -m phase1 -v --require-live
e2e-soak:           ## Phase 1's soak (XC-090): five minutes after an acceptance run kept its drive (`--keep-drive PATH`), the estate still reads it as the criteria did; removes the kept tenant once it passes (needs SOAK, the kept drive's PATH, and LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3 with its key pair; `bash scripts/e2e_live.sh -m soak --require-live --soak PATH` discovers them)
	@test -n "$(SOAK)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3 — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_CATALOG_URL)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3 — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_DEX)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3 — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_NATS_URL)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3 — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	@test -n "$(LANCE_E2E_S3)" || { echo "  !! e2e-soak needs SOAK, LANCE_E2E_CATALOG_URL, LANCE_E2E_DEX, LANCE_E2E_NATS_URL, LANCE_E2E_S3 — a live drive with no live target is a failed invocation, not a pass"; exit 1; }
	LANCE_E2E_CATALOG_URL=$(LANCE_E2E_CATALOG_URL) LANCE_E2E_DEX=$(LANCE_E2E_DEX) LANCE_E2E_NATS_URL=$(LANCE_E2E_NATS_URL) LANCE_E2E_S3=$(LANCE_E2E_S3) uv run pytest tests/e2e-py -m soak -v --require-live --soak $(SOAK)

# ---- the local image path (registry + Dagger engine) ------------------------
# `make dev-registry` once per host (a local registry on :5000, and k3s pointed at it), and
# `make dagger-engine` once (an engine that may push to a plain-HTTP registry). Every
# `dagger call image ... publish` goes through both. Iterate the console with `make dev` (local Vite HMR); backend
# changes rebuild and `make k3s-up`.
dagger-engine: ## One-time: a Dagger engine that can push to the plain-HTTP dev registry
	@bash scripts/dagger-engine.sh

# ---- reclaiming the dev loop's disk -----------------------------------------
# Both of these grow WITHOUT BOUND if nobody looks, and they grew to ~1.2 TB before anyone did:
#   * the Dagger engine cache — its default GC ceiling is proportional to the disk (5.67 TB on a 7.4 TB
#     volume), so it never collected. `make dagger-engine` now writes an explicit 60 GB cap; this target
#     is the manual sweep.
#     old ones (measured: 113 tags of one web image, 83.9 GB).
# Both are safe: every artefact is reproducible with `dagger call image ... publish`, and k3s
# holds running images in its own containerd cache.
registry-gc: ## Drop all but the newest tags in the dev registry, then sweep blobs
	@bash scripts/registry-gc.sh

dagger-gc: ## Prune the Dagger engine's build cache to its configured ceiling
	@$(DAGGER) core engine local-cache prune

dev-gc: registry-gc dagger-gc ## Reclaim both the registry and the Dagger cache
	@df -h / | tail -1 | awk '{print ">> disk: "$$4" free, "$$5" used"}'

dev-registry: ## One-time: local image registry + point k3s at it (sudo; restarts k3s)
	bash scripts/k3s-registry.sh
