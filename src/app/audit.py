"""Write CarScan activity independently of deletable scan history.
Partition by UTC month and sort by instant with a unique suffix.
Store only the actor, action, lookup input, outcome and job reference.
Pair completed scans with their audit rows in a single DynamoDB transaction.
Only the separate operator CLI reads these events.
"""
from datetime import datetime, timezone
from uuid import uuid4

from pydantic import BaseModel

TABLE = "carscan-audit-log"
MONTH = "month"
EVENT_ID = "event_id"
EXPIRES = "expires_at"
TABLE_NAME = "TableName"
ITEM = "Item"
PUT = "Put"
DELETE = "Delete"
KEY = "Key"
VALUES = "ExpressionAttributeValues"
CONDITION = "ConditionExpression"
UNIQUE = "attribute_not_exists(event_id)"


class Event(BaseModel):
    """Activity fields supplied by the authenticated application."""
    action: str
    actor: str | None
    outcome: str
    query: str | None = None
    scan_id: str | None = None

    def row(self, now: datetime | None = None):
        """Retain for five calendar years, mapping leap day to February 28."""
        instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        stamp = instant.isoformat(timespec="microseconds")
        try:
            expiry = instant.replace(year=instant.year + 5)
        except ValueError:
            expiry = instant.replace(year=instant.year + 5, day=28)
        return {MONTH: stamp[:7], EVENT_ID: stamp + "#" + uuid4().hex,
                EXPIRES: int(expiry.timestamp()), **self.model_dump(exclude_none=True)}

    def write(self, db):
        """Require a durable event before returning sensitive data."""
        db.Table(TABLE).put_item(Item=self.row(), ConditionExpression=UNIQUE)

    def commit(self, table, operation):
        """Pair a history mutation with its audit record."""
        table.meta.client.transact_write_items(TransactItems=[
            operation, {PUT: {TABLE_NAME: TABLE, ITEM: self.row(), CONDITION: UNIQUE}},
        ])


def save_scan(table, item, action, **conditions):
    """Commit the final result and its audit entry together, preserving claim checks."""
    result = item["result"]
    outcome = result if result in {"Not in roster", "Multiple roster matches", "Roster unavailable",
                                   "Scan failed", "Unreadable"} else "matched"
    event = Event(action=action, actor=item["user_email"], outcome=outcome,
                  query=item.get("plate"), scan_id=item["sk"])
    event.commit(table, {PUT: {TABLE_NAME: table.name, ITEM: item, **conditions}})


def remove_scan(table, job, image):
    """Return False for a concurrent rename, propagating other transaction failures."""
    event = Event(action="delete", actor=job["user_email"], scan_id=job["sk"], outcome="completed")
    try:
        event.commit(table, {DELETE: {TABLE_NAME: table.name, KEY: job,
                                      CONDITION: "attribute_exists(sk) AND "
                                      "(attribute_not_exists(image_key) OR image_key = :image)",
                                      VALUES: {":image": image}}})
    except table.meta.client.exceptions.TransactionCanceledException as exc:
        reasons = exc.response.get("CancellationReasons")
        if reasons and reasons[0].get("Code") == "ConditionalCheckFailed":
            return False
        raise
    return True
