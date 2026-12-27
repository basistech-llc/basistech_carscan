"""Tests for CarScan Lambda functions."""

import base64
from datetime import date, datetime, timedelta, timezone
from contextlib import contextmanager
import json
import time
import uuid
from pathlib import Path
import os
import platform

from http.server import HTTPServer, BaseHTTPRequestHandler
from threading import Thread
from google import genai
from google.oauth2.credentials import Credentials
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError, BotoCoreError

import conftest as conftest_module
from conftest import http_event as _http_event
from app import audit, carscan, gemini, main, retention
from app.carscan import s3_client, table
from app.main import workspace_email, COOKIE_SALT as APP_COOKIE_SALT, lambda_handler, logger
from app.oidc import OIDC_STATE_SALT as APP_OIDC_SALT

PLATES_FAKE = Path(__file__).parent.parent / "data" / "plates_fake.json"


def test_conftest_salts_match_app():
    """Conftest salt constants must match app so test cookies and OIDC state verify."""
    assert conftest_module.COOKIE_SALT == APP_COOKIE_SALT, "conftest.COOKIE_SALT must match app.main.COOKIE_SALT"
    assert conftest_module.OIDC_STATE_SALT == APP_OIDC_SALT, "conftest.OIDC_STATE_SALT must match app.oidc.OIDC_STATE_SALT"


def test_public_version_report(tmp_path, monkeypatch):
    """The public report uses the packaged commit and actual runtime across DST."""
    metadata = tmp_path / "release.json"
    monkeypatch.setattr(main, "RELEASE_FILE", metadata)
    event = _http_event("GET", "/ver")
    assert "Deployed n/a" in lambda_handler(event, {})["body"]
    commit = "abc12345" * 5
    metadata.write_text(json.dumps({"commit": commit, "committed_at": "2026-07-02T01:22:33+00:00",
                                    "deployed_at": "2026-12-26T16:17:39Z"}))
    response = lambda_handler(event, {})
    assert response["statusCode"] == 200
    assert response["headers"]["Cache-Control"] == "no-store"
    assert response["body"].splitlines() == [
        f"CarScan {main.__version__}", f"Python {platform.python_version()}", f"Git commit {commit}",
        "Committed 2026-07-01 21:22:33 EDT", "Deployed 2026-12-26 11:17:39 EST"]
    legacy = lambda_handler(_http_event("GET", "/version"), {})
    assert json.loads(legacy["body"]) == {"version": main.__version__, "DEPLOYMENT_TIMESTAMP": "2026-12-26T16:17:39+00:00"}


def test_session_lifetime():
    """Exercise signed cookies from just inside and outside the seven-day limit."""
    for age, status in [(604740, 200), (604801, 401)]:
        signed = conftest_module.signed_user_session("week@basistech.com", age=age)
        request = _http_event("GET", "/api/history", {"Cookie": f"user_session={signed}"})
        assert lambda_handler(request, {})["statusCode"] == status


def test_get_root_without_cookie_returns_landing():
    """GET / without user_session cookie returns landing page (200 HTML)."""
    ev = _http_event("GET", "/")
    ev["pathParameters"] = {"proxy": ""}  # API Gateway proxy+ sends this for /
    response = lambda_handler(ev, {})
    assert response["statusCode"] == 200
    assert "text/html" in response.get("headers", {}).get("contentType", response.get("headers", {}).get("Content-Type", ""))
    body = response.get("body", "")
    if response.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    assert "landing" in body.lower() or "Google" in body or "Login" in body


def test_get_hello_without_cookie_returns_json():
    """GET /hello without cookie returns Hello world JSON (no auth required)."""
    ev = _http_event("GET", "/hello")
    ev["pathParameters"] = {"proxy": "hello"}
    response = lambda_handler(ev, {})
    assert response["statusCode"] == 200
    body = response.get("body", "")
    if response.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    data = json.loads(body)
    assert data.get("message") == "Hello world!"


def test_get_style_without_cookie_returns_json():
    """GET /static/style.css without cookie."""
    ev = _http_event("GET", "/static/style.css")
    ev["pathParameters"] = {"proxy": "static/style.css"}
    response = lambda_handler(ev, {})
    assert response["statusCode"] == 200
    body = response.get("body", "")
    if response.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    assert "/* style.css */" in body


