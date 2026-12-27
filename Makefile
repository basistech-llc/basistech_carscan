################################################################
# Settings for deployment
#
# usage:
# AWS_REGION=local make pytest                  Local testing
# AWS_REGION=us-east-2 make sam-deploy          Deployment

# AWS_PROFILE selects Basis SSO. AWS_REGION selects deployment or local services.
# .envrc also sets OP_BYPASS_AWS for shells with the 1Password AWS wrapper.
export AWS_PROFILE=basistech
BASIS_ACCOUNT := 101576635312
BASIS_REGION := us-east-2
BASIS_AWS := command aws --profile basistech --region $(BASIS_REGION) --no-cli-pager

################################################################
## Bring in combined makefile

ifeq ($(MAKECMDGOALS),log)
AWS_REGION := $(BASIS_REGION)
endif
include Makefile.dev

install-ubuntu:
	sudo apt-get update
	which pipx || sudo apt install -y pipx
	pipx ensurepath
	pipx install poetry --force
	which aws || sudo snap install aws-cli --classic
	which chromium || sudo apt-get install -y chromium-browser chromium-chromedriver
	which curl || sudo apt install -y curl
	which node || sudo apt install -y nodejs
	which npm  || sudo apt install -y npm
	which zip  || sudo apt install -y zip
	which java || sudo apt install -y openjdk-21-jre-headless
	npm install
	npm ci
	make install

# Simulate an S3 EventBridge trigger for local testing
local-s3-event:
	@echo "Simulating S3 Object Created event for $(JOB_ID)..."
	@jq -n --arg bucket "$(LOCAL_BUCKET)" --arg key "$(JOB_ID)" \
		'{ "source": "aws.s3", "detail": { "bucket": { "name": $$bucket }, "object": { "key": $$key } } }' \
		> temp_event.json
	aws lambda invoke --function-name $(FUNCTION_NAME) --payload file://temp_event.json --endpoint-url http://localhost:3001 out.json
	@rm temp_event.json

dump-scans:
	aws dynamodb scan  --table-name cala-garage-scans  | cat

# BRIVO_SECRET_ARN is the AWS read fallback when local Brivo credentials are absent.
.PHONY: brivo-check
ifneq ($(filter brivo-check log,$(MAKECMDGOALS)),)
override ARGS := $(value ARGS)
export ARGS
endif
.PHONY: log
log:
	@set -f; poetry run python -m tools.audit_log $$ARGS

brivo-check:
	@set -f; poetry run python -m src.app.brivo --check $$ARGS

# HOURS selects the rolling Brivo audit window (12 or 24 hours). Read only.
HOURS ?= 24
.PHONY: brivo-changes
brivo-changes:
	@poetry run python -m tools.brivo_changes --hours $(HOURS)

# Both targets read AWSCURRENT with Basis SSO, then write local and AWS rosters.
# The profile and region are explicit even under Makefile.dev's local defaults.
.PHONY: brivo-refresh store-and-write-plates
brivo-refresh store-and-write-plates: bin/DynamoDBLocal.jar
	@poetry run python -u -m tools.brivo_refresh $(ARGS)

################################################################

### startup
upload-google-oidc-secret:
	aws secretsmanager create-secret \
	--name google-oidc \
	--secret-string file://secrets/google_oidc_secret.json

upload-brivo-oidc-secret:
	aws secretsmanager create-secret \
	--name brivo \
	--secret-string file://secrets/brivo_combined_secrets.json


.PHONY: login aws-login login-device whoami logout
aws-login: login

login login-device whoami:
	@echo 'SSO start URL: https://basistech.awsapps.com/start/#'
	@echo 'SSO region: us-east-1'
	@echo 'Profile: basistech  Region: $(BASIS_REGION)'
	@set -e; arn=; \
	identity() { $(BASIS_AWS) sts get-caller-identity --query Arn --output text; }; \
	case "$@" in \
	  login-device) $(BASIS_AWS) sso login --use-device-code --no-browser ;; \
	  login) arn=$$(identity 2>&1) || { \
	    case "$$arn" in \
	      *"SSO session"*|*"Error loading SSO Token"*|*"Error when retrieving token"*|*"Token has expired"*) \
	        $(BASIS_AWS) sso login; arn= ;; \
	      *) echo "$$arn" >&2; exit 1 ;; \
	    esac; \
	  } ;; \
	esac; \
	if [ -z "$$arn" ]; then arn=$$(identity); fi; \
	echo "Identity: $$arn"; \
	case "$$arn" in \
	  arn:aws:sts::$(BASIS_ACCOUNT):assumed-role/*) echo "Account: $(BASIS_ACCOUNT)" ;; \
	  *) echo 'Expected a Basis assumed role. Stopping.' >&2; exit 1 ;; \
	esac

logout:
	@printf 'AWS SSO logout clears cached sessions across ALL profiles. Type logout to confirm: '; \
	read -r answer && [ "$$answer" = logout ] || { echo 'Cancelled.'; exit 1; }; \
	$(BASIS_AWS) sso logout

# GOOGLE_CLOUD_PROJECT selects the billed project. GOOGLE_APPLICATION_CREDENTIALS
# optionally points ADC to a federation config. ARGS supplies trusted CLI arguments.
GEMINI_RUN = uv run --no-project --python 3.13 --with 'google-genai==3.12.0' --with 'pydantic>=2.12,<3' --with pillow-heif==1.9.0 --with boto3 --with requests
.PHONY: gemini-scan gemini-test
gemini-scan:
	@$(GEMINI_RUN) python -m tools.gemini_scan $(ARGS)

gemini-test:
	@$(GEMINI_RUN) --with pytest python -m pytest -c /dev/null -p no:cacheprovider -q tools/test_gemini_scan.py

# GOOGLE_SECRET_ARN points Lambda to the Google secret with pricing_api_key.
# CARSCAN_PRICING_API_KEY optionally refreshes local rates.
# Desktop usage always goes to a loopback-only DynamoDB Local client.
gemini-sync:
	@$(GEMINI_RUN) python -m tools.gemini_scan --sync

.PHONY: gemini-db
gemini-db: bin/DynamoDBLocal.jar
	@mkdir -p var/gemini-db
	java -Djava.library.path=bin/DynamoDBLocal_lib -jar bin/DynamoDBLocal.jar -sharedDb -dbPath var/gemini-db -port 18430

# Desktop-only plate detector. GOOGLE_CLOUD_PROJECT selects the billed Vertex project.
CROP_RUN = $(GEMINI_RUN) --with numpy==2.5.5 --with onnxruntime==1.32.0
.PHONY: crop-experiment
crop-experiment:
	@umask 077; $(CROP_RUN) python -m tools.crop_experiment $(ARGS)

.PHONY: crop-test
crop-test:
	@$(CROP_RUN) --with pytest python -m pytest -c /dev/null -p no:cacheprovider -q tools/test_crop_experiment.py

# Preview scan TTLs in Basis AWS. ARGS=--apply fills missing future expirations.
.PHONY: scan-retention
scan-retention:
	poetry run python -m app.retention $(ARGS)
