# Check that CarScan survives bad Brivo data, brief outages and malformed requests.
# Roster cases use DynamoDB Local and restore whatever roster was there before.
# Loopback HTTP servers stand in for Brivo and Gemini, so real clients run.
# Only the clock is replaced, so the documented waits are asserted, not slept.
# A child process imports the app to prove that a Google outage cannot stop startup.
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
import subprocess
import sys
from threading import Thread
import time
from datetime import datetime, timezone

from boto3.dynamodb.conditions import Key
from google.genai import errors
import pytest
import requests

import conftest as conftest_module
from conftest import http_event
from test_carscan import delete_usage, fake_gemini
from app import brivo, carscan, main, plates, usage
from app.carscan import table

KEY = {"user_email": "plates", "sk": "plates"}
CREDENTIALS = brivo.Credentials(CLIENT_PASSWORD_ID="a", CLIENT_PASSWORD_SECRET="b", API_KEY="c",
                                ADMIN_ID="d", USER_PASSWORD="e")


def car(number, **fields):
    return {"id": number, "firstName": "Pat", "lastName": "Doe", "plate": f"TST{number:03}", **fields}


@pytest.fixture
def saved_roster():
    """Give the test sole use of the roster item."""
    original = table.get_item(Key=KEY, ConsistentRead=True).get("Item")

    def save(rows, age=0):
        table.put_item(Item={**KEY, "plates": rows, "timestamp": int(time.time()) - age})

    yield save
    if original:
        table.put_item(Item=original)
    else:
        table.delete_item(Key=KEY)


def stored():
    return table.get_item(Key=KEY, ConsistentRead=True)["Item"]["plates"]


@pytest.fixture
def waits(monkeypatch):
    pauses = []
    monkeypatch.setattr(time, "sleep", pauses.append)
    return pauses


def test_bad_records_are_repaired_or_ignored():
    rows = [car(1, firstName=None), car(2, lastName=None), car(3, firstName=None, lastName=None),
            car(4, firstName=7), {"id": 5, "plate": "TST005"}, car(6, plate=None), {"id": 7}, None, "text",
            car(8, plate=12345)]
    assert carscan.canonicalize_brivo_plates(rows) == [
        {"plate": "12345", "name": "Pat Doe"}, {"plate": "TST001", "name": "Doe"},
        {"plate": "TST002", "name": "Pat"}, {"plate": "TST003", "name": "Name missing"},
        {"plate": "TST004", "name": "7 Doe"}, {"plate": "TST005", "name": "Name missing"}]


@pytest.mark.parametrize("cars, accepted", [(10, True), (5, True), (4, False), (0, False)])
def test_refresh_rejects_losing_over_half_the_cars(saved_roster, monkeypatch, cars, accepted):
    before = [car(n) for n in range(10)]
    saved_roster(before)
    refreshed = [car(n, lastName="New") for n in range(cars)]
    monkeypatch.setattr(brivo, "dump_all_plates", lambda **_: refreshed)
    if accepted:
        carscan.save_all_plates()
        assert stored() == refreshed
    else:
        with pytest.raises(plates.RosterError):
            carscan.save_all_plates()
        assert stored() == before


def test_banner_appears_after_three_days(saved_roster, api_event):
    day = 24 * 3600
    event = http_event("GET", "/", api_event["headers"])
    saved_roster([car(1)], age=3 * day - 60)
    assert "roster-warning" not in main.lambda_handler(event, None)["body"]
    saved_roster([car(1)], age=3 * day + 60)
    response = main.lambda_handler(event, None)
    assert "The roster is not being updated. Last updated " in response["body"]
    assert response["headers"]["Cache-Control"] == "no-store"
    table.delete_item(Key=KEY)
    assert "The roster is not available." in main.lambda_handler(event, None)["body"]
    signed_out = main.lambda_handler(http_event("GET", "/"), None)["body"]
    assert "roster is not" not in signed_out


@pytest.fixture
def brivo_server(monkeypatch):
    """Serve queued (status, payload) replies from loopback, recording each request."""
    replies, seen = [], []

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.path)
            status, payload = replies.pop(0)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        do_GET = do_POST = answer

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(brivo, "TOKEN_URL", base + "/token")
        monkeypatch.setattr(brivo, "BASE_API", base)
        Thread(target=server.serve_forever, daemon=True).start()
        yield replies, seen
        server.shutdown()


def test_brivo_login_backs_off_then_succeeds(brivo_server, waits):
    replies, _ = brivo_server
    replies += [(503, {})] * 4 + [(200, {"access_token": "t"})]
    assert brivo.BrivoClient(CREDENTIALS).token == "t"
    assert waits == [5, 10, 30, 60]


def test_brivo_login_gives_up_after_the_last_wait(brivo_server, waits):
    replies, seen = brivo_server
    replies += [(503, {})] * 6
    with pytest.raises(requests.HTTPError):
        brivo.BrivoClient(CREDENTIALS)
    assert waits == [5, 10, 30, 60] and len(seen) == 5


def test_brivo_login_does_not_repeat_a_rejected_password(brivo_server, waits):
    replies, seen = brivo_server
    replies += [(401, {"error": "invalid_grant"})]
    with pytest.raises(requests.HTTPError):
        brivo.BrivoClient(CREDENTIALS)
    assert not waits and len(seen) == 1


def test_unreachable_brivo_login_is_retried(monkeypatch, waits):
    monkeypatch.setattr(brivo, "TOKEN_URL", "http://127.0.0.1:1/token")
    with pytest.raises(requests.ConnectionError):
        brivo.BrivoClient(CREDENTIALS)
    assert waits == [5, 10, 30, 60]


