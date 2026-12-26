# Compare two Gemini thinking levels with and without local plate detection.
# Use the same 640 × 480 JPEG for detection, cropping and full-frame trials.
# Preserve the whole upright photograph with padding when needed.
# Randomize paired calls, reusing identical fallback inputs at each level.
# Save each result privately for resumption and meter calls in DynamoDB Local.
# This desktop experiment never modifies the source photos or production data.
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
import random
import time
from urllib.request import urlopen

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps
from pydantic import BaseModel

from src.app.gemini import Reading, client_for, prompt_for, recognize
from src.app.usage import Call, MODEL as GEMINI_MODEL, Rates
from tools.crop_report import report
from tools.gemini_scan import desktop_db, photos, roster

BASE = Path("var/crop-experiment")
ROOT = BASE / "640x480"
MODEL = BASE / "plate.onnx"
FRAME = (640, 480)
PAD = (114, 114, 114)
URL = "https://github.com/ankandrew/open-image-models/releases/download/assets/yolo-v9-t-640-license-plates-end2end.onnx"
DIGEST = "c3c1026ca7d0585dd88084d68182dd897113712fa734ae1557ca70174440c076"
LEVELS = ("LOW", "HIGH")


class Photo(BaseModel):
    source: Path
    ident: str
    route: str
    detect_ms: float
    confidence: float
    box: tuple[int, int, int, int] | None = None


class Trial(BaseModel):
    ident: str
    variant: str
    level: str
    size: int
    call: Call
    reading: Reading | None = None


def save(path, record):
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as temp:
        temp.write(record.model_dump_json())
    Path(temp.name).replace(path)


def detector():
    if not MODEL.exists():
        with urlopen(URL, timeout=60) as response:
            data = response.read()
        if sha256(data).hexdigest() != DIGEST:
            raise ValueError("Unexpected detector download")
        MODEL.write_bytes(data)
    if sha256(MODEL.read_bytes()).hexdigest() != DIGEST:
        raise ValueError("Detector checksum mismatch")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    return ort.InferenceSession(str(MODEL), options, providers=["CPUExecutionProvider"])


def select_box(rows, width, height):
    hits = [row for row in rows if row[6] >= 0.25]
    if len(hits) > 1:
        return "multiple", None
    if not hits or hits[0][6] < 0.60:
        return "uncertain", None
    scale = min(640 / width, 640 / height)
    left, top = round((640 - round(width * scale)) / 2), round((640 - round(height * scale)) / 2)
    x, y, right, bottom = map(float, hits[0][1:5])
    dx, dy = (right - x) / 4, (bottom - y) / 4
    box = (max(0, round((x - dx - left) / scale)), max(0, round((y - dy - top) / scale)),
           min(width, round((right + dx - left) / scale)), min(height, round((bottom + dy - top) / scale)))
    if box[2] - box[0] < 48 or box[3] - box[1] < 16:
        return "tiny", None
    return "crop", box


