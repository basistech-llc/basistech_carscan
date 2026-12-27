# CarScan architecture

CarScan reads a license plate from a phone photo and shows whose car it is.
It runs as one AWS Lambda function behind an API Gateway HTTP API. Gemini 4
Hydrogen on Vertex AI reads the photo. The owner comes from a saved copy of
the Brivo roster, so lookups continue while Brivo is down.

Setup, commands and operating procedures are in the [README](README.md).
Open problems are tracked in [GitHub issues](https://github.com/basistech-llc/basistech_carscan/issues).

## Overview

```
Phone or desktop browser
    │
    ├─→ API Gateway ─→ Lambda (main.py)
    │                    ├─→ public pages, sign-in with Google
    │                    └─→ /api/* (carscan.py) ─→ DynamoDB
    │
    └─→ S3 uploads/ (presigned POST)
             │
             └─→ EventBridge ─→ Lambda ─→ Gemini reads the plate
                                       ─→ DynamoDB: match roster, save result

EventBridge schedules ─→ Lambda ─→ every six hours: Brivo roster, Google prices
                                ─→ every five minutes: keep warm and prepare sign-in
```

| File | Purpose |
| --- | --- |
| `src/app/main.py` | Lambda entry point, pages, sign-in routes, session check |
| `src/app/carscan.py` | `/api` routes, photo processing, roster refresh |
| `src/app/plates.py` | Plate parsing, field repair, roster size check |
| `src/app/brivo.py` | Brivo client and roster download |
| `src/app/gemini.py` | Prompt, model call and validated reading |
| `src/app/usage.py` | Gemini usage records and price estimates |
| `src/app/audit.py` | Operator audit log |
| `src/app/retention.py` | Five-year expiry of scan history |
| `src/app/oidc.py` | Google sign-in |
| `src/app/static/camera.js` | Camera, upload, history, roster and usage tabs |

## Routes

`lambda_handler` sends S3 events to `handle_s3_event`, the six-hour schedule
to `refresh_carscan`, and everything else to the HTTP router.

| Route | Sign-in | Purpose |
| --- | --- | --- |
| `GET /` | No | Sign-in page, or the scanner when signed in |
| `GET /auth/login`, `/auth/callback`, `/auth/logout` | No | Google sign-in and sign-out |
| `GET /ver`, `/version` | No | Release details as text, version as JSON |
| `GET /static/...` | No | JavaScript, styles and icon. These requests are not logged |
| `GET /api/upload-url` | Yes | Presigned S3 POST and job ID |
| `GET /api/status?job_id=` | Yes | Result of one photo scan |
| `GET /api/history` | Yes | The signed-in user's scans |
| `DELETE /api/scan` | Yes | Delete one scan and its photo |
| `GET /api/image-url` | Yes | Temporary link to a scan photo |
| `GET` or `POST /api/all-plates` | Yes | Roster plates and names, optionally filtered by a POSTed query, with the refresh time |
| `POST /api/manual` | Yes | Look up a typed plate |
| `GET /api/usage?period=30d\|6m` | Yes | Gemini calls and estimated cost |

## Scanning a photo

1. The browser fits the photo into a 640 × 480 JPEG, requests a presigned POST,
   and uploads directly to S3. It then polls `/api/status` for up to 65 seconds.
2. EventBridge delivers the upload to Lambda. A conditional DynamoDB write
   claims the job, so duplicate events do not repeat it. Another delivery can
   take over a claim after 60 seconds.
3. Lambda sends the photo and the roster's plate numbers, without names, to
   Gemini. Credentials come from AWS through workload identity federation.
4. The plate must match exactly one roster owner after normalization. The
   number that was read is never replaced by a similar registered one.
5. The result is saved under the original job ID. A readable plate also
   renames the photo to include the plate and the uploader.

A typed plate skips S3 and Gemini. The server keeps its letters and digits,
drops everything else, and accepts 1 to 10 characters.

## Browser behavior

- The scanner prefers the rear camera. A device without a camera shows only
  library upload and manual entry. Blocked, busy and other camera failures
  each show their own message in the page.
- If the camera stopped in the background, CarScan reloads on return. While a
  photo is being chosen, a scan is running or a typed plate has not been looked
  up, it restarts just the camera so the user keeps their work.
- The roster and usage tables scroll sideways on narrow screens. The roster's
  heading row stays in view.
- A photo that cannot be shown reads "Not available". S3 deletes photos after
  a year, while history lasts five.

## When something fails

| Failure | What happens |
| --- | --- |
| Brivo sign-in | Retries after 5, 10, 30 and 60 seconds, then gives up until the next refresh. Rejected credentials are not retried, to avoid locking the account |
| Brivo read | Each request is retried up to twice. The saved roster stays until a complete download succeeds |
| Bad Brivo record | Missing fields become empty. Records without a usable ID or detail are skipped and logged without personal data |
| Roster loses over half its cars | The refresh is rejected and the saved roster stays. After checking Brivo, an operator can accept it with `make brivo-refresh ARGS=--accept-smaller` |
| No successful refresh for three days | A red banner on every tab gives the date of the last update |
| Gemini | Temporary transport and service failures, and incomplete or invalid answers, get up to three retries, one second apart. A 50-second budget from the job claim limits request timeouts and whether another attempt can start. Each attempt records usage when DynamoDB is available |
| Google sign-in unavailable | HTTP requests initialize sign-in on demand. Discovery outages and temporary token or key service failures return a 503 page. The heartbeat initializes sign-in in advance. Uploads and roster refreshes skip it. Failed sign-ins log the HTTP status and standard OAuth error code only |
| Google price list | Previous prices stay in use |

A refresh reads each Brivo user separately and takes about three minutes. The
Lambda timeout is eight minutes to allow for that and the sign-in retries.

## Stored data

**DynamoDB `cala-garage-scans`** has partition key `user_email` and sort key `sk`.

| Partition | Sort key | Contents |
| --- | --- | --- |
| Uploader's email | `job#uploads/...` or `job#manual/...` | A scan. Expires five years after capture through `expires_at` |
| `plates` | `plates` | The roster and the time of its last refresh |
| `llm#gemini` | `call#<time>#<id>` | Time, tokens and cost of one Gemini attempt |
| `llm#gemini` | `prices` | The current price snapshot |

**DynamoDB `carscan-audit-log`** has partition key `month` and sort key
`event_id`. Lambda can only add rows. Operators read it with `make log`.

**S3 bucket** holds photos under `uploads/`.

**Secrets Manager** holds two JSON secrets. The Google secret contains the
OAuth client and, as a separate top-level field, `pricing_api_key`. The other
contains the Brivo credentials.

## Sign-in and access

- Google OIDC with PKCE. The signed `state` value expires and protects the
  callback against forgery. Only verified accounts in the domains listed in
  `src/app/constants.py` are accepted.
- The `user_session` cookie is signed, HTTP-only, SameSite=Lax and lasts seven
  days. Its key derives from the OAuth configuration, so changing the client or
  its secret signs everyone out. Changing `pricing_api_key` does not.
- `state` and the cookie use `itsdangerous` rather than JWT because it handles
  signing and expiry directly.
- Application logs omit photo contents, scan results and sign-in email addresses.
  The separate audit table records actors and lookups.

## Deployment

`template.yaml` is the deployed AWS SAM template: Python 3.13 on ARM64 in
`us-east-2`, with the domain, certificate, API, function, schedules and upload
rule. `samconfig.toml` supplies its parameters. Production logs at INFO.

| Variable | Contents |
| --- | --- |
| `LOG_LEVEL` | Logging level |
| `TABLE_NAME`, `BUCKET_NAME` | Scan table and photo bucket |
| `GOOGLE_SECRET_ARN`, `BRIVO_SECRET_ARN` | Secrets described above |
| `GOOGLE_CLOUD_PROJECT` | Project billed for Gemini |
| `GOOGLE_APPLICATION_CREDENTIALS` | Federation settings, `aws-google.wif`. Contains no key |

The template does not manage the tables, bucket or log group. These settings
were made directly in AWS and must be repeated if those resources are recreated:

- Point-in-time recovery on both tables, covering the last 7 days.
- Log retention of 60 days on the function's log group.
- TTL on `expires_at` in both tables.
- EventBridge notifications and 365-day expiry of `uploads/` on the bucket.

## Tests

`make check` runs the linters, Python tests and JavaScript tests. Python tests
use DynamoDB Local and MinIO rather than mocks. A local identity provider
stands in for Google sign-in, and local HTTP servers for Brivo and Gemini.
JavaScript tests load the real page in jsdom. Real cameras need a device.
