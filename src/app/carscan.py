"""Core API routes and background processing for CarScan.

DynamoDB Table:
primary key: 'user_email'
sort key: 'sk'

user_email - person who is logged in (e.g. simsong@basistech.com)
sk - job#{job_id}
 - contents - - status on an image that has been uploaded

user_email - 'config'
sk - '#'

"""

from contextlib import nullcontext
import re
import os
import time
from typing import Any, Dict
from datetime import datetime
import functools
from email.utils import formatdate
import json
import argparse
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from aws_lambda_powertools import Logger
from aws_lambda_powertools.event_handler.router import Router
from aws_lambda_powertools.event_handler import Response

from . import audit, brivo, retention, usage
from .plates import (ROSTER_KEY, ROWS, STAMP, RosterError, car_count, clean_text, parse_plates,
                     plate_number, replace_roster, require_similar_size, typed_plate)

logger = Logger(child=True)
router = Router()                  # pylint: disable=not-callable
s3_client = boto3.client("s3")

dynamodb  = boto3.resource("dynamodb", region_name=os.getenv('AWS_REGION'))
table     = dynamodb.Table(os.getenv("TABLE_NAME","cala-garage-scans"))

# A scan still processing after this long is reported as timed out and may be retried.
SCAN_TIMEOUT_SECONDS = 60
# Reserve time for the final write when setting Gemini request timeouts.
GEMINI_RETRIES = 3
GEMINI_RETRY_DELAY = 1
GEMINI_CALL_SECONDS = 35
GEMINI_TOTAL_SECONDS = 50
ROSTER_STALE_SECONDS = 3 * 24 * 3600

################################################################
# Datbase Routines

def save_all_plates(verbose=False,store_file:Path|None = None):
    """save all the brivo plates
    """
    plates = brivo.dump_all_plates(verbose=verbose)
    previous = table.get_item(Key=ROSTER_KEY, ConsistentRead=True).get('Item', {})
    require_similar_size(car_count(previous.get(ROWS, [])), car_count(plates))
    if store_file is not None:
        store_file.write_text(json.dumps(plates,indent=4,default=str))
    replace_roster(table, {**ROSTER_KEY, ROWS: plates, STAMP: int(time.time())}, previous)


def canonicalize_brivo_plates(obj_array):
    """Keep one row per plate and owner without exposing IDs to the browser.
    Repair missing or mistyped fields, and ignore rows that are not records."""
    out = []
    seen = set()
    for index, obj in enumerate(obj_array):
        if not isinstance(obj, dict):
            continue
        numbers, _ = parse_plates(clean_text(obj.get("plate")))
        names = (clean_text(obj.get("firstName")), clean_text(obj.get("lastName")))
        name = " ".join(filter(None, names)) or "Name missing"
        owner = obj.get("id")
        for number in numbers:
            # Treat separate legacy records without IDs as distinct people.
            key = (number, str(owner) if owner is not None else index)
            if key not in seen:
                seen.add(key)
                out.append({"plate": number, "name": name})
    return sorted(out, key=lambda row: row["plate"])