def save_frame(raw: bytes, target: Path):
    """Fit the entire photo without magnifying small inputs or retaining EXIF."""
    with Image.open(BytesIO(raw)) as source:
        photo = ImageOps.exif_transpose(source).convert("RGB")
    photo.thumbnail(FRAME, Image.Resampling.LANCZOS)
    frame = Image.new("RGB", FRAME, PAD)
    frame.paste(photo, ((frame.width - photo.width) // 2, (frame.height - photo.height) // 2))
    frame.save(target, quality=95)


def prepare(session, path):
    raw = path.read_bytes()
    ident = sha256(raw).hexdigest()[:20]
    folder = ROOT / ident
    folder.mkdir(exist_ok=True)
    meta = folder / "photo.json"
    frame = folder / "full.jpg"
    if meta.exists() and frame.exists():
        saved = Photo.model_validate_json(meta.read_bytes())
        if not saved.box or (folder / "crop.jpg").exists():
            return saved
    save_frame(raw, frame)
    with Image.open(frame) as source:
        image = source.convert("RGB")
    start = time.perf_counter()
    padded = ImageOps.pad(image, (640, 640), color=PAD)
    tensor = np.asarray(padded, dtype=np.float32).transpose(2, 0, 1)[None] / 255
    rows = session.run(None, {"images": tensor})[0]
    route, box = select_box(rows, *image.size)
    if box:
        image.crop(box).save(folder / "crop.jpg", quality=95)
    elapsed = (time.perf_counter() - start) * 1000
    record = Photo(source=path, ident=ident, route=route, detect_ms=elapsed,
                   confidence=max((float(r[6]) for r in rows), default=0), box=box)
    save(meta, record)
    return record


def run(batch, args):
    prompt = prompt_for(roster(args.plates) if args.plates else [])
    key = sha256((args.project + GEMINI_MODEL + prompt).encode()).hexdigest()[:12]
    output = ROOT / key
    output.mkdir(exist_ok=True)
    tasks = [(p.ident, v, level) for p in batch for v in (("full", "crop") if p.box else ("full",))
             for level in LEVELS]
    random.Random(42).shuffle(tasks)
    rates = Rates()
    snapshot = Path("var/gemini-prices.json")
    if snapshot.exists():
        rates = Rates.model_validate_json(snapshot.read_bytes())
    print(f"Results {output} · {len(tasks)} unique requests before resume", flush=True)
    with desktop_db() as table, client_for(args.project, 90000) as client:
        def request(task):
            ident, variant, level = task
            target = output / f"{ident}-{variant}-{level}.json"
            data = (ROOT / ident / f"{variant}.jpg").read_bytes()
            call = Call(rates=rates)
            trial = Trial(ident=ident, variant=variant, level=level, size=len(data), call=call)
            try:
                trial.reading = recognize(client, data, prompt, call, thinking=level)
                call.outcome = "ok"
            except Exception as exc:
                call.outcome = f"{type(exc).__name__} {getattr(exc, 'code', '')}".strip()
                target = output / f"failed-{call.call_id}.json"
            save(target, trial)
            save(output / f"pending-{call.call_id}.json", call)
            return call

        def meter(path):
            Call.model_validate_json(path.read_bytes()).save(table)
            path.unlink()

        for pending in output.glob("pending-*.json"):
            meter(pending)
        remaining = [t for t in tasks if not (output / ("-".join(t) + ".json")).exists()]
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for offset in range(0, len(remaining), 20):
                calls = list(pool.map(request, remaining[offset:offset + 20]))
                for call in calls:
                    meter(output / f"pending-{call.call_id}.json")
                errors = [c.outcome for c in calls if c.outcome != "ok"]
                print(f"{offset + len(calls)}/{len(remaining)} errors={errors}", flush=True)
                if errors and len(errors) == len(calls):
                    raise SystemExit("No successful responses in batch")
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", help="enable billable Gemini comparisons")
    parser.add_argument("--plates", type=Path)
    parser.add_argument("--results", type=Path, help="rebuild a report offline from a trial directory")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.results and (not args.results.is_dir() or args.results.resolve().parent != ROOT.resolve()):
        parser.error(f"--results must be a trial directory under {ROOT}")
    session = detector()
    paths = list(photos([Path("var/uploads"), Path("var/test-images")]))[:args.limit]
    batch = list({p.ident: p for p in (prepare(session, path) for path in paths)}.values())
    print(f"{len(paths)} images, {len(batch)} distinct, {sum(bool(p.box) for p in batch)} cropped", flush=True)
    output = args.results
    if args.project and output:
        parser.error("Choose a new run or an offline report")
    if args.project:
        output = run(batch, args)
    trials = [Trial.model_validate_json(path.read_bytes()) for level in LEVELS
              for path in output.glob(f"*-{level}.json")] if output else []
    report(ROOT, batch, trials, label_file=BASE / "labels.json")


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main()
