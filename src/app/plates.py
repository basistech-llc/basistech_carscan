# Parse Brivo plate fields for both exact owner lookup and Gemini hints.
# Keep this module independent of the Google SDK for manual lookups.
# Split mixed separators before removing formatting within each number.
# Exclude free-text annotations and count rejected values for the desktop CLI.
# Count parsed plates and protect both roster publishers against stale writes.
from decimal import Decimal
import re

ROSTER_KEY = {"user_email": "plates", "sk": "plates"}
ROWS = "plates"
STAMP = "timestamp"


class RosterError(ValueError):
    """A rejected refresh. Messages omit personal data and are safe to log."""


def clean_text(value) -> str:
    """Repair a missing or mistyped roster field instead of rejecting its record."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool) and value >= 0 and value == int(value):
        return str(int(value))
    return ""


def typed_plate(value) -> str:
    """Keep only the letters and digits that somebody typed, as plates are stored."""
    return re.sub(r"[^A-Z0-9]", "", clean_text(value).upper())


def car_count(rows) -> int:
    """Count distinct plates in raw roster rows, skipping rows that are not records."""
    return len({number for row in rows if isinstance(row, dict)
                for number in parse_plates(clean_text(row.get("plate")))[0]})


def require_similar_size(previous: int, current: int, *, accept_smaller=False):
    """Refuse a refresh that loses over half the cars, which suggests bad source data."""
    if not current:
        raise RosterError("Empty Brivo refresh; keeping previous roster")
    if not accept_smaller and current * 2 < previous:
        raise RosterError(f"Roster fell from {previous} to {current} cars; keeping previous roster")


def replace_roster(table, item, previous):
    """Publish only if the roster we checked has not changed under us."""
    names = {"#rows": ROWS}
    try:
        if ROWS in previous:
            table.put_item(Item=item, ConditionExpression="#rows = :old", ExpressionAttributeNames=names,
                           ExpressionAttributeValues={":old": previous[ROWS]})
        else:
            table.put_item(Item=item, ConditionExpression="attribute_not_exists(#rows)", ExpressionAttributeNames=names)
    except table.meta.client.exceptions.ConditionalCheckFailedException as exc:
        raise RosterError("Roster changed during refresh; retry with a fresh download") from exc


def plate_number(text: str) -> str:
    return re.sub(r"[ -]", "", text).upper()


def parse_plates(text: str) -> tuple[list[str], int]:
    """Return valid numbers and the number of unsupported entries."""
    numbers = []
    skipped = 0
    for value in re.split(r"[,;&/]|\s+-\s+", text.partition("(")[0]):
        # Older Brivo entries also join two full plates with an unspaced dash.
        parts = value.split("-")
        if not all(len(part.replace(" ", "")) > 4 for part in parts):
            parts = [value]
        for part in parts:
            number = plate_number(part)
            if re.fullmatch("[a-zA-Z0-9 -]+", part) and 1 <= len(number) <= 10:
                numbers.append(number)
            else:
                skipped += 1
    return numbers, skipped