def test_auth_middleware_denial(api_event):
    """Verify that requests without a cookie are rejected with 401."""
    api_event["headers"] = {}  # Remove auth
    api_event["routeKey"] = "GET /api/history"
    api_event["rawPath"] = "/api/history"
    api_event["requestContext"]["routeKey"] = "GET /api/history"
    api_event["requestContext"]["http"]["method"] = "GET"
    api_event["requestContext"]["http"]["path"] = "/api/history"
    response = lambda_handler(api_event, {})
    assert response["statusCode"] == 401
    assert "Unauthorized" in response["body"]


def test_upload_url_generation(api_event):
    """Verify that the upload-url route returns a job_id and presigned data."""
    api_event["routeKey"] = "GET /api/upload-url"
    api_event["rawPath"] = "/api/upload-url"
    api_event["requestContext"]["routeKey"] = "GET /api/upload-url"
    api_event["requestContext"]["http"]["method"] = "GET"
    api_event["requestContext"]["http"]["path"] = "/api/upload-url"
    response = lambda_handler(api_event, {})
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert "job_id" in body
    assert "presigned" in body


def test_async_s3_handler(s3_event):
    """Verify the background S3 event processing logic.

    - With CARSCAN_MOCK_S3_TEST=1 or CI=true: uses mocks (no MinIO/DynamoDB). Use this
      in Cursor or CI so the test runs without local services.
    - With AWS_REGION=local and no mock env: uses real MinIO and DynamoDB Local.
    - Otherwise: skipped (avoids hitting real AWS or unreachable localhost).
    """
    bucket = s3_event["detail"]["bucket"]["name"]
    key    = s3_event["detail"]["object"]["key"]
    email = f"test-{str(uuid.uuid4())}@example.com"
    key = f"uploads/{time.time_ns() // 1_000_000}-{carscan.uploader_name(email)}.jpg"
    s3_event["detail"]["object"]["key"] = key

    try:
        s3_client.put_object( Bucket=bucket,
                              Key=key,
                              Body=b"fake image data",
                              Metadata={"user": email} )
    except (ClientError, BotoCoreError):
        # We use .get() so the logger doesn't crash if a variable is missing
        env_info = {
            "AWS_REGION": os.environ.get("AWS_REGION"),
            "AWS_PROFILE": os.environ.get("AWS_PROFILE"),
            "AWS_ENDPOINT_URL_S3": os.environ.get("AWS_ENDPOINT_URL_S3"),
        }
        logger.error("Region: %s",s3_client.meta.region_name)
        logger.error("Endpoint: %s",s3_client.meta.endpoint_url)
        logger.exception(
            f"AWS S3 PutObject failed. Environment context: {env_info}"
        )
        raise

    lambda_handler(s3_event, {})

    response = table.query( KeyConditionExpression=Key("user_email").eq(email),
                            ScanIndexForward=False,
                            Limit=1 )
    items = response.get("Items", [])
    assert items[0]["image_key"] == key and items[0]["plate"] is None
    assert items[0]["result"] == "Scan failed"
    s3_client.delete_object(Bucket=bucket, Key=key)
    table.delete_item(Key={"user_email": email, "sk": f"job#{key}"})


def test_canonicalize_brivo_plates():
    plates = json.loads(PLATES_FAKE.read_text())
    cplates = carscan.canonicalize_brivo_plates(plates)
    assert len(plates) <= len(cplates)
    assert all( ( len(cplate['plate']) in [6,7] for cplate in cplates ) )


