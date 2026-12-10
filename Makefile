.PHONY: build check test js-check smoke up down logs deploy

IMAGE := king-of-meal-prep:local
PYTHON ?= python3

# The tests and the smoke test need Python 3.15 or newer (on a Mac, python3
# may still be 3.9): stop with a clear message rather than fail obscurely.
REQUIRE_PYTHON = $(PYTHON) -c 'import sys; sys.exit(sys.version_info < (3, 15))' 2>/dev/null \
	|| { echo "make: '$(PYTHON)' is not Python 3.15 or newer ($$($(PYTHON) --version 2>/dev/null || echo not found)); run again with PYTHON=python3.15" >&2; exit 1; }

build:
	docker build -t $(IMAGE) .

# Every test module fences its own database (tests/_db_guard.py); as a
# second line of defence, point the five locations it guards at a fresh
# directory under Python's temporary directory (where the guard requires
# them) before discovery, so even an unguarded first module never reaches
# ./runtime. The directory goes away afterwards; the exit status is kept.
# The setup and the test command share one shell (the exports and the trap
# must reach it), so the command is echoed by hand instead of by make.
test:
	@$(REQUIRE_PYTHON)
	@tmp=$$(mktemp -d "$$($(PYTHON) -c 'import tempfile; print(tempfile.gettempdir())')/king-test.XXXXXX") || exit 1; \
	trap 'rm -rf "$$tmp"' EXIT; trap 'exit 130' INT; trap 'exit 143' TERM; \
	DB_PATH="$$tmp/data.db"; DB_BACKUP_DIR="$$tmp/backups"; APP_ENV_PATH="$$tmp/app.env"; \
	NUTRITION_DB="$$tmp/nutrition.db"; ENV_MARKER_PATH="$$tmp/.env-changed"; \
	export DB_PATH DB_BACKUP_DIR APP_ENV_PATH NUTRITION_DB ENV_MARKER_PATH; \
	echo '$(PYTHON) -m unittest discover -s tests -v'; \
	$(PYTHON) -m unittest discover -s tests -v

js-check:
	@find static/js -type f -name '*.js' ! -path '*/vendor/*' -print0 | xargs -0 -r -n1 node --check

smoke:
	@$(REQUIRE_PYTHON)
	$(PYTHON) scripts/smoke-api.py

check: test js-check smoke

up:
	docker compose up -d app

down:
	docker compose down

logs:
	docker compose logs -f --tail=200 app

# Production deployment includes a stopped SQLite backup, a ZFS snapshot,
# detached build throttling, and post-deploy verification. Keep it runbook
# driven so a source sync can never overwrite runtime data.
deploy:
	@echo "Deployment is intentionally disabled here; follow docs/HANDBOOK.md."
	@false
