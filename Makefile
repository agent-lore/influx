.PHONY: install fmt lint typecheck test coverage check diagrams metrics-history metrics-diff docker-build \
	docker-up-dev docker-up-prod docker-down-dev docker-down-prod

install:
	uv sync

fmt:
	uv run ruff format src/ tests/ scripts/ evals/

lint:
	uv run ruff check src/ tests/ scripts/ evals/
	uv run ruff format --check src/ tests/ scripts/ evals/

typecheck:
	uv run pyright

test:
	uv run pytest

# The tests under coverage, kept per function in .guardrail/coverage.json
# (git-ignored): evidence for whoever refactors a function next, never a gate.
# CI runs this in place of `make test` and attaches the result to each mainline
# commit as a git note, which the guardrail hub reads.
coverage:
	uv run pytest --cov=influx --cov-branch --cov-report=json:.guardrail/coverage-report.json
	uv run python scripts/coverage_evidence.py normalize .guardrail/coverage-report.json --tests "pytest (all of tests/)"

check: lint typecheck test

# Regenerate the architecture docs and per-component pages under
# docs/generated/, and the metrics snapshot under .guardrail/ (git-ignored, never
# committed). Run after changing code/models and commit docs/generated/; CI
# fails if the committed artifacts drift from the code (.github/workflows/ci.yml).
diagrams:
	uv run pytest tests/guardrail/ -q

# Print the architecture-metrics trend, measured over the newest LIMIT mainline
# commits (default 50; 0 = all) and cached under .guardrail/history/.
# FORMAT=csv|mermaid (default csv).
metrics-history:
	uv run python scripts/metrics_history.py --format $(or $(FORMAT),csv) --limit $(or $(LIMIT),50)

# Measure BASE (default origin/main) and the working tree with the same
# analyzer and show the delta. CHECK=1 enforces the [review] policy exactly as
# PR CI does. A base that cannot be measured compares as empty.
# `set -e` + `trap` so the recipe exits with metrics_diff.py's status, not rm's.
metrics-diff:
	@set -e; base=$$(mktemp); head=$$(mktemp); trap 'rm -f "$$base" "$$head"' EXIT; \
	uv run python scripts/measure.py --rev $(or $(BASE),origin/main) --out "$$base" || echo '{}' > "$$base"; \
	uv run python scripts/measure.py --out "$$head"; \
	uv run python scripts/metrics_diff.py "$$base" "$$head" $(if $(CHECK),--check)

docker-build:
	docker build -t influx:dev -f docker/Dockerfile .

docker-up-dev:
	./docker/run.sh dev up

docker-up-prod:
	./docker/run.sh prod up

docker-down-dev:
	./docker/run.sh dev down

docker-down-prod:
	./docker/run.sh prod down