def test_roster_and_hints_agree_on_mixed_fields():
    field = "ABC123/xyz789; ABC 123, KE-123 & ABC123 - JKL789 (note)"
    person = {"firstName": "Sam", "lastName": "Lee", "id": 12, "plate": field}
    roster = carscan.canonicalize_brivo_plates([person, {**person, "plate": "ABC123"}])
    hints, skipped = gemini.normalize([gemini.Hint(plate=field)])
    assert not skipped
    assert {hint.plate for hint in hints} == {"ABC123", "XYZ789", "KE123", "JKL789"}
    assert roster == [{"plate": number, "name": "Sam Lee"} for number in sorted({h.plate for h in hints})]
    assert carscan.roster_name("ABC123", roster) == "Sam Lee"
    # Equal names cannot disambiguate two different Brivo accounts.
    roster = carscan.canonicalize_brivo_plates([person, {**person, "id": 13, "plate": "ABC123"}])
    assert carscan.roster_name("ABC123", roster) == "Multiple roster matches"


def test_all_plates_api_mocked(api_event):
    """GET /api/all-plates returns mocked data from data/plates_fake.json (no DynamoDB)."""
    from unittest.mock import patch # pylint: disable=import-outside-toplevel

    plates = json.loads(PLATES_FAKE.read_text())
    fake = carscan.canonicalize_brivo_plates(plates)
    with patch.object(carscan, "roster_snapshot", return_value=(fake, 1700000000)):
        ev = _http_event("GET", "/api/all-plates")
        ev["headers"] = api_event["headers"]
        ev["routeKey"] = "GET /api/all-plates"
        ev["rawPath"] = "/api/all-plates"
        ev["requestContext"]["routeKey"] = "GET /api/all-plates"
        ev["requestContext"]["http"]["method"] = "GET"
        ev["requestContext"]["http"]["path"] = "/api/all-plates"
        response = lambda_handler(ev, {})
        search = _http_event("POST", "/api/all-plates", api_event["headers"])
        term = fake[0]["plate"].lower()
        search["body"] = json.dumps({"query": term})
        filtered = lambda_handler(search, {})
        assert filtered["headers"]["Last-Modified"] == response["headers"]["Last-Modified"]
        assert json.loads(filtered["body"]) == [row for row in fake if term in row["plate"].lower()
                                                or term in row["name"].lower()]
    assert response["statusCode"] == 200
    assert response["headers"]["Last-Modified"] == "Tue, 14 Nov 2023 22:13:20 GMT"
    body = json.loads(response["body"])
    assert isinstance(body, list)
    assert len(body) > 0
    assert all("plate" in row and "name" in row for row in body)


def test_history_api_returns_user_scans(api_event):
    """GET /api/history returns scans for the authenticated user.

    Uses local DynamoDB. Inserts test items then verifies history returns them
    with correct shape (plate, result, timestamp, image_key, status).
    """
    user = "test@basistech.com"
    now = int(time.time())
    items_to_insert = [
        {
            "user_email": user,
            "sk": "job#uploads/1000-test.jpg",
            "plate": "ABC123",
            "result": {"firstName": "Jane", "lastName": "Doe"},
            "timestamp": now,
            "image_key": "uploads/1000-test.jpg",
        },
        {
            "user_email": user,
            "sk": "job#uploads/1001-test.jpg",
            "plate": None,
            "result": None,
            "timestamp": now - 100,
            "image_key": "uploads/1001-test.jpg",
        },
        {
            "user_email": user,
            "sk": "job#manual/2000",
            "plate": "NOT_FOUND",
            "result": None,
            "timestamp": now - 200,
            "image_key": "manual",
        },
    ]
    for item in items_to_insert:
        table.put_item(Item=item)

    ev = _http_event("GET", "/api/history")
    ev["headers"] = api_event["headers"]
    ev["routeKey"] = "GET /api/history"
    ev["rawPath"] = "/api/history"
    ev["requestContext"]["routeKey"] = "GET /api/history"
    ev["requestContext"]["http"]["method"] = "GET"
    ev["requestContext"]["http"]["path"] = "/api/history"
    response = lambda_handler(ev, {})

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert isinstance(body, list)
    assert len(body) >= 3

    by_sk = {it["sk"]: it for it in body}
    assert "job#uploads/1000-test.jpg" in by_sk
    assert "job#uploads/1001-test.jpg" in by_sk
    assert "job#manual/2000" in by_sk

    it1 = by_sk["job#uploads/1000-test.jpg"]
    assert it1["plate"] == "ABC123"
    assert it1["result"] == {"firstName": "Jane", "lastName": "Doe"}
    assert "timestamp" in it1
    assert it1["image_key"] == "uploads/1000-test.jpg"
    assert it1["status"] == "complete"

    it2 = by_sk["job#uploads/1001-test.jpg"]
    assert it2["plate"] is None
    assert it2["result"] is None
    assert it2["status"] == "complete"

    it3 = by_sk["job#manual/2000"]
    assert it3["plate"] == "NOT_FOUND"
    assert it3["result"] is None
    assert it3["image_key"] == "manual"
    assert it3["status"] == "manual"


