.PHONY: lint format typecheck test test-integration openapi postman build verify-layer deploy verify seed-config break-glass-up break-glass-down db-bootstrap db-admin migrate migrate-lambda market-catalog track seed-catalog seed-tracked seed-data seed bootstrap clean

STAGE ?= dev
AWS_REGION ?= us-east-1
LOCAL_DB_PORT ?= 5432

# Full CloudFormation parameter set for `make deploy`. The domain / hosted-zone
# / demo-key parameters are SSM-resolved (ADR-0024): we pass SSM *key paths*
# (not secrets) and CloudFormation substitutes the stored values at deploy, so a
# full-state deploy can't drop the custom domain and no account-specific host is
# committed. Seed the keys once per stage first: `make seed-config STAGE=<env>`.
# Active regions come from samconfig.toml (the single toggle, ADR-0036 / Req
# 1.5), not a Make default: a full-state --parameter-overrides replaces the set,
# so BdoRegions is re-threaded from the stage's config here. Lazily expanded (=)
# so `uv run` only fires on the deploy path, not on every target.
BDO_REGIONS = $(shell uv run python scripts/samconfig_regions.py $(STAGE))
# Same source as BdoRegions. An omitted override falls back to false and
# removes the NA rule on the next full-state deploy.
ENABLE_NA_ETL_SCHEDULE = $(shell uv run python scripts/samconfig_regions.py $(STAGE) EnableNaEtlSchedule)
# Release version surfaced by GET /v1/meta (ADR-0037). CI passes the release
# tag; local/dev deploys mark it with git describe (or "dev" outside a repo).
API_VERSION ?= $(shell git describe --tags --always --dirty 2>/dev/null || echo dev)
USE_RDS_PROXY ?= false
AUTO_MIGRATE ?= true
AUTO_BOOTSTRAP ?= true
# Post-deploy smoke test (ADR-0029). VERIFY=false skips it at the end of a
# deploy; VERIFY_WAIT caps the execution-aware wait for the async bootstrap to
# populate data (it returns as soon as the bootstrap execution completes).
VERIFY ?= true
VERIFY_WAIT ?= 1200

# Content hash of the migration set. Passed to CloudFormation as
# MigrationsFingerprint; when it changes, the auto-migrate custom resource
# re-runs `alembic upgrade head` on deploy (ADR-0025). A no-op deploy (same
# migrations) leaves it unchanged, so the migrator is not re-invoked.
MIGRATIONS_FINGERPRINT := $(shell find migrations/versions -type f -name '*.py' -exec sha256sum {} \; | sort | sha256sum | cut -c1-32)

# Recursively expanded (=) so the samconfig reads resolve only when the deploy
# recipe references them, not at parse time for every target.
DEPLOY_PARAMS = Stage=$(STAGE) BdoRegions=$(BDO_REGIONS) EnableNaEtlSchedule=$(ENABLE_NA_ETL_SCHEDULE) ApiVersion=$(API_VERSION) UseRdsProxy=$(USE_RDS_PROXY) AutoMigrate=$(AUTO_MIGRATE) MigrationsFingerprint=$(MIGRATIONS_FINGERPRINT) AutoBootstrap=$(AUTO_BOOTSTRAP) EnableDemoKey=/bdo-market-insights/$(STAGE)/api-gateway/enable-demo-key ApiDomainName=/bdo-market-insights/$(STAGE)/domain/api-domain-name IconDomainName=/bdo-market-insights/$(STAGE)/domain/icon-domain-name HostedZoneId=/bdo-market-insights/$(STAGE)/domain/hosted-zone-id SharedApiDomainName=/bdo-market-insights/$(STAGE)/domain/shared-api-domain-name SharedApiBasePath=/bdo-market-insights/$(STAGE)/domain/shared-api-base-path SecondaryCdnDomainName=/bdo-market-insights/$(STAGE)/domain/secondary-cdn-domain-name SecondaryCdnHostedZoneId=/bdo-market-insights/$(STAGE)/domain/secondary-cdn-hosted-zone-id

