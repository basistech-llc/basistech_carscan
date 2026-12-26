# Inspect recent Brivo user and custom-field changes without updating the roster.
# Query the audit feed by processing time in bounded, overlapping UTC windows.
# Deduplicate events by UUID and filter exact rolling intervals locally because
# Brivo rounds filter times to hours. Report Eastern times and change metadata.
# An event target is a lookup candidate, not proof of a current user record.
# Keep names, registration values and authentication material out of the output.
import argparse
from datetime import datetime, timedelta, timezone
import time

from pydantic import AwareDatetime, BaseModel, ConfigDict

from src.app import brivo
from src.app.usage import EASTERN

AUDIT = "/events/audit"
FILTER = "filter"
PAGE = 100


class Target(BaseModel):
    id: int | str | None = None


class Action(BaseModel):
    action: str


class Change(BaseModel):
    property: str | None = None


class Details(BaseModel):
    propertyChanges: list[Change] | None = None


class Event(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    uuid: str
    processed: AwareDatetime
    occurred: AwareDatetime
    securityAction: Action
    eventObject: Target | None = None
    eventData: Details | None = None

    def summary(self):
        target = self.eventObject.id if self.eventObject else None
        fields = self.eventData.propertyChanges if self.eventData else None
        names = ", ".join(f.property for f in fields or [] if f.property)
        stamp = self.occurred.astimezone(EASTERN).strftime("%Y-%m-%d %I:%M:%S %p %Z")
        return f"{stamp}  {self.securityAction.action}  target={target or '-'}  {names}".rstrip()


def utc(stamp):
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def recent(client, hours, now):
    end = now.astimezone(timezone.utc)
    start = end - timedelta(hours=hours)
    upper = end.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    events = {}
    while True:
        # Cover partial hours and overlap the next 12-hour window at both ends.
        lower = upper - timedelta(hours=14)
        cursor = upper
        query = f"event_type__eq:user,custom_field;processed__gt:{utc(lower)};processed__lt:{utc(upper)}"
        params = {FILTER: query, brivo.PAGE_SIZE: PAGE}
        while True:
            payload = client.get(AUDIT, params).json()
            rows = [Event.model_validate(r) for r in payload[brivo.DATA]]
            events.update((r.uuid, r) for r in rows if start <= r.processed <= end)
            if not rows or len(rows) < (payload.get("pageSize") or PAGE):
                break
            oldest = min(r.processed for r in rows)
            if oldest >= cursor:
                raise ValueError("Audit pagination stalled. Results may be incomplete.")
            cursor = oldest
            params[brivo.OFFSET] = utc(cursor)
            time.sleep(.25)
        if lower < start:
            break
        upper -= timedelta(hours=12)
    return sorted(events.values(), key=lambda e: (e.processed, e.uuid), reverse=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, choices=(12, 24), default=24)
    args = parser.parse_args()
    client = brivo.BrivoClient()
    with client.session:
        changes = recent(client, args.hours, datetime.now(timezone.utc))
    print(f"{len(changes)} user/custom-field events processed in the last {args.hours} hours")
    for event in changes:
        print(event.summary())


if __name__ == "__main__":
    main()
