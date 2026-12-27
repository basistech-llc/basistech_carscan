# CarScan

See the [Brivo archive and entrance history plan](doc/brivo-history.md)
for proposed DynamoDB indexes by time, user and license plate.

## Basis AWS access

Use AWS CLI v2 with the `basistech` IAM Identity Center profile. If needed,
run `command aws configure sso --profile basistech` with the start URL and
SSO region printed by `make whoami`. The application runs in `us-east-2`.

With direnv, review `.envrc` and run `direnv allow` after changes.
`AWS_PROFILE` selects the Basis profile, `AWS_REGION` selects the application
region, and `OP_BYPASS_AWS=1` tells compatible shell wrappers to skip 1Password.
Keep optional workstation settings in the ignored `.env.local`.

- `make login` (also `make aws-login`) reuses a valid session or starts SSO and verifies the Basis account.
- `make whoami` checks the identity without starting an interactive login.
- `make login-device` starts a new device-code login for use in a browser of your choice.
- `make logout` requires confirmation because AWS clears cached SSO sessions across profiles.

Use Node.js 24, as in CI, and run `npm ci` to install ESLint and the JavaScript
test dependencies. Node 26 fails to load the pinned coverage tool's yargs
dependency. `make jscoverage` runs the tests and checks that the coverage
report includes `camera.js`.
The lint target sets `PYTHONPATH` to the checkout root to resolve CLI imports.
Use `AWS_REGION=local make check` for local tests without SSO. This starts
DynamoDB Local (Java 17+) and MinIO (built with Go) in separate directories
under `var/`. The Makefile pins `AWS_ENDPOINT_URL_DYNAMODB` and
`AWS_ENDPOINT_URL_S3` to loopback ports 18431 and 18432. MinIO uses 18433
for its console. The service helper uses `lsof` to verify each listener belongs
to this checkout. Run `make stop_local_dynamodb stop_local_minio` to stop them.
`make delete-local` removes only `var/test-dynamodb` and `var/test-minio`.
`make wipe-local` also restarts them with a fresh table and bucket. Both
preserve desktop scanner data, pending usage and reports.

Both SAM deployment targets require `AWS_REGION=us-east-2`, check the Basis
identity before building, and run checks before deployment. The supplied
`samconfig.toml` sets `CertificateArn=""` for automatic certificate creation.
If deploying without that config, explicitly pass a blank value or an existing ARN.

## Version report

`GET /ver` returns public, uncached text with the CarScan and Python versions,
full Git commit, commit time and deployment start time. Both times use Eastern
time with EST or EDT. The existing `/version` JSON route keeps its version
and ISO deployment timestamp fields.

`make sam-build` records the Git commit and committer time in the built Lambda
package at `app/release.json`. Both Make deployment targets use `jq` to add
the current time just before invoking SAM deploy. Run them from a clean checkout
of the intended commit. A missing value displays as `n/a` when running from
source or using an unstamped build.

## Sign-in policy

