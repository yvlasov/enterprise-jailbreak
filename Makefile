.PHONY: help build publish test test-e2e test-e2e-checkpoint test-ladder lint run-checkpoint run-forticlient

# Image tags are the unit of release (see CHANGES.md). build/push stamp
# $(IMAGE):$(VERSION) and alias $(IMAGE) (= :latest) for the dev compose.
IMAGE ?= yvlasov/enterprise-jailbreak
VERSION ?= v0.11.1
PLATFORM ?= linux/arm64
# publish is one multi-arch manifest, so each host pulls its native image.
PUBLISH_PLATFORMS ?= linux/amd64,linux/arm64

help:
	@echo "Usage:"
	@echo "  make build            Build the enterprise-jailbreak Docker image ($(IMAGE):$(VERSION))"
	@echo "  make publish          Build $(PUBLISH_PLATFORMS) and publish $(IMAGE):$(VERSION) and :latest on Docker Hub"
	@echo "  make test             Run the ProcWatch smoke + gateway tests (no Docker needed)"
	@echo "  make test-e2e         Run the end-to-end container tests (builds the image first)"
	@echo "  make test-e2e-checkpoint  Boot-regression for the checkpoint profile (throwaway, no dial)"
	@echo "  make test-ladder      Run the gateway contact ladder tests (needs Docker)"
	@echo "  make lint             Run ruff lint on procwatch/ tests/ tools/ (no Docker needed)"
	@echo "  make run-checkpoint   Run with CheckPoint VPN (requires .env + secrets/checkpoint_vpn_password.txt)"
	@echo "  make run-forticlient  Run with FortiClient VPN (requires .env + secrets/forti_vpn_password.txt)"

build:
	docker build --platform $(PLATFORM) -t $(IMAGE):$(VERSION) -t $(IMAGE) .

publish:
	docker buildx build --platform $(PUBLISH_PLATFORMS) \
		-t $(IMAGE):$(VERSION) -t $(IMAGE) --push .

test:
	@test -d .venv || python3 -m venv .venv
	@.venv/bin/pip install -q -r procwatch/requirements.txt
	.venv/bin/python tests/smoke.py
	.venv/bin/python tests/gateway.py

test-e2e:
	BUILD=1 tests/e2e.sh

test-e2e-checkpoint:
	BUILD=1 tests/e2e-checkpoint.sh

test-ladder:
	BUILD=1 tests/ladder.sh

lint:
	@test -d .venv || python3 -m venv .venv
	@.venv/bin/pip install -q -r requirements-dev.txt
	.venv/bin/ruff check procwatch/ tests/ tools/

run-checkpoint:
	docker compose --profile checkpoint up -d

run-forticlient:
	docker compose --profile forticlient up -d