# Built layer artifacts (CommonLayer is nested under PlatformStack, ADR-0032).
LAYER_PYTHON := .aws-sam/build/PlatformStack/CommonLayer/python

lint:
	uv run ruff check . && uv run ruff format --check .

format:
	uv run ruff format . && uv run ruff check --fix .

typecheck:
	uv run mypy src/ tests/

test:
	uv run pytest

# Requires a reachable Postgres; set TEST_DATABASE_URL (CI uses a service
# container). Skips automatically when TEST_DATABASE_URL is unset.
test-integration:
	uv run pytest -m integration

# Regenerate infra/openapi.yaml from the Powertools API handlers. CI runs the
# same export and fails if the committed spec is out of date.
openapi:
	uv run python scripts/export_openapi.py

# Regenerate the Postman collection from the same OpenAPI document. Publish the
# result to a public workspace for "try the API" links; the demo key value goes
# in the Postman environment, never in this file or the repo.
postman:
	uv run python scripts/export_postman.py

build:
	sam build
	$(MAKE) verify-layer

# Fail loudly if the built CommonLayer is missing its runtime dependencies,
# so a broken (e.g. source-only) layer can never reach `sam deploy`. This
# guards against pip silently vendoring nothing (exit 0) on an unwritable or
# Windows-mounted (/mnt/*) build filesystem. build_layer.py asserts the same
# set at build time; this is the deploy-gate backstop.
verify-layer:
	@for pkg in bdo_common aws_lambda_powertools pydantic pydantic_core psycopg; do \
		test -d "$(LAYER_PYTHON)/$$pkg" || { \
			echo "ERROR: built layer missing '$$pkg' under $(LAYER_PYTHON)"; \
			echo "Refusing to deploy a layer without its runtime dependencies."; \
			echo "Run 'make build' on a native Linux filesystem (not /mnt/*) first."; \
			exit 1; }; \
	done; \
	echo "verify-layer: CommonLayer contains its runtime dependencies."

# Single full-state deploy for any stage. `build` runs verify-layer first, so a
# source-only CommonLayer can never reach `sam deploy`. CI deploys prod the same
# way, supplying the domain from GitHub Actions variables (see docs/runbook.md).
#
#   make deploy STAGE=dev
#   make deploy STAGE=prod ENABLE_DEMO_KEY=true API_DOMAIN_NAME=api.example.com HOSTED_ZONE_ID=Z123
#
# Because the whole state is declared each time, keep the persistent flags (demo
# key, domain) in the command -- exporting the domain vars once per shell makes
# that a non-issue.
deploy: build
	sam deploy --config-env $(STAGE) --parameter-overrides "$(DEPLOY_PARAMS)"
ifneq ($(VERIFY),false)
	$(MAKE) verify STAGE=$(STAGE) AWS_REGION=$(AWS_REGION)
endif

# Post-deploy smoke test (ADR-0029): liveness (public /v1/openapi.json 200),
# RDS-backed serving (admin-query `select 1`), and data present (items table
# non-empty, waiting on the async bootstrap up to VERIFY_WAIT). Key-free and
# uniform dev/prod. Runs automatically at the end of `make deploy`; run it
# standalone anytime.
verify:
	uv run python scripts/verify.py --stage $(STAGE) --region $(AWS_REGION) --wait $(VERIFY_WAIT)

