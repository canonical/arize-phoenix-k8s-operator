# Copyright 2026 Canonical
# See LICENSE file for licensing details.

# Variables for paths and configuration

PROJECT_ROOT := $(CURDIR)

# Shell strict mode
SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c

CHARMCRAFT_YAML := $(PROJECT_ROOT)/charmcraft.yaml
ROCK_DIR := $(PROJECT_ROOT)/rock
ROCKCRAFT_YAML := $(ROCK_DIR)/rockcraft.yaml

# Charm name, rock name and rock version, read from the build metadata so they
# never drift from charmcraft.yaml / rockcraft.yaml. Ensure yq is installed:
# `make install-deps` installs it along with everything else.
CHARM_NAME := $(shell yq '.name' $(CHARMCRAFT_YAML))
ROCK_NAME := $(shell yq '.name' $(ROCKCRAFT_YAML))
ROCK_VERSION := $(shell yq '.version' $(ROCKCRAFT_YAML))

# Target platform for single-arch builds and local deployment.
PLATFORM ?= amd64
# Registry for local (MicroK8s) deployment.
REGISTRY ?= localhost:32000
# Default OCI image for the phoenix-image resource (the canonical build).
IMAGE ?= ghcr.io/canonical/$(ROCK_NAME):$(ROCK_VERSION)

# Extra arguments forwarded to juju deploy (e.g. ARGS="--config foo=bar").
ARGS ?=

# Expected build outputs.
CHARM_FILE := $(PROJECT_ROOT)/$(CHARM_NAME)_$(PLATFORM).charm
ROCK_FILE := $(ROCK_DIR)/$(ROCK_NAME)_$(ROCK_VERSION)_$(PLATFORM).rock

IMPORT_SCRIPT := $(PROJECT_ROOT)/scripts/import_rock.sh

# Default target
.PHONY: help
help:
	@echo "Usage: make [target]"
	@echo ""
	@echo "Build:"
	@echo "  build                Build both charm and rock"
	@echo "  build-charm          Build the charm using charmcraft"
	@echo "  build-rock           Build the OCI archive (rock) using rockcraft"
	@echo ""
	@echo "Test:"
	@echo "  fmt                  Apply coding style standards to code"
	@echo "  lint                 Check code against coding style standards"
	@echo "  static               Run static type checks"
	@echo "  unit                 Run unit tests"
	@echo "  test                 Run unit and static tests"
	@echo "  integration          Run integration tests"
	@echo "  coverage-report      Generate the coverage report"
	@echo "  checks               Run all the code quality checks"
	@echo ""
	@echo "Deploy:"
	@echo "  import-rock          Import the rock into a registry (defaults to MicroK8s)"
	@echo "  deploy               Deploy the charm with the phoenix-image resource"
	@echo "  deploy-local         Import the rock and deploy against MicroK8s"
	@echo ""
	@echo "Dependencies:"
	@echo "  install-deps         Install all build and deploy dependencies"
	@echo "  check-deps           Check all build and deploy dependencies are installed"
	@echo "  install-build-deps   Install dependencies needed for building"
	@echo "  install-deploy-deps  Install dependencies needed for deploying"
	@echo "  check-build-deps     Check if dependencies for building are installed"
	@echo "  check-deploy-deps    Check if dependencies for deploying are installed"
	@echo "  venv                 Create a virtual environment"
	@echo ""
	@echo "Cleanup:"
	@echo "  clean                Remove built charm and rock files"
	@echo "  clean-charmcraft     Clean charmcraft environment"
	@echo "  clean-rockcraft      Clean rockcraft environment"
	@echo "  clean-dev            Remove caches and tool artifacts"
	@echo "  help                 Show this help message"

.PHONY: build
build: build-charm build-rock

.PHONY: build-charm
build-charm:
	@echo "Building charm..."
	cd $(PROJECT_ROOT) && charmcraft pack

.PHONY: build-rock
build-rock:
	@echo "Building rock (amd64 + arm64)..."
	cd $(ROCK_DIR) && ROCKCRAFT_ENABLE_EXPERIMENTAL_EXTENSIONS=1 rockcraft pack

.PHONY: import-rock
import-rock: build-rock
	@echo "Importing rock $(ROCK_FILE) into $(REGISTRY)..."
	$(IMPORT_SCRIPT) "$(ROCK_FILE)" "$(ROCK_NAME)" "$(ROCK_VERSION)" "$(REGISTRY)"

