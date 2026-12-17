# GNU Make. Poetry manages the reproducible development environment.
POETRY ?= poetry
RUN ?= $(POETRY) run
PY ?= $(RUN) python
.PHONY: init install smoke test lint format quality contracts bench build publish serve secrets
init: install
	$(PY) -m pytest -o addopts= -q tests/conformance/l1

install:
	$(POETRY) check --lock
	$(POETRY) install -E dev -E pii -E safety -E pdf

smoke:
	$(PY) tools/demo_engine.py

test:
	$(PY) -m pytest --cov-fail-under=80

lint:
	$(RUN) ruff check src tests
	$(RUN) ruff format --check src tests
	$(PY) -m mypy --strict src
	$(RUN) lint-imports

format:
	$(RUN) ruff format src tests

contracts:
	$(PY) tools/quality_12.py
	$(PY) tools/quality_12.py --http

quality: lint contracts test

bench:
	$(PY) tools/benchmark_500.py --synthetic

serve:
	$(PY) tools/management_service.py $(ARGS)

secrets:
	gitleaks detect --source . --no-git --redact

build:
	$(POETRY) build

publish:
	$(POETRY) publish --build
