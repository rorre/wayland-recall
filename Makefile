# wayland-recall — compile, install, run
#
#   make                     list the targets
#   make build               compile: wheel + sdist into dist/
#   make check               byte-compile and smoke-test
#   make install             install into $(PREFIX) plus the systemd --user unit
#   make install DESTDIR=/tmp/stage     staged install, nothing touched outside DESTDIR
#
# Nothing here installs, enables or starts anything on its own: every action is a
# target you ask for. Files that are not targets (venv, dist/) live in .gitignore.

APP      := wayland-recall
UV       ?= uv
PYTHON   ?= $(or $(shell cat .python-version 2>/dev/null),3.15)
VENV     ?= .venv
PREFIX   ?= $(HOME)/.local
BINDIR   := $(PREFIX)/bin
LIBDIR   := $(PREFIX)/lib/$(APP)
APPDIR   := $(LIBDIR)/venv
UNITDIR  ?= $(HOME)/.config/systemd/user
SYSTEMD  ?= systemctl
DATA_DIR ?= $(HOME)/.local/share/$(APP)
DESTDIR  ?=
UV_HINT  := echo "error: uv is not installed (https://docs.astral.sh/uv/)" >&2; exit 1

SHELL      := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

# ---------------------------------------------------------------- development
.PHONY: help
help: ## Show this help
	@printf '\n  \033[1m%s\033[0m — Wayland activity recorder\n\n' '$(APP)'
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## /{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@printf '\n  PREFIX=%s   DESTDIR=%s   VENV=%s   PYTHON=%s\n' '$(PREFIX)' '$(DESTDIR)' '$(VENV)' '$(PYTHON)'
	@printf '  DATA_DIR=%s\n\n' '$(DATA_DIR)'

$(VENV)/bin/python:
	@command -v $(UV) >/dev/null || { $(UV_HINT); }
	@echo "==> creating $(VENV) with system site packages (PyGObject, GStreamer come from the system)"
	$(UV) venv --system-site-packages --python $(PYTHON) $(VENV)

.PHONY: venv
venv: $(VENV)/bin/python ## Create the venv (needed: PyGObject lives in the system packages)

.PHONY: sync
sync: $(VENV)/bin/python ## Refresh dependencies and the project in the venv
	$(UV) sync

.PHONY: dev
dev: sync ## venv + dependencies, ready to run

.PHONY: check
check: test ## Byte-compile, import every module, enforce the layer arrows, run tests, smoke-test the CLI
	$(VENV)/bin/python -m compileall -q src
	$(VENV)/bin/python -c "import wayland_recall, wayland_recall.cli, wayland_recall.core.db, wayland_recall.core.retention, wayland_recall.core.launch, wayland_recall.recording.daemon, wayland_recall.webserver.server; print('imports ok')"
	$(VENV)/bin/python scripts/check_layers.py
	$(VENV)/bin/$(APP) --help > /dev/null
	@echo "==> check passed"

.PHONY: test
test: sync ## Run the test suite
	$(VENV)/bin/python -m pytest -q

.PHONY: selftest
selftest: sync ## Exercise capture, dedup, lock/sleep and the watchdog (~30 s, videotestsrc)
	$(VENV)/bin/$(APP) selftest --pattern ball

# ---------------------------------------------------------------------- build
.PHONY: build
build: ## Compile the distribution: wheel + sdist into dist/
	@command -v $(UV) >/dev/null || { $(UV_HINT); }
	$(UV) build --out-dir dist
	@ls -lh dist/

# -------------------------------------------------------------------- install
.PHONY: install
install: build install-user install-unit ## Install the wheel and the systemd unit into PREFIX
	@echo "==> installed under $(DESTDIR)$(PREFIX)"
	@echo "    run it:      $(DESTDIR)$(BINDIR)/$(APP) daemon"
	@echo "    or:          $(SYSTEMD) --user enable --now $(APP).service   (make enable)"

