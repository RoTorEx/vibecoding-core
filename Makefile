UV ?= uv

.PHONY: install check lint fmt test
install:
	$(UV) sync --frozen
check: lint test
	$(UV) run --frozen mypy src
	$(UV) run --frozen vibecoding-core --help >/dev/null
lint:
	$(UV) run --frozen ruff check src tests scripts
	$(UV) run --frozen ruff format --check src tests scripts
test:
	$(UV) run --frozen pytest -q
fmt:
	$(UV) run --frozen ruff check --fix src tests scripts
	$(UV) run --frozen ruff format src tests scripts

.PHONY: release release-push
release:
	$(UV) run --frozen python scripts/release.py
release-push:
	$(UV) run --frozen python scripts/release.py --push
