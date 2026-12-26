# Evaluate Gemini plate recognition independently of CarScan's AWS pipeline.
# Expand local photo batches, orient each image and discard its metadata.
# Optionally supply only plate and state hints from an exported roster.
# Send each photo separately using Google Application Default Credentials.
# Write JSON lines and a local HTML contact sheet with links to originals.
# Keep request failures distinct from successful but unreadable photographs.
# Persist timings and estimated charges only in the desktop DynamoDB Local.
import argparse
from datetime import datetime
from html import escape
import io
import os
from pathlib import Path
import shutil
import sys
from contextlib import contextmanager
from tempfile import NamedTemporaryFile
from typing import TextIO
from urllib.parse import quote

from google import genai
from google.genai import errors
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
from pydantic import BaseModel, TypeAdapter

from src.app.gemini import Hint, Reading, normalize, prompt_for, client_for, recognize
from tools.local_db import local_db
from src.app.usage import Call, Rates, sync_pending, refresh_prices

PENDING = Path("var/pending-usage")
LATEST = Path("var/plate-review.html")
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
register_heif_opener()


class Result(BaseModel):
    file: Path
    reading: Reading | None = None
    error: str | None = None
    preview: bool = False


def roster(path: Path) -> list[Hint]:
    rows = TypeAdapter(list[Hint]).validate_json(path.read_bytes())
    hints, skipped = normalize(rows)
    print(f"{len(hints)} roster hints, {skipped} skipped", file=sys.stderr)
    return hints


def photos(paths: list[Path]):
    for path in paths:
        if path.is_dir():
            yield from sorted(p for p in path.iterdir()
                              if p.is_file() and p.suffix.lower() in EXTENSIONS)
        else:
            yield path


