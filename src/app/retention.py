# CarScan keeps scan history for five calendar years in DynamoDB.
# Derive expiry from the immutable job key so retries cannot extend it.
# Manual entries and old uploads use seconds, newer uploads milliseconds.
# The Make target previews legacy rows and conditionally fills missing TTLs.
# Only scan rows are eligible. Other table users share no retention policy.
import argparse
from datetime import datetime, timezone
import re
import time

import boto3
from pydantic import BaseModel

TTL = "expires_at"
PK = "user_email"
SK = "sk"
STAMP = "timestamp"
ACCOUNT = "101576635312"
TABLE = "cala-garage-scans"


def expiration(seconds: int) -> int:
    date = datetime.fromtimestamp(seconds, timezone.utc)
    day = 28 if (date.month, date.day) == (2, 29) else date.day
    return int(date.replace(year=date.year + 5, day=day).timestamp())


def scan_time(key: str, fallback: int) -> int:
    match = re.fullmatch(r"job#(?:manual/(\d{10})|uploads/(\d{10}|\d{13})-.*)", key)
    if not match:
        return fallback
    stamp = match[1] or match[2]
    return int(stamp[:10])


def expired(item) -> bool:
    return item.get(TTL, float("inf")) <= time.time()


class Counts(BaseModel):
    eligible: int = 0
    expired: int = 0
    invalid: int = 0
    existing: int = 0
    unrelated: int = 0
    updated: int = 0


def backfill(table, apply=False):
    counts = Counts()
    pages = table.meta.client.get_paginator("scan").paginate(
        TableName=table.name, ConsistentRead=True,
        ProjectionExpression=f"{PK}, {SK}, #ts, {TTL}", ExpressionAttributeNames={"#ts": STAMP})
    now = int(time.time())
    for page in pages:
        for row in page["Items"]:
            if not row[SK].startswith(("job#manual/", "job#uploads/")):
                counts.unrelated += 1
                continue
            if TTL in row:
                counts.existing += 1
                continue
            stamp = row.get(STAMP)
            if not str(stamp).isdigit() or not 0 < int(stamp) <= now:
                counts.invalid += 1
                continue
            cutoff = expiration(scan_time(row[SK], int(stamp)))
            counts.eligible += 1
            if cutoff <= now:
                counts.expired += 1
                continue
            if apply:
                table.update_item(Key={PK: row[PK], SK: row[SK]},
                                  UpdateExpression=f"SET {TTL} = :expiry",
                                  ConditionExpression=f"#ts = :original AND attribute_not_exists({TTL})",
                                  ExpressionAttributeNames={"#ts": STAMP},
                                  ExpressionAttributeValues={":original": stamp, ":expiry": cutoff})
                counts.updated += 1
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    session = boto3.Session(profile_name="basistech", region_name="us-east-2")
    if session.client("sts").get_caller_identity()["Account"] != ACCOUNT:
        raise SystemExit("Unexpected AWS account")
    scans = session.resource("dynamodb").Table(TABLE)
    if scans.table_arn != f"arn:aws:dynamodb:us-east-2:{ACCOUNT}:table/{TABLE}":
        raise SystemExit("Unexpected scan table")
    print(backfill(scans, args.apply).model_dump_json())