def roster_timestamp(item) -> int | None:
    """Unknown or corrupt metadata must not prevent an otherwise valid lookup."""
    try:
        stamp = int(item.get(STAMP) or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return stamp if 0 < stamp <= time.time() + 60 else None


def roster_snapshot() -> tuple[list, int | None]:
    """Read the displayed plates and their refresh time from the same item."""
    item = table.get_item(Key=ROSTER_KEY).get('Item', {})
    return canonicalize_brivo_plates(item.get(ROWS) or []), roster_timestamp(item)


def roster_warning() -> str | None:
    """Describe a roster that is missing or over three days old, for the page banner."""
    try:
        reply = table.get_item(Key=ROSTER_KEY, ProjectionExpression="#ts", ExpressionAttributeNames={"#ts": STAMP})
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Roster age unavailable (%s)", type(exc).__name__)
        return "The roster is not available."
    stamp = roster_timestamp(reply.get("Item", {}))
    if not stamp:  # A roster saved without a time comes back as an empty item.
        return "The roster update time is unknown." if "Item" in reply else "The roster is not available."
    if time.time() - stamp <= ROSTER_STALE_SECONDS:
        return None
    updated = datetime.fromtimestamp(stamp, usage.EASTERN)
    return f"The roster is not being updated. Last updated {updated:%B} {updated.day}, {updated.year}."


def get_all_plates():
    return roster_snapshot()[0]


def roster_name(plate: str, roster: list) -> str:
    """Only identify a unique exact match. Never change the observed number."""
    matches = [row["name"] for row in roster if plate_number(row["plate"]) == plate]
    if len(matches) > 1:
        return "Multiple roster matches"
    return matches[0] if matches else "Not in roster"


def lookup_result(plate: str) -> str:
    roster = get_all_plates()
    if not roster:
        return "Roster unavailable"
    return roster_name(plate, roster)


def uploader_name(user: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "_", user.split("@")[0])


# --- API Routes ---

def refresh_carscan():
    """Run every six hours. Each source retains its last good data on failure."""
    prices_ok = roster_ok = False
    try:
        secret = boto3.client("secretsmanager").get_secret_value(SecretId=os.environ["GOOGLE_SECRET_ARN"])
        usage.refresh_prices(table, json.loads(secret["SecretString"]).get("pricing_api_key"))
        prices_ok = True
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Pricing refresh failed (%s)", type(exc).__name__)
    try:
        brivo.get_secrets.cache_clear()
        save_all_plates()
        roster_ok = True
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Roster refresh failed (%s)", exc if isinstance(exc, RosterError) else type(exc).__name__)
    return {"prices": prices_ok, "roster": roster_ok}


@router.get("/usage")
def usage_report():
    """Return system-wide aggregates only, behind the existing API session guard."""
    period = (router.current_event.query_string_parameters or {}).get("period", "30d")
    if period not in ("30d", "6m"):
        return Response(status_code=400, content_type="application/json", body='{"error":"Bad period"}')
    data = usage.report(table, period == "6m", datetime.now(usage.EASTERN).date())
    return Response(status_code=200, content_type="application/json", body=data.model_dump_json(),
                    headers={"Cache-Control": "no-store"})


@router.get("/upload-url")
def get_upload_params() -> Dict[str, Any]:
    """Generate a presigned S3 POST URL with user identity in metadata."""
    # Get user_email from router context (set by middleware)
    user = router.context.get("user_email")
    if not user:
        # If context not set, this is an error - middleware should have set it
        raise ValueError("user_email not found in context - authentication failed")
    # Create a unique job ID based on timestamp and user
    job_id = f"uploads/{time.time_ns() // 1_000_000}-{uploader_name(user)}.jpg"

    presigned = s3_client.generate_presigned_post(
        Bucket=os.environ["BUCKET_NAME"],
        Key=job_id,
        Fields={
            "x-amz-meta-user": user,
            "Content-Type": "image/jpeg",
        },
        Conditions=[
            {"x-amz-meta-user": user},
            ["starts-with", "$Content-Type", "image/"],
        ],
        ExpiresIn=3600,
    )
    return {"presigned": presigned, "job_id": job_id}

@router.get("/status")
def get_scan_status() -> Dict[str, Any]:
    """Polled by the frontend to check if LPR is complete."""
    job_id = router.current_event.query_string_parameters.get("job_id")
    if not job_id:
        # Return 400 if missing
        return Response( status_code=400, content_type="application/json",
                         body=json.dumps({"error": "Missing job_id"}) )

    user = router.context.get("user_email")
    try:
        response = table.get_item( Key={ "user_email": user, "sk": f"job#{job_id}", } )
    except table.exceptions.ResourceNotFoundException:
        logger.exception("unknown table %s",table)

    item = response.get("Item")
    if item and retention.expired(item):
        return {"status": "expired"}
    if not item or item.get("processing"):
        if item and time.time() - int(item["timestamp"]) > SCAN_TIMEOUT_SECONDS:
            return {"status": "complete", "data": {"result": "Scan timed out"}}
        return {"status": "pending"}

    return {"status": "complete", "data": item}


def _format_result_display(result) -> str:
    """Convert result (Brivo user dict or None) to display string."""
    if result is None:
        return "Not found"
    if isinstance(result, dict):
        first = result.get("firstName") or ""
        last = result.get("lastName") or ""
        return f"{first} {last}".strip() or "Unknown"
    return str(result)


@router.get("/history")
def get_user_history() -> list:
    """Return scans for the logged-in user. Past 30 days by default; show_all=1 for all."""
    user = router.context.get("user_email")
    if not user:
        return []
    show_all = router.current_event.query_string_parameters.get("show_all") == "1"
    limit = 500 if show_all else 50
    # Upload keys sort ahead of manual keys, so read each kind and merge by time.
    items = []
    for prefix in ("job#uploads/", "job#manual/"):
        resp = table.query(
            KeyConditionExpression=Key("user_email").eq(user) & Key("sk").begins_with(prefix),
            ScanIndexForward=False,
            Limit=limit,
        )
        items.extend(row for row in resp.get("Items", []) if not retention.expired(row))
    items.sort(key=lambda it: it.get("timestamp", 0), reverse=True)
    items = items[:limit]
    cutoff = int(time.time()) - (30 * 24 * 3600)  # 30 days ago
    if not show_all:
        items = [it for it in items if it.get("timestamp", 0) >= cutoff]
    # Add display-friendly fields and status; keep raw for future OCR/top_matches
    for it in items:
        it["result_display"] = _format_result_display(it.get("result"))
        it["plate_display"] = " ".join(filter(None, (it.get("state"), it.get("plate")))) or "—"
        if it.get("processing"):
            it["status"] = "pending"
            if time.time() - int(it["timestamp"]) > SCAN_TIMEOUT_SECONDS:
                it.update(status="failed", result_display="Scan timed out")
            continue
        it["status"] = "manual" if it.get("image_key") == "manual" else "complete"
    return items


@router.delete("/scan")
def delete_scan() -> Dict[str, Any]:
    """Delete a scan: DynamoDB entry and S3 object (if present). Authenticated."""
    user = router.context.get("user_email")
    if not user:
        raise ValueError("user_email not found in context")
    sk = router.current_event.query_string_parameters.get("sk")
    if not sk:
        return Response(
            status_code=400,
            content_type="application/json",
            body=json.dumps({"error": "Missing sk"}),
        )
    if not sk.startswith("job#"):
        return Response(
            status_code=400,
            content_type="application/json",
            body=json.dumps({"error": "Invalid sk"}),
        )
    resp = table.get_item(Key={"user_email": user, "sk": sk}, ConsistentRead=True)
    item = resp.get("Item")
    if not item:
        return Response(
            status_code=404,
            content_type="application/json",
            body=json.dumps({"error": "Not found"}),
        )
    event = audit.Event(action="delete", actor=user, scan_id=sk, outcome="requested")
    event.write(dynamodb)
    delete_scan_item(os.environ["BUCKET_NAME"], item)
    return {"deleted": True}


def delete_original(bucket, key, etag):
    """A completed rename already removed the original. Never delete a replacement."""
    try:
        s3_client.delete_object(Bucket=bucket, Key=key, IfMatch=etag)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("NoSuchKey", "NotFound", "404"):
            raise


def delete_scan_item(bucket, item):
    """Keep the row retryable until S3 succeeds, following a concurrent rename."""
    job = {"user_email": item["user_email"], "sk": item["sk"]}
    while item:
        image = item.get("image_key")
        if image and image != "manual":
            source = job["sk"].removeprefix("job#")
            # A rename may have committed without removing the original.
            if source.startswith("uploads/") and item.get("source_etag"):
                delete_original(bucket, source, item["source_etag"])
                if source != image:
                    s3_client.delete_object(Bucket=bucket, Key=image)
            else:
                s3_client.delete_object(Bucket=bucket, Key=image)
        if audit.remove_scan(table, job, image):
            return
        # finish_upload moved the image after our read. Delete its new key too.
        item = table.get_item(Key=job, ConsistentRead=True).get("Item")


@router.get("/image-url")
def get_image_presigned_url() -> Dict[str, Any]:
    """Return presigned GET URL for a scan image. User must own the scan."""
    user = router.context.get("user_email")
    if not user:
        raise ValueError("user_email not found in context")
    key = router.current_event.query_string_parameters.get("key")
    if not key:
        return Response(
            status_code=400,
            content_type="application/json",
            body=json.dumps({"error": "Missing key"}),
        )
    if key == "manual":
        return Response(
            status_code=404,
            content_type="application/json",
            body=json.dumps({"error": "No image for manual entry"}),
        )
    resp = table.get_item(Key={"user_email": user, "sk": f"job#{key}"}, ConsistentRead=True)
    image_key = resp.get("Item", {}).get("image_key")
    if not image_key or image_key == "manual" or retention.expired(resp["Item"]):
        return Response(
            status_code=404,
            content_type="application/json",
            body=json.dumps({"error": "Not found"}),
        )
    url = s3_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": os.environ["BUCKET_NAME"], "Key": image_key},
        ExpiresIn=3600,
    )
    return {"url": url}


