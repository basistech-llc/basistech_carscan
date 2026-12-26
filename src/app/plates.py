# Parse Brivo plate fields for both exact owner lookup and Gemini hints.
# Keep this module independent of the Google SDK for manual lookups.
# Split mixed separators before removing formatting within each number.
# Exclude free-text annotations and count rejected values for the desktop CLI.
# Only normalized plate numbers leave this parser, never names or user IDs.
import re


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