def test_download_skips_unusable_users(brivo_server, waits):
    """Deleted, mismatched and malformed users must not end the refresh."""
    replies, _ = brivo_server
    users = [{"id": 1, "firstName": None, "lastName": "Doe"}, {"id": 2}, {"id": 3}, {"firstName": "No ID"}, None,
             {"id": 6}]
    good = [None, "text", {"value": "no name"}, {"fieldName": brivo.PLATE_FIELD, "value": 12345}]
    replies += [(200, {"access_token": "t"}), (200, {"count": 6, "data": users}),
                (200, {"id": 1, "customFields": good}), (404, {}), (200, {"id": 99, "customFields": good}),
                (200, {"id": 6, "customFields": "bad"})]
    assert brivo.dump_all_plates(credentials=CREDENTIALS) == [
        {"id": 1, "firstName": "", "lastName": "Doe", "plate": "12345"}]
    assert not replies


@pytest.fixture
def usage_rows():
    """Remove the usage records that a test's Gemini attempts leave in the local table."""
    started = "call#" + datetime.now(timezone.utc).isoformat()
    yield
    rows = table.query(KeyConditionExpression=Key("user_email").eq(usage.PARTITION) & Key("sk").gte(started),
                       ConsistentRead=True)["Items"]
    for row in rows:
        if row["sk"].startswith("call#"):
            table.delete_item(Key={"user_email": row["user_email"], "sk": row["sk"]})


READING = {"plate": "ABC123", "state": "MA", "readable": True}


def test_gemini_recovers_on_the_third_retry(waits, usage_rows):
    item = {}
    with fake_gemini(READING, "retry-ok", statuses=[503, 429, 500]) as (client, sent):
        carscan.scan_upload(b"photo", item, client)
        assert len(sent) == 4
    assert item["plate"] == "ABC123" and waits == [1, 1, 1]
    assert len(delete_usage("retry-ok")) == 1


@pytest.mark.parametrize("status, attempts", [(503, 4), (403, 1)])
def test_gemini_failure_is_bounded(waits, usage_rows, status, attempts):
    with fake_gemini(READING, "never", statuses=[status] * 9) as (client, sent):
        with pytest.raises(errors.APIError):
            carscan.scan_upload(b"photo", {}, client)
        assert len(sent) == attempts
    assert waits == [1] * (attempts - 1)


def test_gemini_retries_stop_before_the_claim_expires(monkeypatch, waits, usage_rows):
    """Slow failures must not run past the point where another delivery takes over."""
    clock = [0.0]
    limits = []
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def slow(_call, timeout):
        limits.append(timeout)
        clock[0] += timeout / 1000
        raise TimeoutError

    with pytest.raises(TimeoutError):
        carscan.read_plate(slow, usage.Rates())
    assert limits == [35000, 15000] and clock[0] < carscan.SCAN_TIMEOUT_SECONDS


@pytest.mark.parametrize("body, plate", [
    ('{"plate": " tst-0.0*1 "}', "TST001"), ('{"plate": 12345}', "12345"), ('{"plate": "TST\\u00e9001"}', "TST001"),
    ('{"plate": "--"}', None), ('{"plate": null}', None), ('{"plate": "ABCDEFGHIJK"}', None), ("{}", None),
    ("[]", None), ("not json", None), ("", None), (None, None)])
def test_manual_entry_extracts_letters_and_numbers(body, plate):
    user = "manual-test@basistech.com"
    event = http_event("POST", "/api/manual", {"Cookie": f"user_session={conftest_module.signed_user_session(user)}"})
    event["body"] = body
    response = main.lambda_handler(event, None)
    if plate is None:
        assert response["statusCode"] == 400 and "letters and numbers" in response["body"]
        return
    data = json.loads(response["body"])["data"]
    table.delete_item(Key={"user_email": user, "sk": data["sk"]})
    assert response["statusCode"] == 200 and data["plate"] == plate


def test_static_files_are_not_logged(caplog):
    with caplog.at_level(logging.DEBUG, logger="APP"):
        main.lambda_handler(http_event("GET", "/hello"), None)
        assert "path=/hello" in caplog.text
        assert main.lambda_handler(http_event("GET", "/static/style.css"), None)["statusCode"] == 200
    assert "style.css" not in caplog.text


def test_google_outage_is_reported_and_recovers():
    """Start with Google unreachable, run background work, then recover without a restart."""
    code = """
import io, json, boto3, requests
class Secrets:
    def get_secret_value(self, **_):
        return {"SecretString": json.dumps({"client_id": "a", "client_secret": "b", "redirect_uri": "c"})}
real = boto3.client
boto3.client = lambda name, **kw: Secrets() if name == "secretsmanager" else real(name, **kw)
def down(*_, **__): raise requests.ConnectionError("down")
requests.get = down
from app import main
event = {"version": "2.0", "rawPath": "/", "headers": {}, "requestContext": {"stage": "$default",
         "http": {"method": "GET", "path": "/"}}}
page = main.lambda_handler(event, None)
warm = main.lambda_handler({"source": "aws.events"}, None)
class Found:
    def raise_for_status(self): pass
    def json(self): return dict.fromkeys(("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"), "x")
requests.get = lambda *_, **__: Found()
after = main.lambda_handler(event, None)
print("RESULT", json.dumps([page["statusCode"], "Google is not available" in page["body"], warm, after["statusCode"]]))
"""
    env = {**os.environ, "GOOGLE_SECRET_ARN": "x", "PYTHONPATH": "src"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60, check=True)
    line = next(row for row in done.stdout.splitlines() if row.startswith("RESULT"))
    assert json.loads(line.removeprefix("RESULT ")) == [503, True, {"warmed": True}, 200]