.PHONY: install-user
install-user: build ## Install the wheel into $(APPDIR) (honours DESTDIR)
	@command -v $(UV) >/dev/null || { $(UV_HINT); }
	@if [ ! -x "$(DESTDIR)$(APPDIR)/bin/python" ]; then \
		echo "==> creating $(DESTDIR)$(APPDIR) (system site packages, so gi resolves)"; \
		$(UV) venv --system-site-packages --python $(PYTHON) "$(DESTDIR)$(APPDIR)"; \
	fi
	@echo "==> installing the wheel into $(DESTDIR)$(APPDIR)"
	$(UV) pip install --python "$(DESTDIR)$(APPDIR)/bin/python" --refresh-package $(APP) dist/*.whl
	@install -d "$(DESTDIR)$(BINDIR)"
	@ln -sfn "../lib/$(APP)/venv/bin/$(APP)" "$(DESTDIR)$(BINDIR)/$(APP)"
	@install -d "$(DESTDIR)$(LIBDIR)"
	@install -m 644 README.md "$(DESTDIR)$(LIBDIR)/README.md"
	@echo "==> $(DESTDIR)$(BINDIR)/$(APP) -> $(APPDIR)/bin/$(APP)"

.PHONY: install-unit
install-unit: ## Install the systemd user unit (ExecStart points at the installed binary)
	@install -d "$(DESTDIR)$(UNITDIR)"
	@sed -e 's|^ExecStart=.*|ExecStart=$(subst $(HOME),%h,$(BINDIR))/$(APP) daemon|' \
	     -e 's|^Documentation=.*|Documentation=file:$(subst $(HOME),%h,$(LIBDIR))/README.md|' \
	     systemd/$(APP).service > "$(DESTDIR)$(UNITDIR)/$(APP).service"
	@if [ -z "$(DESTDIR)" ]; then \
		$(SYSTEMD) --user daemon-reload; \
		echo "==> unit installed: $(UNITDIR)/$(APP).service"; \
	else \
		echo "==> staged unit: $(DESTDIR)$(UNITDIR)/$(APP).service"; \
	fi

.PHONY: enable
enable: ## Enable and start the systemd --user service
	$(SYSTEMD) --user enable --now $(APP).service

.PHONY: disable
disable: ## Stop and disable the systemd --user service
	-$(SYSTEMD) --user disable --now $(APP).service

.PHONY: uninstall
uninstall: ## Remove the unit and the installed package (your recordings are kept)
	-$(SYSTEMD) --user disable --now $(APP).service
	-rm -f "$(DESTDIR)$(UNITDIR)/$(APP).service"
	@if [ -z "$(DESTDIR)" ]; then $(SYSTEMD) --user daemon-reload; fi
	-rm -f "$(DESTDIR)$(BINDIR)/$(APP)"
	-rm -rf "$(DESTDIR)$(LIBDIR)"
	@echo "==> removed; recordings in $(DATA_DIR) are untouched (make purge-data deletes those)"

.PHONY: purge-data
purge-data: ## Delete every recording, summary and the config in DATA_DIR (irreversible)
	@echo "==> deleting $(DATA_DIR)"
	-rm -rf "$(DATA_DIR)"

# ------------------------------------------------------------------ run it now
.PHONY: run
run: sync ## Run the daemon in the foreground
	$(VENV)/bin/$(APP) daemon

.PHONY: serve
serve: sync ## Run the review web server in the foreground
	$(VENV)/bin/$(APP) serve

.PHONY: open
open: sync ## Start the review server if needed and open it in the browser
	$(VENV)/bin/$(APP) open

.PHONY: status
status: sync ## Show daemon, capture, store and VLM state (exit code 1 means "daemon down")
	-$(VENV)/bin/$(APP) status

.PHONY: recall
recall: sync ## Print the recall: (datetime, concise summary) pairs
	$(VENV)/bin/$(APP) recall --days 7

# ------------------------------------------------------------------- clean up
.PHONY: clean
clean: ## Remove build artefacts (dist/, egg-info, __pycache__)
	rm -rf dist build src/*.egg-info
	find src -name __pycache__ -type d -prune -exec rm -rf {} +

.PHONY: distclean
distclean: clean ## clean, and delete the venv too
	rm -rf "$(VENV)"
