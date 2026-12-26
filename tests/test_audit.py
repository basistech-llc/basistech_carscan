"""Exercise operator date selection against DynamoDB Local.
Use a fixed future month boundary to avoid clock-dependent TTL failures.
Force single-row pages and check both Eastern midnight cutoffs.
Pass authenticated API calls through the real Lambda router.
Check that history deletion leaves a separate operator-visible record.
"""
from datetime import date, datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest

from conftest import http_event
from app import audit, carscan
from app.main import lambda_handler
from tools import audit_log as log


def test_dates():
    end = date(2026, 3, 8)
    lower, upper = log.bounds(None, None, end)
    assert lower == datetime(2026, 2, 7, 5, tzinfo=timezone.utc)
    assert upper == datetime(2026, 3, 9, 4, tzinfo=timezone.utc)
    assert log.bounds(None, end, date.today()) == (lower, upper)
    with pytest.raises(ValueError):
        log.bounds(end, lower.date(), end)
    leap = audit.Event(actor=None, action="login", outcome="failed").row(
        datetime(2024, 2, 29, tzinfo=timezone.utc))
    assert leap[audit.EXPIRES] == datetime(2029, 2, 28, tzinfo=timezone.utc).timestamp()


def test_pages():
    table = carscan.dynamodb.Table(audit.TABLE)
    day = date(2099, 1, 31)
    lower, upper = log.bounds(day, day, day)
    tick = timedelta(microseconds=1)
    event = audit.Event(actor=uuid4().hex, action="search", outcome="0 results", query="a\nb")
    rows = [event.row(t) for t in (lower - tick, lower, lower, upper - tick, upper, lower + tick)]
    rows[-1][audit.EXPIRES] = 1
    try:
        for row in rows:
            table.put_item(Item=row)
        found = [r for r in log.events(table, lower, upper, Limit=1) if r["actor"] == event.actor]
        assert found == sorted(rows[1:4], key=lambda r: r[audit.EVENT_ID], reverse=True)
        assert "23:59:59.999999 EST" in log.display(found[0])
        assert len(log.display(found[0]).splitlines()) == 1
    finally:
        for row in rows:
            table.delete_item(Key={k: row[k] for k in (audit.MONTH, audit.EVENT_ID)})


def test_search_and_history_deletion(api_event):
    start = datetime.now(timezone.utc)
    headers = api_event["headers"]
    term = uuid4().hex
    search = http_event("POST", "/api/all-plates", headers)
    search["body"] = json.dumps({"query": term, "actor": "forged"})
    assert json.loads(lambda_handler(search, {})["body"]) == []
    manual = http_event("POST", "/api/manual", headers)
    manual["body"] = json.dumps({"plate": "abc-123"})
    job = json.loads(lambda_handler(manual, {})["body"])["data"]["sk"]
    delete = http_event("DELETE", "/api/scan", headers)
    delete["queryStringParameters"] = {"sk": job}
    assert lambda_handler(delete, {})["statusCode"] == 200
    rows = list(log.events(carscan.dynamodb.Table(audit.TABLE), start, datetime.now(timezone.utc)))
    assert [(r["action"], r.get("query")) for r in rows if r.get("scan_id") == job] == [
        ("delete", None), ("delete", None), ("manual", "ABC123")]
    assert [r["outcome"] for r in rows if r.get("scan_id") == job and r["action"] == "delete"] == [
        "completed", "requested"]
    assert any(r.get("query") == term and r["actor"] == "test@basistech.com" for r in rows)


def test_failed_claim_does_not_log_a_completed_lookup():
    """A superseded photo worker must not publish a result or an audit event."""
    start = datetime.now(timezone.utc)
    job = {"user_email": "test@basistech.com", "sk": "job#uploads/" + uuid4().hex}
    table = carscan.table
    with pytest.raises(table.meta.client.exceptions.TransactionCanceledException):
        audit.save_scan(table, {**job, "result": "Unreadable"}, "photo",
                        ConditionExpression="attribute_exists(sk)")
    assert "Item" not in table.get_item(Key=job, ConsistentRead=True)
    rows = log.events(carscan.dynamodb.Table(audit.TABLE), start, datetime.now(timezone.utc))
    assert not any(row.get("scan_id") == job["sk"] for row in rows)