def test_delete_scan_api(api_event):
    """DELETE /api/scan deletes DynamoDB entry and S3 object (if present)."""
    user = "test@basistech.com"
    now = int(time.time())
    sk = "job#manual/delete-test"
    table.put_item(Item={
        "user_email": user,
        "sk": sk,
        "plate": "DEL123",
        "result": None,
        "timestamp": now,
        "image_key": "manual",
    })

    ev = _http_event("DELETE", "/api/scan")
    ev["headers"] = api_event["headers"]
    ev["routeKey"] = "DELETE /api/scan"
    ev["rawPath"] = "/api/scan"
    ev["rawQueryString"] = f"sk={sk.replace('#', '%23')}"
    ev["queryStringParameters"] = {"sk": sk}
    ev["requestContext"]["routeKey"] = "DELETE /api/scan"
    ev["requestContext"]["http"]["method"] = "DELETE"
    ev["requestContext"]["http"]["path"] = "/api/scan"
    response = lambda_handler(ev, {})

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body.get("deleted") is True

    resp = table.get_item(Key={"user_email": user, "sk": sk})
    assert resp.get("Item") is None


def test_workspace_access(api_event):
    claims = {"email": "person@basistech.com", "email_verified": True, "hd": "basistech.com"}
    assert workspace_email(claims) == claims["email"]
    for wrong in [{"hd": None}, {"hd": "example.org"}, {"email_verified": False},
                  {"email": "person@sub.basistech.com"}, {"email": "a@evilbasistech.com"}]:
        assert workspace_email({**claims, **wrong}) is None
    signed = conftest_module.signed_user_session("user@example.org")
    api_event["headers"] = {"Cookie": f"user_session={signed}"}
    assert lambda_handler(api_event, {})["statusCode"] == 401


def test_plate_without_roster_match():
    roster = [{"plate": "1PNR48", "name": "Neighbor"}]
    assert carscan.roster_name("1PNR43", roster) == "Not in roster"
    roster.append({"plate": "1pnr 43", "name": "Exact"})
    assert carscan.roster_name("1PNR43", roster) == "Exact"


@contextmanager
def fake_gemini(reading, response_id, statuses=()):
    """Yield a real SDK client and the request bodies its loopback server receives.
    Any statuses are returned as errors first, one per request."""
    requests = []
    failures = list(statuses)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.rfile.read(int(self.headers["Content-Length"])))
            if failures:
                self.send_response(failures.pop(0))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"responseId": response_id, "candidates": [{
                "finishReason": "STOP", "content": {"role": "model", "parts": [{"text": json.dumps(reading)}]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 10}}).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with genai.Client(vertexai=True, project="offline", location="global",
                              credentials=Credentials("offline"),
                              http_options=genai.types.HttpOptions(timeout=3000,
                                  base_url=f"http://127.0.0.1:{server.server_port}")) as client:
                yield client, requests
        finally:
            server.shutdown()


def delete_usage(response_id):
    """Remove and return the usage records written for one fake response."""
    records = table.query(KeyConditionExpression=Key("user_email").eq("llm#gemini"), ConsistentRead=True)
    rows = [row for row in records["Items"] if row.get("response_id") == response_id]
    for row in rows:
        table.delete_item(Key={"user_email": row["user_email"], "sk": row["sk"]})
    return rows