@router.post("/all-plates")
@router.get("/all-plates")
def get_all_plates_api() -> Response:
    """Log authenticated directory reads and filter by plate or name."""
    user = router.context.get("user_email")
    if not user:
        raise ValueError("user_email not found in context - authentication failed")
    body = router.current_event.json_body if router.current_event.http_method == "POST" else {}
    query = body.get("query", "") if isinstance(body, dict) else None
    if not isinstance(query, str) or len(query) > 128:
        return Response(status_code=400, content_type="application/json", body='{"error":"Invalid search"}')
    term = query.strip().casefold()
    plates, updated = roster_snapshot()
    rows = [row for row in plates
            if term in row["plate"].casefold() or term in row["name"].casefold()]
    audit.Event(action="search" if term else "directory", actor=user, query=query.strip() or None,
                outcome=f"{len(rows)} results").write(dynamodb)
    headers = {"Cache-Control": "private, no-store"}
    if updated:
        headers["Last-Modified"] = formatdate(updated, usegmt=True)
    return Response(status_code=200, content_type="application/json", headers=headers, body=json.dumps(rows))


@router.post("/manual")
def manual_entry() -> Dict[str, Any]:
    """Handle manual plate entry so it appears in history."""
    user = router.context.get("user_email")
    if not user:
        # If context not set, this is an error
        raise ValueError("user_email not found in context - authentication failed")
    try:
        body = router.current_event.json_body
    except ValueError:  # Includes malformed JSON, Base64 and UTF-8.
        body = None

    plate = typed_plate(body.get("plate")) if isinstance(body, dict) else ""
    if not 1 <= len(plate) <= 10:
        return Response(status_code=400, content_type="application/json",
                        body='{"error":"Enter 1 to 10 letters and numbers"}')

    stamp = time.time_ns()
    entered = stamp // 1_000_000_000
    job_id = f"manual/{stamp}"

    u = lookup_result(plate)

    item = {
        "user_email": user,
        "sk": f"job#{job_id}",
        "plate": plate,
        "result": u,
        "timestamp": entered,
        retention.TTL: retention.expiration(entered),
        "image_key": "manual",
    }
    audit.save_scan(table, item, "manual")
    return {"status": "complete", "data": item}