# One-time (or on change) per stage: write the deploy config into SSM so the
# SSM-resolved template params (ADR-0024) can be substituted at deploy. Values
# default to "none"/"false" (no custom domain); pass real ones to publish them.
# The hosted zone id is looked up from Route 53 by PARENT_DOMAIN (or pass
# HOSTED_ZONE_ID directly). Run once before the first `make deploy STAGE=<env>`.
#
#   make seed-config STAGE=dev
#   make seed-config STAGE=prod API_DOMAIN_NAME=api.example.com \
#       ICON_DOMAIN_NAME=icons.example.com PARENT_DOMAIN=example.com ENABLE_DEMO_KEY=true
#   # Parallel shared front-door + secondary CDN alias (leave primary as-is):
#   make seed-config STAGE=dev \
#       SHARED_API_DOMAIN_NAME=api.shared.example.com SHARED_API_BASE_PATH=bdo \
#       SECONDARY_CDN_DOMAIN_NAME=cdn.shared.example.com \
#       SECONDARY_CDN_PARENT_DOMAIN=shared.example.com
seed-config:
	@set -e; \
	api="$${API_DOMAIN_NAME:-none}"; icon="$${ICON_DOMAIN_NAME:-none}"; demo="$${ENABLE_DEMO_KEY:-false}"; \
	shared_api="$${SHARED_API_DOMAIN_NAME:-none}"; shared_path="$${SHARED_API_BASE_PATH:-bdo}"; \
	sec_cdn="$${SECONDARY_CDN_DOMAIN_NAME:-none}"; \
	put() { aws ssm put-parameter --region $(AWS_REGION) --overwrite --type String --name "$$1" --value "$$2" >/dev/null; echo "  $$1 = $$2"; }; \
	echo "seeding SSM deploy config (stage=$(STAGE), region=$(AWS_REGION)):"; \
	put "/bdo-market-insights/$(STAGE)/domain/api-domain-name"  "$$api"; \
	put "/bdo-market-insights/$(STAGE)/domain/icon-domain-name" "$$icon"; \
	put "/bdo-market-insights/$(STAGE)/api-gateway/enable-demo-key"  "$$demo"; \
	put "/bdo-market-insights/$(STAGE)/domain/shared-api-domain-name" "$$shared_api"; \
	put "/bdo-market-insights/$(STAGE)/domain/shared-api-base-path" "$$shared_path"; \
	put "/bdo-market-insights/$(STAGE)/domain/secondary-cdn-domain-name" "$$sec_cdn"; \
	zone="$${HOSTED_ZONE_ID:-}"; \
	if [ -z "$$zone" ] && [ -n "$${PARENT_DOMAIN:-}" ]; then \
	  zone=$$(aws route53 list-hosted-zones-by-name --dns-name "$$PARENT_DOMAIN" --max-items 1 \
	    --query 'HostedZones[0].Id' --output text | sed 's#/hostedzone/##'); \
	fi; \
	put "/bdo-market-insights/$(STAGE)/domain/hosted-zone-id" "$${zone:-none}"; \
	sec_zone="$${SECONDARY_CDN_HOSTED_ZONE_ID:-}"; \
	if [ -z "$$sec_zone" ] && [ -n "$${SECONDARY_CDN_PARENT_DOMAIN:-}" ]; then \
	  sec_zone=$$(aws route53 list-hosted-zones-by-name --dns-name "$$SECONDARY_CDN_PARENT_DOMAIN" --max-items 1 \
	    --query 'HostedZones[0].Id' --output text | sed 's#/hostedzone/##'); \
	fi; \
	put "/bdo-market-insights/$(STAGE)/domain/secondary-cdn-hosted-zone-id" "$${sec_zone:-none}"