def test_interrupted_scan_is_taken_over():
    """A redelivery leaves a live claim alone, but finishes one whose attempt died."""
    bucket = os.environ["TEST_BUCKET"]
    user = f"takeover-{uuid.uuid4().hex}@basistech.com"
    now = int(time.time())
    key = f"uploads/{time.time_ns() // 1_000_000}-{carscan.uploader_name(user)}.jpg"
    job = {"user_email": user, "sk": f"job#{key}"}
    etag = s3_client.put_object(Bucket=bucket, Key=key, Body=b"photo", Metadata={"user": user})["ETag"]
    event = {"bucket": {"name": bucket}, "object": {"key": key, "etag": etag}}
    claim = {**job, "image_key": key, "source_etag": etag, "processing": True, "plate": None, "result": "Processing"}
    image_key = key
    try:
        # The state is outside the US, which must not discard the plate.
        with fake_gemini({"plate": "ABCD123", "state": "ON", "readable": True}, key) as (client, requests):
            table.put_item(Item={**claim, "timestamp": now - 5})
            carscan.handle_s3_event(event, client)
            assert not requests and table.get_item(Key=job)["Item"]["processing"]
            table.put_item(Item={**claim, "timestamp": now - 600})
            carscan.handle_s3_event(event, client)
            assert len(requests) == 1
        item = table.get_item(Key=job, ConsistentRead=True)["Item"]
        image_key = item["image_key"]
        assert item["plate"] == "ABCD123" and item["state"] is None and "processing" not in item
        assert item["timestamp"] >= now
        assert item["expires_at"] == retention.expiration(int(key[8:18]))
    finally:
        assert len(delete_usage(key)) == 1
        table.delete_item(Key=job)
        for path in (key, image_key):
            s3_client.delete_object(Bucket=bucket, Key=path)


def test_scan_deleted_during_rename_leaves_no_photo():
    """Finish a rename whose job is already gone, as when the user deletes it midway."""
    bucket = os.environ["TEST_BUCKET"]
    user = f"deleted-{uuid.uuid4().hex}@basistech.com"
    stamp = time.time_ns() // 1_000_000
    key = f"uploads/{stamp}-{carscan.uploader_name(user)}.jpg"
    etag = s3_client.put_object(Bucket=bucket, Key=key, Body=b"photo", Metadata={"user": user})["ETag"]
    carscan.finish_upload(bucket, key, {"user_email": user, "source_etag": etag, "plate": "ABC123", "image_key": key})
    assert not s3_client.list_objects_v2(Bucket=bucket, Prefix=f"uploads/{stamp}-")["KeyCount"]


def test_delete_follows_rename_after_read():
    """The delete handler read the old key just before the rename committed."""
    bucket = os.environ["TEST_BUCKET"]
    user = f"rename-{uuid.uuid4().hex}@basistech.com"
    stamp = time.time_ns() // 1_000_000
    key = f"uploads/{stamp}-{carscan.uploader_name(user)}.jpg"
    etag = s3_client.put_object(Bucket=bucket, Key=key, Body=b"photo", Metadata={"user": user})["ETag"]
    job = {"user_email": user, "sk": f"job#{key}"}
    stale = {**job, "image_key": key, "source_etag": etag, "plate": "ABC123"}
    table.put_item(Item=stale)
    carscan.finish_upload(bucket, key, stale)
    assert table.get_item(Key=job, ConsistentRead=True)["Item"]["image_key"] != key
    carscan.delete_scan_item(bucket, stale)
    assert "Item" not in table.get_item(Key=job, ConsistentRead=True)
    assert not s3_client.list_objects_v2(Bucket=bucket, Prefix=f"uploads/{stamp}-")["KeyCount"]