def photo_bytes(path: Path) -> bytes:
    if path.suffix.lower() not in EXTENSIONS:
        raise ValueError("Unsupported photo type")
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        frame = Image.new("RGB", (640, 480), (114, 114, 114))
        image.thumbnail(frame.size, Image.Resampling.LANCZOS)
        frame.paste(image, ((frame.width - image.width) // 2, (frame.height - image.height) // 2))
        output = io.BytesIO()
        frame.save(output, "JPEG", quality=95)
        return output.getvalue()


HEADER = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CarScan · Plate review</title>
<style>
body{font:16px system-ui;color:#162f42;background:#f4f6f8;margin:32px auto;max-width:840px;padding:0 16px}
h1{font-size:28px;margin:0}p{color:#506578;margin:8px 0 24px}
article{display:flex;align-items:center;gap:5%;background:white;margin:12px 0;
border:1px solid #dce3e9;border-radius:12px;overflow:hidden;padding-right:12px}
a,.missing{width:min(256px,48%);aspect-ratio:1;flex:none;background:#152431;display:grid;
place-items:center;color:white}
a{position:relative}
img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;cursor:zoom-in}
div{overflow-wrap:anywhere}small{color:#506578}strong{display:block;font:700 clamp(18px,4vw,36px) monospace;margin:8px 0}
.issue{color:#924309}
</style>
<h1>CarScan · Plate review</h1>
<p>Gemini 4 Hydrogen · Select a photo to open the original in a new tab.</p>
"""


def report_row(result: Result, has_photo: bool, directory: Path) -> str:
    name = escape(result.file.name)
    preview = '<span class="missing">No preview</span>'
    if has_photo:
        link = quote(os.path.relpath(result.file.absolute(), directory))
        preview = (f'<a href="{link}" target="_blank" rel="noopener">'
                   f'<img loading="lazy" src="{link}" alt="Open {name}"></a>')
    reading = result.reading
    if reading and reading.readable:
        detail = f'<strong>{escape(reading.plate or "")}</strong>{reading.state or "Unknown state"}'
    else:
        status = "Preview only" if result.preview else "Unreadable"
        if result.error:
            status = f"Error · {escape(result.error)}"
        detail = f'<strong class="issue">{status}</strong>'
    return f'<article>{preview}<div><small>{name}</small>{detail}</div></article>'


def scan(paths: list[Path], hints: list[Hint], client: genai.Client | None, report: TextIO,
         pending: Path = PENDING, table=None) -> int:
    rates = Rates()
    if client is not None:
        pending.mkdir(parents=True, exist_ok=True)
        snapshot = pending.parent / "gemini-prices.json"
        if snapshot.is_file():
            rates = Rates.model_validate_json(snapshot.read_bytes())
    print(HEADER, f"<p>{len(paths)} photos</p>", file=report)
    prompt = prompt_for(hints)
    failed = False
    for path in paths:
        result = Result(file=path)
        photo = None
        call = None
        try:
            photo = photo_bytes(path)
            if client is None:
                result.preview = True
            else:
                call = Call(rates=rates)
                result.reading = recognize(client, photo, prompt, call)
                call.outcome = "ok"
        except Exception as exc:  # Isolate files and avoid echoing API payloads.
            failed = True
            result.error = type(exc).__name__
            if isinstance(exc, errors.APIError):
                result.error += f" HTTP {exc.code}"
        if call:
            if result.error:
                call.outcome = result.error
            with NamedTemporaryFile(dir=pending, delete=False, mode="w") as temp:
                temp.write(call.model_dump_json())
            record = pending / f"{call.call_id}.json"
            Path(temp.name).replace(record)
            if table is not None:
                try:
                    call.save(table)
                    record.unlink(missing_ok=True)
                except Exception as exc:
                    print(f"Usage queued locally ({type(exc).__name__}). Retry with make gemini-sync.", file=sys.stderr)
                    failed = True
        print(result.model_dump_json(exclude_unset=True), flush=True)
        print(report_row(result, photo is not None, Path(report.name).parent), file=report, flush=True)
    print("</html>", file=report)
    return int(failed)


def publish_latest(output: Path) -> None:
    latest = output.with_name(LATEST.name)
    with NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        with output.open("rb") as source:
            shutil.copyfileobj(source, temp)
    Path(temp.name).replace(latest)
    print(f"Latest report: {latest.absolute()}", file=sys.stderr)


@contextmanager
def desktop_db(port: int = 18430):
    with local_db(port) as table:
        if key := os.getenv("CARSCAN_PRICING_API_KEY"):
            try:
                refresh_prices(table, key)
            except Exception as exc:
                print(f"Using saved prices. Pricing refresh failed ({type(exc).__name__}).", file=sys.stderr)
        sync_pending(table, PENDING)
        yield table


def main() -> int:
    parser = argparse.ArgumentParser(description="Read US plates with Gemini Hydrogen")
    parser.add_argument("paths", nargs="*", type=Path, help="photo or flat directory")
    parser.add_argument("--plates", type=Path, help="send plate/state hints from this JSON export")
    parser.add_argument("--project", default=os.getenv("GOOGLE_CLOUD_PROJECT"))
    parser.add_argument("--dry-run", action="store_true", help="prepare photos offline")
    parser.add_argument("--html", type=Path, help="new report file (default: var/plates-TIMESTAMP.html)")
    parser.add_argument("--sync", action="store_true", help="retry pending local usage writes")
    args = parser.parse_args()
    if args.sync:
        with desktop_db():
            return 0
    try:
        paths = list(photos(args.paths))
        hints = roster(args.plates) if args.plates else []
    except (ValueError, OSError) as exc:
        parser.error(f"Cannot read inputs or roster ({type(exc).__name__})")
    if not paths:
        parser.error("No photos found")
    if not args.dry_run and not args.project:
        parser.error("Supply --project or GOOGLE_CLOUD_PROJECT")
    output = args.html or Path(datetime.now().strftime("var/plates-%Y%m%d-%H%M%S-%f.html"))
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        stream = output.open("x", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    with stream:
        print(f"HTML report: {output.absolute()}", file=sys.stderr)
        if args.dry_run:
            return scan(paths, hints, None, stream)
        with desktop_db() as table, client_for(args.project, 90000) as client:
            status = scan(paths, hints, client, stream, table=table)
    if not args.html:
        publish_latest(output)
    return status


if __name__ == "__main__":
    sys.exit(main())