def scan_rates():
    """Metering is secondary, so unavailable prices must not stop a scan."""
    try:
        return usage.current_rates(table)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Using published rates (%s)", type(exc).__name__)
        return usage.Rates()


def save_call(call):
    """Log a lost usage record instead of discarding the reading it describes."""
    try:
        call.save(table)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Usage record %s not saved (%s)", call.call_id, type(exc).__name__)


def read_plate(recognize, rates, *, deadline=None):
    """Retry brief Gemini failures within the scan's time limit, metering every attempt."""
    from .gemini import transient_failure  # pylint: disable=import-outside-toplevel
    if deadline is None:
        deadline = time.monotonic() + GEMINI_TOTAL_SECONDS
    for attempt in range(GEMINI_RETRIES + 1):
        if attempt:
            if deadline - time.monotonic() <= GEMINI_RETRY_DELAY + 1:
                raise TimeoutError("Gemini retry budget exhausted")
            time.sleep(GEMINI_RETRY_DELAY)
        remaining = deadline - time.monotonic()
        if remaining < 1:
            raise TimeoutError("Gemini scan budget exhausted")
        call = usage.Call(rates=rates)
        try:
            reading = recognize(call, timeout=int(min(GEMINI_CALL_SECONDS, remaining) * 1000))
            call.outcome = "ok"
            return reading
        except Exception as exc:  # pylint: disable=broad-exception-caught
            call.outcome = type(exc).__name__
            code = getattr(exc, "code", None)
            logger.warning("Gemini attempt %s failed (%s %s)", attempt + 1, call.outcome, code)
            if attempt == GEMINI_RETRIES or not transient_failure(exc):
                raise
        finally:
            save_call(call)
    raise RuntimeError("Gemini retries exhausted")


def scan_upload(photo, item, client=None, *, deadline=None):
    """Send just the JPEG and optional plate hints. Keep model errors distinct."""
    from . import gemini  # pylint: disable=import-outside-toplevel
    roster = get_all_plates()
    hints = [gemini.Hint(plate=row["plate"]) for row in roster]
    prompt = gemini.prompt_for(hints)
    rates = scan_rates()
    session = nullcontext(client) if client is not None else gemini.client_for(
        os.environ["GOOGLE_CLOUD_PROJECT"], GEMINI_CALL_SECONDS * 1000)
    with session as model:
        reading = read_plate(functools.partial(gemini.recognize, model, photo, prompt), rates, deadline=deadline)
    item.update(plate=reading.plate, state=reading.state, result="Unreadable")
    if reading.plate:
        item["result"] = roster_name(reading.plate, roster) if roster else "Roster unavailable"