def test_delete_renamed_scan_with_missing_source():
    """MinIO accepts a missing conditional target. Supply the AWS error for that request only."""
    bucket = os.environ["TEST_BUCKET"]
    user = f"missing-{uuid.uuid4().hex}@basistech.com"
    key = f"uploads/{time.time_ns()}-{carscan.uploader_name(user)}.jpg"
    destination = key.replace("-", "-ABC123-", 1)
    job = {"user_email": user, "sk": f"job#{key}"}
    etag = s3_client.put_object(Bucket=bucket, Key=destination, Body=b"photo")["ETag"]
    item = {**job, "image_key": destination, "source_etag": etag}
    table.put_item(Item=item)
    missing = []

    def missing_original(params, **_kwargs):
        if params["Key"] == key and params.get("IfMatch") == etag:
            missing.append(key)
            raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                              "DeleteObject")

    event = "before-parameter-build.s3.DeleteObject"
    s3_client.meta.events.register(event, missing_original)
    try:
        carscan.delete_scan_item(bucket, item)
        assert missing == [key]
        assert "Item" not in table.get_item(Key=job, ConsistentRead=True)
        assert not s3_client.list_objects_v2(Bucket=bucket, Prefix=destination)["KeyCount"]
    finally:
        s3_client.meta.events.unregister(event, missing_original)
        table.delete_item(Key=job)
        s3_client.delete_object(Bucket=bucket, Key=destination)


def test_metering_failure_keeps_scanning(monkeypatch):
    """Use a table that really does not exist, so both metering calls fail."""
    from app import usage  # pylint: disable=import-outside-toplevel
    monkeypatch.setattr(carscan, "table", carscan.dynamodb.Table("missing-table"))
    rates = carscan.scan_rates()
    assert rates == usage.Rates()
    carscan.save_call(usage.Call(rates=rates))


def test_history_merges_manual_entries(api_event):
    """Many uploads must not hide a newer manual entry."""
    user = f"history-{uuid.uuid4().hex}@basistech.com"
    now = int(time.time())
    rows = [{"user_email": user, "sk": f"job#uploads/{(now - 100 + n) * 1000}-x.jpg", "plate": "OLD",
             "timestamp": now - 100 + n, "image_key": "x"} for n in range(50)]
    rows.append({"user_email": user, "sk": f"job#manual/{now}", "plate": "NEW", "timestamp": now, "image_key": "manual"})
    try:
        with table.batch_writer() as batch:
            for row in rows:
                batch.put_item(Item=row)
        api_event["headers"] = {"Cookie": f"user_session={conftest_module.signed_user_session(user)}"}
        body = json.loads(lambda_handler(api_event, {})["body"])
        assert len(body) == 50 and body[0]["plate"] == "NEW"
        stamps = [row["timestamp"] for row in body]
        assert stamps == sorted(stamps, reverse=True)
    finally:
        with table.batch_writer() as batch:
            for row in rows:
                batch.delete_item(Key={"user_email": user, "sk": row["sk"]})


