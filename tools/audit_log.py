"""Read the external CarScan audit table from an operator workstation.
Interpret inclusive dates in Eastern time and convert midnight bounds to UTC.
Query only overlapping monthly partitions, newest first, following every page.
Suppress expired rows even while DynamoDB TTL cleanup is pending.
Emit one JSON object per event with a zone-labeled local timestamp.
"""
import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config

from src.app import audit

EASTERN = ZoneInfo("America/New_York")
CURSOR = "LastEvaluatedKey"
START_KEY = "ExclusiveStartKey"
KEY_CONDITION = "KeyConditionExpression"
FORWARD = "ScanIndexForward"


def bounds(start: date | None, end: date | None, today: date):
    """Use thirty calendar dates ending on the selected date by default."""
    end = end or today
    start = start or end - timedelta(days=29)
    if start > end:
        raise ValueError("start date must be on or before end date")
    return tuple(datetime.combine(day, time.min, EASTERN).astimezone(timezone.utc)
                 for day in (start, end + timedelta(days=1)))


def events(table, lower, upper, **options):
    """Bare upper timestamp sorts before every event with that timestamp and a suffix."""
    now = int(datetime.now(timezone.utc).timestamp())
    window = Key(audit.EVENT_ID).between(lower.isoformat(timespec="microseconds"),
                                         upper.isoformat(timespec="microseconds"))
    month = (upper - timedelta(microseconds=1)).date().replace(day=1)
    while month >= lower.date().replace(day=1):
        condition = Key(audit.MONTH).eq(month.isoformat()[:7]) & window
        request = {KEY_CONDITION: condition, FORWARD: False, **options}
        while True:
            page = table.query(**request)
            for row in page["Items"]:
                if row[audit.EXPIRES] > now:
                    yield row
            if not page.get(CURSOR):
                break
            request[START_KEY] = page[CURSOR]
        if month == lower.date().replace(day=1):
            break
        month = (month - timedelta(days=1)).replace(day=1)


def display(row):
    stamp = datetime.fromisoformat(row[audit.EVENT_ID].split("#", 1)[0])
    return json.dumps({"time": stamp.astimezone(EASTERN).strftime("%Y-%m-%d %H:%M:%S.%f %Z"),
                       **audit.Event.model_validate(row).model_dump(exclude_none=True)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", "--start", type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--end-date", "--end", type=date.fromisoformat, metavar="YYYY-MM-DD")
    args = parser.parse_args()
    try:
        interval = bounds(args.start_date, args.end_date, datetime.now(EASTERN).date())
    except (ValueError, OverflowError) as exc:
        parser.error(str(exc))
    session = boto3.Session(profile_name="basistech", region_name="us-east-2")
    config = Config(ignore_configured_endpoint_urls=True)
    if session.client("sts", config=config).get_caller_identity()["Account"] != "101576635312":
        parser.error("Expected the BasisTech AWS account")
    table = session.resource("dynamodb", config=config).Table(audit.TABLE)
    for row in events(table, *interval):
        print(display(row))


if __name__ == "__main__":
    main()
