# Summarize the local crop experiment without contacting any provider.
# Match photos, optional independent labels and completed trials by content ID.
# Reuse full-image trials when the detector abstains, adding detector latency.
# Compare paired requests only and show missing measurements explicitly.
# Keep example photos, readings and all report files in the private run folder.
from collections import Counter
from html import escape
from statistics import median
from math import ceil

from pydantic import BaseModel, TypeAdapter


class Label(BaseModel):
    plate: str
    state: str


def percentile95(values):
    return sorted(values)[ceil(len(values) * .95) - 1]


def report(root, photos, trials, *, label_file=None):
    if not photos:
        raise ValueError("No photos found")
    label_file = label_file or root / "labels.json"
    labels = TypeAdapter(dict[str, Label]).validate_json(label_file.read_bytes()) if label_file.exists() else {}
    times = [p.detect_ms for p in photos]
    counts = Counter(p.route for p in photos)
    full = sum((root / p.ident / "full.jpg").stat().st_size for p in photos)
    sent = sum((root / p.ident / ("crop.jpg" if p.box else "full.jpg")).stat().st_size for p in photos)
    summary = (f"{len(photos)} photos · {counts['crop']} crops · {counts['multiple']} multiple · "
               f"{counts['uncertain'] + counts['tiny']} weak or absent · "
               f"Detection median {median(times):.1f} ms, p95 {percentile95(times):.1f} ms · "
               f"JPEG total {full/1e6:.2f} → {sent/1e6:.2f} MB ({1-sent/full:.1%} smaller)")
    print(summary)
    html = ['''<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>CarScan · Crop experiment</title><style>
body{max-width:1100px;margin:auto;padding:20px;font:16px/1.5 system-ui;color:#16334a}
table{border-collapse:collapse;width:100%;font-size:14px}td,th{text-align:left;padding:8px;border-bottom:1px solid #ccd7df}
img{width:170px;height:112px;object-fit:contain;background:#eef3f7}tr:hover{background:#f5f9fa}
section{overflow:auto}small{display:block;color:#486780}h2{margin-top:32px}</style>
<h1>CarScan · Plate cropping</h1>''', f"<p>{summary}</p>",
            "<p>Detector time includes resizing, inference and crop encoding after decoding. "
            "Full frames are upright 640 × 480 JPEGs. Click to inspect an input.</p>"]
    by_id = {(t.ident, t.variant, t.level): t for t in trials}
    modes = [("full", "HIGH"), ("full", "LOW"), ("crop", "LOW"), ("crop", "HIGH")]

    def get(p, variant, level):
        return by_id.get((p.ident, variant if p.box else "full", level))

    paired = [p for p in photos if all(get(p, *m) for m in modes)]
    if paired:
        html.append("<h2>Paired results</h2><p>SDK time plus detection for crop modes. "
                    "Fallback reuses the corresponding full call. Costs are estimated USD. "
                    "Exact results use only manually transcribed examples with labels.</p>")
        for title, group in [("All", paired), ("Cropped only", [p for p in paired if p.box])]:
            if not group:
                continue
            html.append(f"<h3>{title}</h3><section><table><tr><th>Mode<th>N<th>Median<th>p95"
                        "<th>USD<th>Readable<th>Plate<th>Plate + state</tr>")
            for variant, level in modes:
                rows = [get(p, variant, level) for p in group]
                ms = [r.call.elapsed_ms + (p.detect_ms if variant == "crop" else 0)
                      for r, p in zip(rows, group, strict=True)]
                prices = [r.call.estimated_usd for r in rows]
                cost = "unknown" if None in prices else f"{sum(prices):.4f}"
                labeled = [(r.reading, labels[r.ident]) for r in rows if r.ident in labels]
                correct = [(reading, label) for reading, label in labeled if reading.plate == label.plate]
                exact = sum(r.state == label.state for r, label in correct)
                stats = [f"{variant} {level}", len(rows), f"{median(ms)/1000:.2f}s", f"{percentile95(ms)/1000:.2f}s",
                         cost, sum(r.reading.readable for r in rows), f"{len(correct)}/{len(labeled)}", f"{exact}/{len(labeled)}"]
                print(title, *stats)
                html.append("<tr>" + "".join(f"<td>{v}</td>" for v in stats) + "</tr>")
            html.append("</table></section>")
    else:
        html.append("<p>No complete four-way Gemini comparisons in this report.</p>")
    html.append("<h2>Photo review</h2><section><table><tr><th>Frame<th>Crop or fallback<th>Detection")
    if trials:
        html.extend(f"<th>{v} {level}" for v, level in modes)
    html.append("</tr>")
    for p in sorted(photos, key=lambda x: x.source):
        def picture(name):
            url = f"{p.ident}/{name}.jpg"
            return f'<a href="{url}"><img alt="{name}" loading="lazy" src="{url}"></a>'
        second = picture("crop") if p.box else "Full frame"
        html.append(f'<tr><td>{picture("full")}<td>{second}<td>{p.route} · {p.confidence:.0%}'
                    f'<small>{p.detect_ms:.1f} ms · {escape(p.source.name)}</small>')
        if trials:
            for mode in modes:
                result = get(p, *mode)
                if result:
                    read = result.reading
                    html.append(f'<td>{read.plate or "Unreadable"} {read.state or ""}<small>{result.call.elapsed_ms} ms</small>')
                else:
                    html.append("<td>Pending")
        html.append("</tr>")
    html.append("</table></section>")
    path = root / ("comparison.html" if trials else "detection.html")
    path.write_text("\n".join(html), encoding="utf-8")
    print(path.absolute())