.PHONY: deploy
deploy: build-charm
	@echo "Deploying $(CHARM_NAME) with image $(IMAGE)..."
	juju deploy "$(CHARM_FILE)" --resource phoenix-image=$(IMAGE) $(ARGS)

.PHONY: deploy-local
deploy-local: build-charm import-rock
	@echo "Deploying $(CHARM_NAME) from the MicroK8s registry..."
	juju deploy "$(CHARM_FILE)" --resource phoenix-image=$(REGISTRY)/$(ROCK_NAME):$(ROCK_VERSION) $(ARGS)

.PHONY: install-deps
install-deps: install-build-deps install-deploy-deps
	@echo "All build and deployment dependencies installed."

.PHONY: install-build-deps
install-build-deps:
	@echo "Installing build dependencies..."
	sudo snap install yq
	sudo snap install astral-uv --channel latest/stable --classic
	sudo snap install charmcraft --channel latest/stable --classic
	sudo snap install rockcraft --channel latest/stable --classic
	sudo snap alias rockcraft.skopeo skopeo
	uv tool install tox --with tox-uv
	@echo "All build dependencies installed."

.PHONY: install-deploy-deps
install-deploy-deps:
	@echo "Installing deployment dependencies..."
	sudo snap install juju --channel 3.6/stable
	sudo snap install microk8s --channel 1.34-strict/stable
	@echo "All deployment dependencies installed."

.PHONY: check-deps
check-deps: check-build-deps check-deploy-deps
	@echo "All build and deployment dependencies are installed."

.PHONY: check-build-deps
check-build-deps:
	@which yq >/dev/null || (echo "yq not found" && exit 1)
	@which uv >/dev/null || (echo "uv not found" && exit 1)
	@which charmcraft >/dev/null || (echo "charmcraft not found" && exit 1)
	@which rockcraft >/dev/null || (echo "rockcraft not found" && exit 1)
	@which skopeo >/dev/null || (echo "skopeo not found (sudo snap alias rockcraft.skopeo skopeo)" && exit 1)
	@which tox >/dev/null || (echo "tox not found" && exit 1)
	@echo "All build dependencies are installed."

.PHONY: check-deploy-deps
check-deploy-deps:
	@which juju >/dev/null || (echo "juju not found" && exit 1)
	@which microk8s >/dev/null || (echo "microk8s not found" && exit 1)
	@echo "All deployment dependencies are installed."

.PHONY: checks
checks: fmt lint test

.PHONY: clean
clean:
	@echo "Cleaning up..."
	rm -f $(PROJECT_ROOT)/*.charm
	rm -f $(ROCK_DIR)/*.rock

.PHONY: clean-charmcraft
clean-charmcraft:
	@echo "Cleaning charmcraft environment..."
	cd $(PROJECT_ROOT) && charmcraft clean

.PHONY: clean-rockcraft
clean-rockcraft:
	@echo "Cleaning rockcraft environment..."
	cd $(ROCK_DIR) && rockcraft clean

.PHONY: clean-dev
clean-dev:
	@echo "Cleaning developer caches and tool artifacts..."
	rm -rf $(PROJECT_ROOT)/.tox
	rm -rf $(PROJECT_ROOT)/.pytest_cache
	rm -rf $(PROJECT_ROOT)/.ruff_cache
	rm -rf $(PROJECT_ROOT)/htmlcov
	rm -rf $(PROJECT_ROOT)/build
	rm -rf $(PROJECT_ROOT)/dist
	rm -f  $(PROJECT_ROOT)/.coverage
	rm -f  $(PROJECT_ROOT)/coverage.xml
	find $(PROJECT_ROOT) -path '*/.git' -prune -o -type d -name '__pycache__' -exec rm -rf {} +
	find $(PROJECT_ROOT) -path '*/.git' -prune -o -type d -name '*.egg-info' -exec rm -rf {} +

.PHONY: fmt
fmt:
	tox -e format

.PHONY: lint
lint:
	tox -e lint

.PHONY: static
static:
	tox -e static

.PHONY: unit
unit:
	tox -e unit

.PHONY: test
test: static unit

.PHONY: integration
integration:
	tox -e integration

.PHONY: coverage-report
coverage-report:
	tox -e coverage-report

.PHONY: venv
venv:
	uv sync