Only verified Google Workspace accounts with both a `basistech.com` email
domain and a matching signed [hosted domain claim](https://developers.google.com/identity/openid-connect/openid-connect)
can sign in. Subdomains are excluded. Edit `ALLOWED_DOMAINS` in
`src/app/constants.py` and redeploy to change access. The first deployment of
this restriction invalidates existing sessions. Users sign in again.

After sign-in, the browser keeps the secure, HTTP-only cookie for seven days.
CarScan enforces the same fixed limit from sign-in, even if the cookie is
retained longer. Logging out or clearing site data ends browser access sooner.
Existing browser-session cookies gain persistence on the next sign-in.

## Operator audit log

Run `make log` for today and the preceding 29 calendar dates in Eastern time.
Use `make log ARGS="--start-date 2026-12-01 --end-date 2026-12-15"` for
an inclusive date range. A start alone runs through today. An end alone
selects 30 days ending there. Output is newest first, one JSON object per
line with EST or EDT. The command uses the Basis SSO profile and checks
the account before querying the live table in us-east-2, even when the
Makefile defaults to local services. Readers need DynamoDB Query permission.

The app records sign-in callbacks (anonymous on failure or denial), manual
and photo lookups, directory views and searches, and deletion requests and
completions. Search runs on the server after 300 ms without input. The log
includes the signed-in email, outcome, plate or search text and job reference
when available. Protect the output as private data. No photos, returned
owner records or OAuth tokens are copied to the log. History deletion leaves
audit rows intact. The app has no audit viewer or audit deletion endpoint.

Provision `carscan-audit-log` manually outside CloudFormation before deploying.
Use `etc/dynamodb_carscan-audit-log.json` with deletion protection enabled
and enable TTL on `expires_at`. The same schema is used by DynamoDB Local.
Rows expire after five calendar years. The CLI omits expired rows pending
TTL removal. Lambda receives only PutItem on this table. If logging fails,
the app withholds new sessions and lookup results. Scan saves and history
removals commit with their audit entries. A deletion request is recorded
before S3 cleanup, so a request without completion may need investigation.

## Check Brivo access

Run `make brivo-check` for the saved credentials, or use a temporary API key.
The first command below prompts without echoing the key. The second puts the
key in shell history and process arguments.

```sh
make brivo-check ARGS=--api-key
make brivo-check ARGS='--api-key YOUR_KEY'
```

To test the key and the current Brivo administrator login together, run
`make brivo-check ARGS='--api-key --prompt-login'`. Enter the API key, the
Brivo administrator username and the administrator password when prompted.
The key and password are hidden. The check uses the configured password-grant
OAuth client ID and client secret in all cases.

After OAuth and the users API both succeed, an interactive check offers two
independent updates. Press Enter to decline either. Failed checks and
noninteractive runs never save changes. To keep the saved API key and
replace an expired password, run `make brivo-check ARGS=--prompt-login`.

- The local option atomically replaces `secrets/brivo_combined_secrets.json`
  with a file readable and writable only by its owner.
- The AWS option targets the Brivo secret named by `BrivoApiKeyArn` in
  `samconfig.toml` using the Basis SSO profile in Ohio. It needs
  `secretsmanager:GetSecretValue` and `secretsmanager:PutSecretValue`.
  It verifies the current version after writing. A failed AWS operation
  leaves any successful local update in place.

Both store just `CLIENT_PASSWORD_ID`, `CLIENT_PASSWORD_SECRET`, `API_KEY`,
`ADMIN_ID` and `USER_PASSWORD` as indented JSON. No OAuth tokens or
three-legged application settings are saved. Local checks read the local
file first, falling back to the AWS secret in `BRIVO_SECRET_ARN` if absent.

Without `--prompt-login`, the check uses
`ADMIN_ID` and `USER_PASSWORD`, matching the deployed Lambda. Brivo receives
the API key in the separate `api-key` header on both requests. The OAuth
request uses HTTP Basic with the password-grant client ID and secret. The
users request uses Bearer with the returned access token.
HTTP 401 with `invalid_grant` indicates a rejected OAuth
grant and does not establish whether the API key is valid.
The checker, roster refresh and plate lookup share one authenticated client.
The check reads at most one user without displaying details or refreshing
the roster. A failed grant stops the check. If the users API returns 401,
the client obtains a fresh token and retries up to twice. Connection errors,
timeouts, HTTP 429 and temporary 5xx responses are also retried up to twice.
The sign-in itself is retried after 5, 10, 30 and 60 seconds during an outage,
so a check can take a few minutes to fail. Rejected credentials fail at once.

## Refresh both rosters

To inspect recent Brivo changes without writing to either database, run
`make brivo-changes HOURS=12` or `make brivo-changes HOURS=24` (default).
This reads [Brivo audit events](https://apidocs.brivo.com/access/references/events.yaml)
using the configured Brivo credentials. It filters by processing time and shows
the event time in Eastern Time, action, target ID and changed field names.
One edit can generate several events. Treat target IDs as candidates for
lookup. Some objects are no longer available or are not users. A custom
registration edit can leave the user's `updated` timestamp unchanged.
Keep reports private. This command does not replace roster reconciliation.

Run **`make brivo-refresh`** from the repository root with Poetry, Python
3.13, Java 17+ and an active Basis SSO session (`make login`). This command
**writes to AWS**, even if Make defaults to local mode. It prints each stage
and page count without printing credentials, names or plate numbers.

1. Verify the `basistech` profile and read the current AWS Secrets Manager
   version of `BrivoApiKeyArn` from the deployment in `us-east-2`. The local
   credential file is ignored.
2. Download pages of 100 users. Request `expand=customFields` on each
   individual user, pausing 250 ms between requests. Both the primary and
   Auto 2 registration fields retain the same owner ID. Expect several minutes
   for a large directory. The CLI prints progress every ten users. An error,
   a count mismatch or an empty roster stops the refresh before either write.
   So does losing more than half of the cars in the AWS roster. If Brivo is
   correct, run `make brivo-refresh ARGS=--accept-smaller`. This still requires
   at least one usable plate after parsing.
3. Write and verify the roster in DynamoDB Local on port 18430, then replace
   the private `all_plates.json` export.
4. Write and verify the same roster in the Basis `cala-garage-scans` table.
   Only the roster item changes. A local error stops this step. If another
   refresh changed the live roster after the size check, the write stops.
   On any remote failure the local update remains. Rerun to refresh both.

The older `make store-and-write-plates` name runs the same command. The
scheduled Lambda refresh continues to update only AWS. The shared function
has an eight-minute timeout to accommodate the paced refresh. Camera polling
still stops after 65 seconds.

## Uploads and the saved roster

A camera or library upload has ten seconds for signing and transfer together.
Starting another scan, submitting a manual lookup or returning to live video
discards earlier results. A request already received by the server may still
appear in history. Deletion follows changes to the image key during a rename.

Camera and library scans fit the entire image into a 640 × 480 JPEG before
upload. Gray padding preserves the aspect ratio without cropping or enlarging
small photos. The camera shows Eastern time on the live preview and burns the
capture date, time with seconds, and EST or EDT into the saved JPEG. Library
uploads receive no timestamp. S3 stores the resized JPEG. The original
library photo stays on the device.

Lambda sends each uploaded JPEG and normalized plate hints to Gemini 4 Hydrogen
with LOW thinking.
It sends no roster owner names. A conditional job write prevents duplicate
delivery from resubmitting the same upload. If an attempt dies, a redelivery
after 60 seconds takes over the job and sends the photo again. Failed scans and unreadable
photos have separate results. The scanner and manual lookup read the saved
DynamoDB roster. Only roster refreshes need Brivo.

Temporary Gemini errors and unusable answers can trigger three retries one second apart. The
50-second retry budget starts when Lambda claims the job and includes setup
and usage writes. It limits each request timeout and stops new attempts.

A failed or empty refresh leaves the saved roster intact, as does one that
loses more than half of the cars. A red banner appears when the roster is more
than three days old. A unique exact match
after normalizing case, spaces and hyphens identifies an owner. Repeated
entries for one Brivo user count once. Distinct user IDs remain ambiguous
even when names match. Lookup and Gemini hints share the parser. Unlisted
numbers remain visible without being replaced by a similar registered number.

The bottom of the **All** tab shows the last successful refresh of the displayed
roster. Filtering the list preserves that timestamp. The camera, history and
roster show Eastern Time with EST or EDT, regardless of device time zone.

New upload names start with Unix milliseconds and the signed-in uploader's
sanitized email username. When a plate is read, the app copies the image to
`uploads/1798200000123-001ABC-simsong.jpg` for example, updates the scan's
DynamoDB `image_key`, then deletes the original. The job ID remains the initial
upload key for polling, viewing and deletion. Unreadable images keep their
original names. Copy events are excluded from recognition. S3 keys now include
plate numbers and uploader identities, so keep logs and listings private.

## Gemini usage and pricing

The authenticated **Usage** tab shows system-wide calls, failures, elapsed
seconds and estimated USD. The default view covers today and 29 previous
Eastern calendar dates. The monthly view covers the current Eastern month
and five preceding months.
Each attempted call counts once, including failed and unreadable responses.
Dry runs, invalid desktop files and roster refreshes do not count.
Unknown charges are excluded and flagged. Historical runs without token
metadata cannot be reconstructed from the HTML reports.

Desktop tests write **only to DynamoDB Local**, even in a shell configured for
AWS. The CLI always uses `http://127.0.0.1:18430`, dummy local credentials and
the local `cala-garage-scans` table. A non-preview run reuses the server or
starts the repository's DynamoDB Local JAR (Java 17+ required) with persistent
data under `var/gemini-db/`. It stops only a process it started. To inspect
desktop data from the local app, keep `make gemini-db` running and set the
local app's `AWS_ENDPOINT_URL_DYNAMODB` to that URL. Desktop tests never appear
in the deployed report. Gemini inference itself is still a Google Cloud call.

Each record includes an ID, UTC start, response ID if available, model, elapsed
milliseconds, outcome, tokens and price snapshot. It excludes filenames, prompts,
photos, plates and names. A failed local write stays in `var/pending-usage/`.
The next scan or `make gemini-sync` retries it locally with the same record ID.
If the JAR is missing, run `make bin/DynamoDBLocal.jar` before the first scan.

For local catalog refreshes set `CARSCAN_PRICING_API_KEY` to a Google Cloud
Billing API-restricted key. The CLI checks once per active Eastern day until
successful. Without a key it uses saved rates or the published December 25,
2026 standard global Hydrogen rates. The desktop caches the local snapshot in
`var/gemini-prices.json`. Estimates exclude credits, discounts and taxes.
Cached reads are subtracted from ordinary input, and reasoning counts as output.

After deployment, one EventBridge rule runs every six hours at 1 and 7 AM
and PM EST (2 and 8 AM and PM EDT). It checks
[Google list prices](https://docs.cloud.google.com/billing/docs/how-to/get-pricing-information-api)
until one complete snapshot succeeds that Eastern day, and refreshes the Brivo roster
each time. The five-minute heartbeat performs neither operation. Enable
`cloudbilling.googleapis.com` in the Google project and add a Cloud Billing
API-restricted key as the top-level `pricing_api_key` field in the existing
Secrets Manager JSON selected by `GOOGLE_SECRET_ARN`. Preserve the OAuth fields.
Each job reads the current secret. Both refreshes retain previous data on
failure and log the failing service. Prices use the [standard online text and
image SKUs](https://cloud.google.com/skus/sku-groups/gen-ai-gemini-4-hydrogen).
If text and image rates diverge or tiers change, review the estimator before
using new rates.

## Local Gemini plate scanner

The CLI shares the Lambda prompt and response validation in `src/app/gemini.py`.
It requires Make and [uv](https://docs.astral.sh/uv/). The first run downloads
Python 3.13 if needed, the Google Gen AI SDK, Pydantic, and Pillow with HEIF
support into uv's cache. The desktop scanner uses its own environment.
From the repository root, preview the inputs without sending anything to Google.

```sh
make gemini-scan ARGS='--dry-run --plates all_plates.json data'
make gemini-test
```

### Google Cloud setup

The local OAuth client file identifies `visitor-log-468815`. Verify that this is
the intended Basis project and that billing is enabled before enabling inference.
Use a separate project if access or billing needs isolation. Leave the existing
OIDC client and redirect URIs alone. Install the Google Cloud CLI for desktop
authentication. An administrator can run the API enablement step once.

```sh
export GOOGLE_CLOUD_PROJECT=visitor-log-468815
gcloud auth login
gcloud projects describe "$GOOGLE_CLOUD_PROJECT"
gcloud billing projects describe "$GOOGLE_CLOUD_PROJECT"
gcloud services enable aiplatform.googleapis.com --project="$GOOGLE_CLOUD_PROJECT"
```

The desktop account needs `aiplatform.endpoints.predict` and
`serviceusage.services.use` on this project. An administrator can use a custom
role or the broader predefined `roles/aiplatform.user` and
`roles/serviceusage.serviceUsageConsumer` if appropriate. See
[Google's access controls](https://docs.cloud.google.com/gemini/platform/models/access-control).
As the desktop user, choose the authorized account for Application Default
Credentials (ADC). These commands change local ADC for other applications too.
Leave `GOOGLE_APPLICATION_CREDENTIALS` unset when using desktop login.

```sh
gcloud auth application-default login
gcloud auth application-default set-quota-project "$GOOGLE_CLOUD_PROJECT"
make gemini-scan ARGS='data/ma_1pnr43.jpeg'
make gemini-scan ARGS='--plates all_plates.json data/ma_4vn410.jpeg data/ma_evf895.jpeg'
mkdir -p var
make gemini-scan ARGS='--plates all_plates.json data' > var/results.jsonl
```

Use trusted shell
arguments in `ARGS`, quoting paths containing spaces inside the outer quotes.
`--project` overrides `GOOGLE_CLOUD_PROJECT`, the target Google project.
The CLI uses [Gemini Hydrogen](https://docs.cloud.google.com/gemini/platform/models/guides/gemini-4-hydrogen)
on the global endpoint. Each photo is a separate billable request. Check that
global processing is approved for these photos and any roster before use.
Directories are scanned in filename order without recursion. JPEG, PNG, WebP,
HEIC and HEIF files are rotated according to EXIF and re-encoded as JPEG without
original metadata. The CLI uses the same 640 × 480 padded frame and LOW thinking
as the web scanner. Visible details in the entire photo are transmitted.

Omit `--plates` for an independent reading. With it, **every request includes
the roster hints**. The input is a JSON array such as
`[{"plate":"001ABC","state":"MA"},{"plate":"ABC123"}]`. The current Brivo
export lacks states. Only plate and optional two-letter US state or DC are
used. Names and IDs in separate fields are discarded. The parser drops text
from the first opening parenthesis, splits commas, ampersands, slashes,
semicolons and spaced dashes, and removes spaces and hyphens. For older
entries, an unspaced dash separates plates when each part exceeds four
characters excluding spaces. It skips blanks
and unsupported numbers. Inspect free-text fields before use, since short
notes could resemble plates. Hints can bias results. Compare runs with and
without hints before relying on matches.

Each run writes a local HTML report under `var/plates-TIMESTAMP.html` and
prints its path to standard error. Use `--html var/review.html` to choose a
new filename. The timestamped report updates after each photo. When a default
scan finishes, it also replaces `var/plate-review.html` with the complete report.
Dry runs and custom filenames leave that latest report alone.
The browser loads each original file as you scroll and displays it in a
256 × 256 frame. Select a photo to open the original in a new tab. Keep the
files in place relative to the report. HEIC previews require browser support.
Treat the HTML as private because it contains plate numbers and filenames.

Standard output is JSON Lines. A new number can be returned with an unknown
state. An unreadable response and a processing failure are distinct.

```jsonl
{"file":"a.jpg","reading":{"readable":true,"plate":"001ABC","state":null}}
{"file":"b.jpg","reading":{"readable":false,"plate":null,"state":null}}
{"file":"c.jpg","error":"UnidentifiedImageError"}
```

A failed file makes the command exit nonzero after processing the batch.
For HTTP 403 check project access, API enablement and billing. For 404 check
model availability on the global endpoint. Protect the output like the roster.

### AWS Lambda access

Use [Workload Identity Federation for AWS](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-other-clouds)
with a dedicated pool and service account. The following one-time setup is
already configured in `visitor-log-468815`. Do not repeat it on each deployment.
If CloudFormation replaces the execution role, update both the provider
condition and the service account binding, removing access for the old role.
Verify the function's actual execution role name and AWS account first.
Use the role name alone, excluding its IAM path and STS session suffix.

```sh
AWS_ACCOUNT=101576635312
ROLE_NAME=carscan-MyWebFunctionRole-KfBSWh8IV4l7
PROJECT=visitor-log-468815
NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
SA="carscan-inference@$PROJECT.iam.gserviceaccount.com"
gcloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com aiplatform.googleapis.com --project="$PROJECT"
gcloud iam service-accounts create carscan-inference --project="$PROJECT"
gcloud iam workload-identity-pools create carscan-aws --location=global --project="$PROJECT"
gcloud iam workload-identity-pools providers create-aws lambda \
  --project="$PROJECT" --location=global --workload-identity-pool=carscan-aws \
  --account-id="$AWS_ACCOUNT" \
  --attribute-mapping="google.subject=assertion.arn,attribute.role=assertion.arn.extract('assumed-role/{role}/')" \
  --attribute-condition="assertion.arn.startsWith('arn:aws:sts::${AWS_ACCOUNT}:assumed-role/${ROLE_NAME}/')"
gcloud iam service-accounts add-iam-policy-binding "$SA" --project="$PROJECT" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/projects/$NUMBER/locations/global/workloadIdentityPools/carscan-aws/attribute.role/$ROLE_NAME"
gcloud iam roles create carscanPredict --project="$PROJECT" \
  --title="CarScan inference" --permissions=aiplatform.endpoints.predict --stage=GA
gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" \
  --role="projects/$PROJECT/roles/carscanPredict"
gcloud iam workload-identity-pools create-cred-config \
  "projects/$NUMBER/locations/global/workloadIdentityPools/carscan-aws/providers/lambda" \
  --aws --service-account="$SA" --output-file=src/aws-google.wif
```

SAM packages the nonsecret external-account configuration. The template
sets `GOOGLE_APPLICATION_CREDENTIALS` to `/var/task/aws-google.wif`
and `GOOGLE_CLOUD_PROJECT` to the target project ID. ADC uses Lambda's temporary
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` and
`AWS_REGION` to establish the role identity. Never copy static keys into the
function. Allow outbound HTTPS to Google STS, IAM Credentials and the model API.
Verify from the actual Lambda role with an approved test image and confirm an
unrelated role cannot impersonate the service account before rollout.

## Local plate-cropping experiment

On a Mac with the desktop prerequisites, run `make crop-experiment` to process
`var/uploads` and `var/test-images` locally. The first run uses uv to fetch
NumPy and ONNX Runtime and downloads the checksum-pinned
[YOLOv9 tiny 640 plate detector](https://github.com/ankandrew/open-image-models/releases/tag/assets).
Open `var/crop-experiment/640x480/detection.html` to inspect the full frames and crops.
Keep that directory private. It contains vehicle photos and may include people.
No Gemini requests are made by default. Run `make crop-test` for offline tests.

The experiment preserves originals and writes a metadata-free 640 × 480 JPEG
under `var/crop-experiment/640x480/<source-hash>/full.jpg`. Each photo is
oriented upright and scaled down to fit, with gray padding where needed.
Detection, cropping and full-frame Gemini trials all use this saved copy.
The original high-resolution experiment and its cached responses stay separate.

The detector pads the frame to 640 × 640. A single detection at confidence
0.60 or higher gets 25% padding per side on the 640 × 480 frame.
A second candidate at 0.25 or higher, weak detections
and crops smaller than 48 by 16 pixels use the full frame. Detection timings
exclude initial decoding and model loading. Identical files count once.

Only with approval for billable transfers to Vertex AI, use
`make crop-experiment ARGS="--project $GOOGLE_CLOUD_PROJECT --plates all_plates.json"`.
This sends **all full frames** as controls, including unrelated photos, plus
accepted crops, each with LOW and HIGH thinking. Omit `--plates` to omit hints.
Use `--limit N` for a pilot or `--workers 1` for sequential timing (default 4).
The dashboard in `var/crop-experiment/640x480/comparison.html` compares complete pairs,
reuses full results on fallback and adds local detection time to crop modes.
SDK time includes the network. Costs use saved or fallback prices. Calls
are metered in desktop DynamoDB Local. Successful calls are reused on resume
for the same project, prompt, model and inputs. Move the experiment directory
aside before changing preprocessing or running independent replicates.

For optional scoring, supply `var/crop-experiment/labels.json` keyed by photo
directory ID with values like `{"plate":"001ABC","state":"MA"}`. Leave uncertain
images unlabeled. Use `--results` with the printed trial directory to rebuild
the comparison offline. Readable counts alone do not establish accuracy.

## Scan retention

Manual and photo scans expire five calendar years after entry or upload in UTC.
February 29 becomes February 28 at the same time. DynamoDB TTL uses numeric
epoch seconds in `expires_at` on `cala-garage-scans`. The original job key
anchors retries. History, status and image links exclude expired scans while
DynamoDB deletion is pending. Roster and usage data have no scan TTL.

With Basis SSO, run `make AWS_REGION=us-east-2 scan-retention` to preview
legacy rows. Review invalid and overdue counts before running
`make AWS_REGION=us-east-2 scan-retention ARGS=--apply`. This fills only
missing future expirations, conditional on an unchanged timestamp. Review
overdue or invalid records separately. Repeat after deploying the writer to
catch intervening scans. Verify TTL is enabled on `expires_at` separately.

S3 expires uploads after 365 days, so older history can outlive its photo.
Deleting a scan manually removes its linked image and history sooner.
Scan retention does not manage independent dataset copies.