# On-demand break-glass access (ADR-0027): deploy an ephemeral t4g.nano + EICE,
# then open an IAM-authenticated SSH tunnel localhost:$(LOCAL_DB_PORT) -> RDS. For
# rare DDL / bulk / master-level work only -- routine reads/fixes use `make
# db-admin`. Connect as the RDS master (resolve the master secret). Leave running
# (Ctrl-C to close the tunnel), then `make break-glass-down` to delete the host.
break-glass-up:
	@echo "Deploying on-demand break-glass stack for stage '$(STAGE)'..."; \
	SUBNET=$$(aws cloudformation describe-stacks --region $(AWS_REGION) \
		--query "Stacks[?starts_with(StackName,'bdo-market-$(STAGE)')].Outputs[] | [?OutputKey=='PrivateSubnetA'].OutputValue | [0]" --output text); \
	SG=$$(aws cloudformation describe-stacks --region $(AWS_REGION) \
		--query "Stacks[?starts_with(StackName,'bdo-market-$(STAGE)')].Outputs[] | [?OutputKey=='BreakGlassSecurityGroupId'].OutputValue | [0]" --output text); \
	if [ -z "$$SUBNET" ] || [ "$$SUBNET" = "None" ] || [ -z "$$SG" ] || [ "$$SG" = "None" ]; then \
		echo "Could not resolve PrivateSubnetA / BreakGlassSecurityGroupId from the bdo-market-$(STAGE) stacks. Is the stack deployed?"; exit 1; fi; \
	aws cloudformation deploy --region $(AWS_REGION) \
		--stack-name bdo-market-$(STAGE)-break-glass \
		--template-file infra/break-glass.yaml \
		--capabilities CAPABILITY_IAM \
		--parameter-overrides Stage=$(STAGE) PrivateSubnetA=$$SUBNET BreakGlassSecurityGroupId=$$SG; \
	INSTANCE_ID=$$(aws cloudformation describe-stacks --region $(AWS_REGION) \
		--stack-name bdo-market-$(STAGE)-break-glass \
		--query "Stacks[0].Outputs[?OutputKey=='BreakGlassInstanceId'].OutputValue | [0]" --output text); \
	RDS_ENDPOINT=$$(aws cloudformation describe-stacks --region $(AWS_REGION) \
		--query "Stacks[?starts_with(StackName,'bdo-market-$(STAGE)')].Outputs[] | [?OutputKey=='RdsEndpoint'].OutputValue | [0]" --output text); \
	echo "Tunnel: localhost:$(LOCAL_DB_PORT) -> $$RDS_ENDPOINT:5432 via $$INSTANCE_ID (Ctrl-C to close, then 'make break-glass-down')"; \
	aws ec2-instance-connect ssh --instance-id $$INSTANCE_ID --region $(AWS_REGION) \
		--connection-type eice --local-forwarding "$(LOCAL_DB_PORT):$$RDS_ENDPOINT:5432"

break-glass-down:
	@pkill -f "[e]c2-instance-connect ssh" 2>/dev/null && echo "Tunnel closed." || echo "No active tunnel."; \
	echo "Deleting break-glass stack bdo-market-$(STAGE)-break-glass..."; \
	aws cloudformation delete-stack --region $(AWS_REGION) --stack-name bdo-market-$(STAGE)-break-glass; \
	aws cloudformation wait stack-delete-complete --region $(AWS_REGION) \
		--stack-name bdo-market-$(STAGE)-break-glass && echo "Break-glass stack deleted." \
		|| echo "Delete initiated; verify in the CloudFormation console."

# Requires an open tunnel (make break-glass-up) and DATABASE_URL pointing at
# localhost:$(LOCAL_DB_PORT). See docs/runbook.md for the full flow.
migrate:
	uv run alembic -c migrations/alembic.ini upgrade head

# Routine schema changes: invoke the in-VPC migrator Lambda (runs
# `alembic upgrade head` from inside the VPC via IAM auth). No tunnel needed.
# Normally unnecessary -- the auto-migrate custom resource runs this on deploy
# (ADR-0025); use it to force a routine migration without a full deploy.
migrate-lambda:
	@aws lambda invoke --region $(AWS_REGION) \
		--function-name bdo-$(STAGE)-migrator \
		--cli-binary-format raw-in-base64-out --payload '{}' \
		/tmp/bdo-$(STAGE)-migrate.json >/dev/null && \
		cat /tmp/bdo-$(STAGE)-migrate.json && echo