def test_renamed_upload(api_event):
    """Follow the stable job through a retry, an authenticated read and deletion."""
    bucket = os.environ["TEST_BUCKET"]
    stamp = time.time_ns() // 1_000_000
    key = f"uploads/{stamp}-test.jpg"
    dest = f"uploads/{stamp}-001ABC-test.jpg"
    user = "test@basistech.com"
    job = {"user_email": user, "sk": f"job#{key}"}
    image = b"test image"
    etag = s3_client.put_object(Bucket=bucket, Key=key, Body=image, Metadata={"user": user})["ETag"]
    event = {"bucket": {"name": bucket}, "object": {"key": key, "etag": etag}}
    try:
        with fake_gemini({"plate": "001ABC", "state": "MA", "readable": True}, key) as (client, requests):
            carscan.handle_s3_event(event, client)
        assert len(requests) == 1 and base64.b64encode(image) in requests[0]
        assert json.loads(requests[0])["generationConfig"]["thinkingConfig"]["thinking_level"] == "LOW"
        assert user.encode() not in requests[0]
        usage, = delete_usage(key)
        assert usage["outcome"] == "ok" and usage["estimated_usd"] > 0
        item = table.get_item(Key=job, ConsistentRead=True)["Item"]
        assert item["image_key"] == dest and item["plate"] == "001ABC" and item["state"] == "MA"
        assert s3_client.get_object(Bucket=bucket, Key=dest)["Body"].read() == image
        assert not s3_client.list_objects_v2(Bucket=bucket, Prefix=key)["KeyCount"]
        carscan.handle_s3_event({"bucket": {"name": bucket}, "object": {"key": key}})
        carscan.handle_s3_event({"bucket": {"name": bucket}, "object": {"key": dest},
                                 "reason": "CopyObject"})
        carscan.handle_s3_event({"bucket": {"name": bucket}, "object": {"key": dest}})
        assert "Item" not in table.get_item(Key={"user_email": user, "sk": f"job#{dest}"})
        # A retry after a successful copy but before DynamoDB switched keys.
        s3_client.put_object(Bucket=bucket, Key=key, Body=image, Metadata={"user": user})
        item["image_key"] = key
        table.put_item(Item=item)
        carscan.handle_s3_event({"bucket": {"name": bucket}, "object": {"key": key}})
        assert table.get_item(Key=job, ConsistentRead=True)["Item"]["image_key"] == dest
        assert not s3_client.list_objects_v2(Bucket=bucket, Prefix=key)["KeyCount"]
        event = _http_event("GET", "/api/image-url", api_event["headers"])
        event["queryStringParameters"] = {"key": key}
        response = lambda_handler(event, {})
        assert dest in json.loads(response["body"])["url"]
        event = _http_event("DELETE", "/api/scan", api_event["headers"])
        event["queryStringParameters"] = {"sk": job["sk"]}
        assert lambda_handler(event, {})["statusCode"] == 200
        assert not s3_client.list_objects_v2(Bucket=bucket, Prefix=dest)["KeyCount"]
        assert "Item" not in table.get_item(Key=job)
        entries = carscan.dynamodb.Table(audit.TABLE).query(
            KeyConditionExpression=Key(audit.MONTH).eq(time.strftime("%Y-%m", time.gmtime())))
        photo, = [row for row in entries["Items"] if row.get("scan_id") == job["sk"] and row["action"] == "photo"]
        assert photo["actor"] == user and photo["query"] == "001ABC"
    finally:
        table.delete_item(Key=job)
        for path in (key, dest):
            s3_client.delete_object(Bucket=bucket, Key=path)


def test_usage_report(api_event, tmp_path):
    """Exercise metering in DynamoDB Local and both authenticated date ranges."""
    from decimal import Decimal  # pylint: disable=import-outside-toplevel
    from app import usage  # pylint: disable=import-outside-toplevel

    now = datetime.now(usage.EASTERN).replace(hour=12)
    event = _http_event("GET", "/api/usage")
    assert lambda_handler(event, {})["statusCode"] == 401
    event["headers"] = api_event["headers"]
    event["queryStringParameters"] = {"period": "30d"}
    before = json.loads(lambda_handler(event, {})["body"])["totals"]
    calls = []
    try:
        for days in (0, 29, 30, 200):
            call = usage.Call(started=(now - timedelta(days=days)).astimezone(timezone.utc), rates=usage.Rates(),
                              elapsed_ms=125, response_id="private-id")
            if days:
                call.outcome = "ok"
                call.prompt, call.cached, call.output, call.reasoning = 100, 20, 5, 10
                call.price()
                assert call.estimated_usd == Decimal("0.000234")
            calls.append(call)
            call.save(table)
            pending = tmp_path / "pending"
            pending.mkdir(exist_ok=True)
            (pending / f"{call.call_id}.json").write_text(call.model_dump_json())
        assert usage.sync_pending(table, pending) == 4
        assert usage.sync_pending(table, pending) == 0
        assert (tmp_path / "gemini-prices.json").is_file()
        response = lambda_handler(event, {})
        assert "private-id" not in response["body"]
        data = json.loads(response["body"])
        assert len(data["periods"]) == 30
        totals = data["totals"]
        assert totals["calls"] - before["calls"] == 2
        assert totals["failed"] - before["failed"] == totals["unpriced"] - before["unpriced"] == 1
        assert totals["elapsed_ms"] - before["elapsed_ms"] == 250
        assert Decimal(totals["estimated_usd"]) - Decimal(before["estimated_usd"]) == Decimal("0.000234")
        event["queryStringParameters"] = {"period": "6m"}
        monthly = json.loads(lambda_handler(event, {})["body"])
        assert len(monthly["periods"]) == 6
        assert monthly["totals"]["calls"] >= 3
        assert usage.report(table, True, now.date().replace(month=2, day=1)).start.month == 9
    finally:
        for call in calls:
            table.delete_item(Key={"user_email": usage.PARTITION, "sk": f"call#{call.started.isoformat()}#{call.call_id}"})