def finish_upload(bucket, key, item):
    """Resume interrupted renames without paying for a second inference."""
    user, etag, plate = item["user_email"], item["source_etag"], item.get("plate")
    job = {"user_email": user, "sk": f"job#{key}"}
    if not plate:
        return

    stamp, uploader = key.split("-", 1)
    destination = f"{stamp}-{plate}-{uploader}"
    if item["image_key"] == key:
        try:
            s3_client.copy_object(Bucket=bucket, Key=destination, CopySource={"Bucket": bucket, "Key": key},
                                  CopySourceIfMatch=etag, IfNoneMatch="*")
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
            existing = s3_client.head_object(Bucket=bucket, Key=destination)
            if existing["ETag"] != etag or existing["Metadata"].get("user") != user:
                raise
        try:
            table.update_item(Key=job, UpdateExpression="SET image_key = :dest",
                              ConditionExpression="source_etag = :etag AND image_key IN (:src, :dest)",
                              ExpressionAttributeValues={":dest": destination, ":src": key, ":etag": etag})
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            if "Item" in table.get_item(Key=job, ConsistentRead=True):
                raise
            # The user deleted this scan during the rename, so keep neither copy.
            s3_client.delete_object(Bucket=bucket, Key=destination)
            delete_original(bucket, key, etag)
            return
    elif item["image_key"] != destination:
        return
    delete_original(bucket, key, etag)


def handle_s3_event(detail: Dict[str, Any], client=None) -> None:
    """Only process direct uploads. A rename generates its own S3 copy event."""
    bucket = detail["bucket"]["name"]
    key = detail["object"]["key"]
    if detail.get("reason") == "CopyObject" or not re.fullmatch(r"uploads/\d+-[^/]+\.jpg", key):
        return
    try:
        head = s3_client.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return  # Already moved or deleted.
        raise
    user = head["Metadata"]["user"]
    if key.split("-", 1)[1] != f"{uploader_name(user)}.jpg":
        return  # A renamed file is not an input, even on manual event replay.
    etag = head["ETag"]
    if detail["object"].get("etag", etag).strip('"') != etag.strip('"'):
        return
    job = {"user_email": user, "sk": f"job#{key}"}
    deadline = time.monotonic() + GEMINI_TOTAL_SECONDS
    claimed = int(time.time())
    item = {**job, "image_key": key, "timestamp": claimed, "plate": None,
            retention.TTL: retention.expiration(retention.scan_time(job["sk"], claimed)),
            "source_etag": etag, "processing": True, "result": "Processing"}
    try:
        # Take over a claim left by an attempt that died, but never one still in progress.
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(sk) OR "
                       "(processing = :busy AND source_etag = :etag AND #claimed < :expired)",
                       ExpressionAttributeNames={"#claimed": "timestamp"},
                       ExpressionAttributeValues={":busy": True, ":etag": etag,
                                                  ":expired": claimed - SCAN_TIMEOUT_SECONDS})
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        previous = table.get_item(Key=job, ConsistentRead=True).get("Item")
        if previous and previous.get("source_etag") == etag and not previous.get("processing"):
            finish_upload(bucket, key, previous)
        return
    try:
        if client is None and os.getenv("AWS_REGION") == "local":
            raise RuntimeError("Cloud inference disabled locally")
        photo = s3_client.get_object(Bucket=bucket, Key=key, IfMatch=etag)["Body"].read()
        scan_upload(photo, item, client, deadline=deadline)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Scan failed (%s)", type(exc).__name__)
        item["result"] = "Scan failed"
    del item["processing"]
    # The claim time stops a superseded attempt from overwriting its replacement.
    audit.save_scan(table, item, "photo",
                    ConditionExpression="processing = :busy AND source_etag = :etag AND #claimed = :claimed",
                    ExpressionAttributeNames={"#claimed": "timestamp"},
                    ExpressionAttributeValues={":busy": True, ":etag": etag, ":claimed": claimed})
    finish_upload(bucket, key, item)


def main():
    parser = argparse.ArgumentParser(description='License Plate CLI tester',
                                     formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--store-plates", help='store all the plates in the DynamoDB database', action='store_true')
    parser.add_argument("--store-file", help="When storing all plates, also write the JSON to this file",type=Path)
    parser.add_argument("--search", help="try to match a plate to the database")
    args = parser.parse_args()
    if args.store_plates:
        save_all_plates(verbose=True,store_file=args.store_file)
    if args.search:
        print(get_all_plates())

if __name__=="__main__":
    main()
