# Parse Brivo plate fields for both exact owner lookup and Gemini hints.
# Keep this module independent of the Google SDK for manual lookups.
# Split mixed separators before removing formatting within each number.
# Exclude free-text annotations and count rejected values for the desktop CLI.
# Only normalized plate numbers leave this parser, never names or user IDs.
import re


class RosterError(ValueError):
    """A rejected refresh. The message holds counts only, so it is safe to log."""


def clean_text(value) -> str:
    """Repair a missing or mistyped roster field instead of rejecting its record."""
    return "" if value is None else str(value).strip()


def typed_plate(value) -> str:
    """Keep only the letters and digits that somebody typed, as plates are stored."""
    return re.sub(r"[^A-Z0-9]", "", clean_text(value).upper())


def car_count(rows) -> int:
    """Count distinct plates in raw roster rows, skipping rows that are not records."""
    return len({number for row in rows if isinstance(row, dict)
                for number in parse_plates(clean_text(row.get("plate")))[0]})


def require_similar_size(previous: int, current: int):
    """Refuse a refresh that loses over half the cars, which suggests bad source data."""
    if current * 2 < previous:
        raise RosterError(f"Roster fell from {previous} to {current} cars; keeping previous roster")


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
