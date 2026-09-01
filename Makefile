.PHONY: help build test test-e2e run-checkpoint run-forticlient

help:
	@echo "Usage:"
	@echo "  make build            Build the enterprise-jailbreak Docker image"
	@echo "  make publish          Build and publish the enterprise-jailbreak Docker image on Docker Hub"
	@echo "  make test             Run the ProcWatch state-machine smoke tests (no Docker needed)"
	@echo "  make test-e2e         Run the end-to-end container tests (builds the image first)"
	@echo "  make run-checkpoint   Run with CheckPoint VPN (requires .env + secrets/checkpoint_vpn_password.txt)"
	@echo "  make run-forticlient  Run with FortiClient VPN (requires .env + secrets/forti_vpn_password.txt)"

build:
	docker build --platform linux/arm64 -t yvlasov/enterprise-jailbreak .

publish:
	docker build --platform linux/arm64 -t yvlasov/enterprise-jailbreak .
	docker push yvlasov/enterprise-jailbreak

test:
	@test -d .venv || python3 -m venv .venv
	@.venv/bin/pip install -q -r procwatch/requirements.txt
	.venv/bin/python tests/smoke.py

test-e2e:
	BUILD=1 tests/e2e.sh

run-checkpoint:
	docker compose --profile checkpoint up -d

run-forticlient:
	docker compose --profile forticlient up -d