def test_eastern_usage_boundaries():
    """Count both repeated fall hours and stop at midnight after the offset change."""
    from app import usage  # pylint: disable=import-outside-toplevel
    day = date(2032, 11, 7)
    times = ["07T03:59", "07T04:00", "07T05:30", "07T06:30", "08T04:59", "08T05:00"]
    calls = [usage.Call(started=datetime.fromisoformat(f"2032-11-{t}:00Z"), rates=usage.Rates()) for t in times]
    before = usage.report(table, False, day)
    try:
        for call in calls:
            call.save(table)
        after = usage.report(table, False, day)
        assert after.model_dump()["totals"]["calls"] - before.model_dump()["totals"]["calls"] == 5
        assert after.periods[str(day)].calls - before.periods[str(day)].calls == 4
    finally:
        for call in calls:
            table.delete_item(Key={"user_email": usage.PARTITION, "sk": f"call#{call.started.isoformat()}#{call.call_id}"})


def test_catalog_unit_conversion():
    from app.usage import Price  # pylint: disable=import-outside-toplevel
    price = Price.model_validate_json("""{"currencyCode":"USD","rate":{
      "unitInfo":{"unitDescription":"tokens","unitQuantity":{"value":"1000"}},
      "tiers":[{"startAmount":{"value":"0"},"listPrice":{"currencyCode":"USD","nanos":1500000}}]}}""")
    assert price.per_million() == 1.5


def test_retention_backfill():
    leap = int(datetime(2024, 2, 29, 17, 3, tzinfo=timezone.utc).timestamp())
    assert retention.expiration(leap) == int(datetime(2029, 2, 28, 17, 3, tzinfo=timezone.utc).timestamp())
    assert table.meta.client.meta.endpoint_url.rstrip("/") == "http://127.0.0.1:18431"
    db = carscan.dynamodb.create_table(
        TableName=f"retention-{uuid.uuid4().hex}", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "user_email", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": name, "AttributeType": "S"} for name in ("user_email", "sk")])
    now = int(time.time())
    try:
        keys = [f"job#uploads/{now}123-x.jpg", f"job#manual/{now}", "plates", "job#manual/1000000000", "job#manual/bad"]
        for key, stamp in zip(keys, [now, now, now, 1000000000, "bad"], strict=True):
            db.put_item(Item={"user_email": "test", "sk": key, "timestamp": stamp})
        assert retention.backfill(db) == retention.Counts(eligible=3, expired=1, invalid=1, unrelated=1)
        assert retention.backfill(db, apply=True).updated == 2
        assert retention.backfill(db, apply=True).updated == 0
        rows = db.scan(ConsistentRead=True)["Items"]
        assert {r["sk"] for r in rows if "expires_at" in r} == set(keys[:2])
    finally:
        db.delete()


def test_scan_retention_api():
    user = f"ttl-{uuid.uuid4().hex}@basistech.com"
    headers = {"Cookie": f"user_session={conftest_module.signed_user_session(user)}"}
    event = _http_event("POST", "/api/manual", headers)
    event["body"] = json.dumps({"plate": "ABC123"})
    data = json.loads(lambda_handler(event, {})["body"])["data"]
    key = {"user_email": user, "sk": data["sk"]}
    try:
        row = table.get_item(Key=key, ConsistentRead=True)["Item"]
        assert row["expires_at"] == retention.expiration(int(row["timestamp"]))
        row.update(expires_at=int(time.time()), image_key="uploads/expired.jpg")
        table.put_item(Item=row)
        for path, params, expected in [
            ("history", {"show_all": "1"}, []),
            ("status", {"job_id": data["sk"][4:]}, {"status": "expired"}),
            ("image-url", {"key": data["sk"][4:]}, {"error": "Not found"}),
        ]:
            event = _http_event("GET", f"/api/{path}", headers)
            event["queryStringParameters"] = params
            assert json.loads(lambda_handler(event, {})["body"]) == expected
    finally:
        table.delete_item(Key=key)