# One-time per environment: the privileged role bootstrap (migrations 0001-0003
# -- schema + cluster roles) that the IAM-authenticated migrator role cannot run
# itself. Reads the RDS-managed master credential locally and invokes the
# migrator in bootstrap mode; no bastion or tunnel (ADR-0025). Run once, after
# the first `make deploy STAGE=<env> AUTO_MIGRATE=false`, then deploy normally so
# the auto-migrate custom resource applies routine migrations (0004+).
db-bootstrap:
	uv run python scripts/db_bootstrap.py --stage $(STAGE) --region $(AWS_REGION)

# Ad-hoc SQL against RDS via the in-VPC admin-query Lambda (ADR-0026) -- replaces
# pgAdmin over the bastion. Read-only by default (statements run in a Postgres
# READ ONLY transaction); add WRITE=1 to run DML in a committing transaction.
# No tunnel/bastion; requires lambda:InvokeFunction on bdo-$(STAGE)-admin-query.
#
#   make db-admin STAGE=dev SQL='select count(*) from item'
#   make db-admin STAGE=dev SQL="delete from market_snapshot where id = 42" WRITE=1
db-admin:
	uv run python scripts/db_admin.py --stage $(STAGE) --region $(AWS_REGION) \
		--sql "$(SQL)" $(if $(WRITE),--write,)

# Regenerate the offline market snapshot (scripts/data/full_items.json) by
# enumerating the arsha.io market taxonomy. This is the ONLY step that calls
# arsha; run it occasionally (e.g. after a BDO patch adds items), then commit.
market-catalog:
	uv run python scripts/build_market_catalog.py

# Interactive, preset-driven track selection -> scripts/data/tracked_items.json.
# For scripted use call the script directly (e.g. --preset accessories --out ...);
# broad selections are guarded (need confirmation or --force). Fully offline.
track:
	uv run python scripts/select_tracked.py

# Full item catalog backfill (id/name/grade from arsha util/db) into the table.
seed-catalog:
	uv run python scripts/seed_catalog.py --target-table bdo-$(STAGE)-items

# Seed the tracked set from tracked_items.json + the committed snapshot (offline,
# no arsha). Add RECONCILE=1 to also untrack items no longer in the list.
seed-tracked:
	uv run python scripts/seed_items.py --target-table bdo-$(STAGE)-items $(if $(RECONCILE),--reconcile,)

# Rebuild all DynamoDB item data in the correct order: catalog first (so
# names/grades exist), then the tracked set. This is the "seed" entry point.
seed-data: seed-catalog seed-tracked

# Back-compat alias. Was tracked-only (a footgun: seeding the tracked set before
# the catalog left items without name/grade). Now runs the full ordered rebuild.
seed: seed-data

# Run the in-cloud bootstrap orchestrator (ADR-0028): the Step Functions state
# machine catalog sync -> tracked seed -> icon sync, using the deployed Lambdas.
# Auto-runs once on a fresh environment's first deploy; use this to re-run it on
# demand (all steps idempotent). Contrast with `make seed*`, which are the local
# offline scripts. Resolves the state-machine ARN from the stack outputs.
bootstrap:
	@ARN=$$(aws cloudformation describe-stacks --region $(AWS_REGION) \
		--query "Stacks[?starts_with(StackName,'bdo-market-$(STAGE)')].Outputs[] | [?OutputKey=='BootstrapStateMachineArn'].OutputValue | [0]" \
		--output text); \
	if [ -z "$$ARN" ] || [ "$$ARN" = "None" ]; then \
		echo "Could not resolve BootstrapStateMachineArn from the bdo-market-$(STAGE) stacks. Is the stack deployed?"; exit 1; fi; \
	aws stepfunctions start-execution --region $(AWS_REGION) --state-machine-arn "$$ARN" \
		--query 'executionArn' --output text && echo "Bootstrap started for stage $(STAGE)."

clean:
	rm -rf .aws-sam/ build/ dist/ *.egg-info
