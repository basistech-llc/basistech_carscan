# Exercise the standalone scanner without credentials or billable requests.
# A loopback server receives real Google SDK requests and serves fixed
# Gemini responses so tests can inspect the wire format and redaction.
# Small local photos cover orientation, batch ordering and file errors.
# Check that ambiguous results stay distinct from operational failures.
import io
import json
import socket
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

from google import genai
from google.oauth2.credentials import Credentials
from PIL import Image
import pytest

from tools import brivo_changes, brivo_refresh, gemini_scan as scanner


def test_audit_change_summary():
    """Keep the edited user distinct from the administrator and discard private values."""
    event = brivo_changes.Event.model_validate({
        "uuid": "change", "processed": "2026-07-01T02:00:05Z", "occurred": "2026-07-01T02:00:00Z",
        "securityAction": {"action": "Modify User"}, "actor": {"id": 99, "name": "Private"},
        "eventObject": {"id": 23, "name": "Private"},
        "eventData": {"propertyChanges": [{"property": "cf_Auto 2 Registration-Plate Number",
                                           "previousValue": "", "currentValue": "PRIVATE"}]}})
    assert event.summary() == "2026-06-30 10:00:00 PM EDT  Modify User  target=23  cf_Auto 2 Registration-Plate Number"
    assert "private" not in event.model_dump_json().lower()


@pytest.fixture
def desktop_table(tmp_path, monkeypatch):
    # Start in an isolated directory so test records cannot enter desktop totals.
    for name in ("etc", "bin"):
        (tmp_path / name).symlink_to(Path(name).resolve(), target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWS_REGION", "us-east-2")
    monkeypatch.setenv("AWS_ENDPOINT_URL_DYNAMODB", "https://invalid.example")
    monkeypatch.delenv("CARSCAN_PRICING_API_KEY", raising=False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with scanner.desktop_db(port) as table:
        assert table.meta.client.meta.endpoint_url == f"http://127.0.0.1:{port}"
        yield table


def test_batch(tmp_path, capsys, desktop_table):
    image = Image.new("RGB", (30, 10))
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private"
    image.save(tmp_path / "a.JPG", exif=exif)
    (tmp_path / "b.png").write_bytes(b"invalid")
    image.save(tmp_path / "c.png")
    image.save(tmp_path / "d.png")
    roster = tmp_path / "plates.json"
    roster.write_text('[{"plate":"A 123 & B456 (private)","firstName":"private","state":"ma"}]')
    paths = list(scanner.photos([tmp_path]))
    assert paths == list(scanner.photos([tmp_path / name for name in ("a.JPG", "b.png", "c.png", "d.png")]))
    with Image.open(io.BytesIO(scanner.photo_bytes(paths[0]))) as decoded:
        assert decoded.size == (640, 480) and not decoded.getexif()
        assert decoded.getpixel((320, 250))[0] < 20  # Rotated upright, no enlargement.
        assert decoded.getpixel((330, 240))[0] > 90

    requests = []
    replies = iter(['{"plate":"001ABC","state":null,"readable":true}',
                    '{"plate":null,"state":null,"readable":false}'])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            if len(requests) == 3:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"responseId":"local-sdk-test","usageMetadata":{"promptTokenCount":100,"cachedContentTokenCount":20,"candidatesTokenCount":5,"thoughtsTokenCount":10}, "candidates": [{"finishReason": "STOP",
                "content": {"role": "model", "parts": [{"text": next(replies)}]}}]}).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with genai.Client(vertexai=True, project="test-project", location="global",
                              credentials=Credentials("offline"),
                              http_options=genai.types.HttpOptions(api_version="v1", timeout=3000,
                                  base_url=f"http://127.0.0.1:{server.server_port}")) as client:
                output = tmp_path / "report.html"
                with output.open("x") as report:
                    assert scanner.scan(paths, scanner.roster(roster), client, report, tmp_path / "pending", desktop_table) == 1
        finally:
            server.shutdown()
            thread.join()
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows[0]["reading"] == {"plate":"001ABC","state":None,"readable":True}
    assert "error" in rows[1] and "reading" not in rows[1]
    assert rows[2]["reading"] == {"plate":None,"state":None,"readable":False}
    html = output.read_text()
    assert html.count('<img loading="lazy"') == 3 and "base64" not in html
    assert 'src="a.JPG"' in html and 'src="c.png"' in html
    latest = tmp_path / "plate-review.html"
    latest.write_text("old sample")
    scanner.publish_latest(output)
    assert latest.read_text() == html and html.count("<article>") == len(paths)
    assert 'href="a.JPG"' in html and "001ABC" in html and "Unknown state" in html
    assert "Unreadable" in html and "Error · UnidentifiedImageError" in html
    assert "private" not in html
    assert not list((tmp_path / "pending").glob("*.json"))
    calls = [scanner.Call.model_validate(row) for row in desktop_table.scan()["Items"]
             if row.get("response_id") == "local-sdk-test"]
    assert len(calls) == 2 and len(requests) == 3
    rejected, = [scanner.Call.model_validate(r) for r in desktop_table.scan()["Items"] if r.get("outcome", "").endswith("HTTP 403")]
    assert rejected.estimated_usd is None and rejected.elapsed_ms >= 0
    assert all(c.outcome == "ok" and str(c.estimated_usd) == "0.000234" for c in calls)
    for url, body in requests:
        assert body["generationConfig"]["thinkingConfig"]["thinking_level"] == "LOW"
        assert "locations/global/publishers/google/models/gemini-4-hydrogen:generateContent" in url
        prompt, photo = body["contents"][0]["parts"]
        assert "private" not in prompt["text"]
        assert json.loads(prompt["text"].splitlines()[-1]) == [
            {"plate":"A123","state":"MA"}, {"plate":"B456","state":"MA"}]
        assert "image/jpeg" in photo["inlineData"].values()
        assert photo["inlineData"]["data"]


def test_report_link(tmp_path):
    path = tmp_path / "a #<b>.jpg"
    Image.new("RGB", (200, 500)).save(path)
    row = scanner.report_row(scanner.Result(file=path, preview=True), True, tmp_path / "reports")
    assert 'href="../a%20%23%3Cb%3E.jpg"' in row
    assert 'src="../a%20%23%3Cb%3E.jpg"' in row
    assert "a #&lt;b&gt;.jpg" in row and "Preview only" in row


@pytest.mark.parametrize("payload", ['{"readable":false,"plate":"XYZ","state":null}',
                                    '{"readable":true,"plate":"0?","state":"MA"}'])
def test_contradictory_output(payload):
    with pytest.raises(ValueError):
        scanner.Reading.model_validate_json(payload)



def test_roster_refresh_order(tmp_path, desktop_table, capsys):
    """A failed local export must leave the second database untouched."""
    schema = json.loads(Path("etc/dynamodb_cala_garage_scans.json").read_text())
    schema["TableName"] = "remote-test"
    desktop_table.meta.client.create_table(**schema)
    remote = type(desktop_table)("remote-test", client=desktop_table.meta.client)
    remote.wait_until_exists()
    rows = [{"plate": "PRIVATE", "firstName": "Nobody", "lastName": "Test", "id": 1}]
    export = tmp_path / "all_plates.json"
    with pytest.raises(FileNotFoundError):
        brivo_refresh.publish(rows, desktop_table, remote, tmp_path / "missing" / "file")
    key = brivo_refresh.KEY
    assert desktop_table.get_item(Key=key)["Item"]["plates"] == rows
    assert "Item" not in remote.get_item(Key=key)
    brivo_refresh.publish(rows, desktop_table, remote, export)
    assert json.loads(export.read_text()) == rows
    assert desktop_table.get_item(Key=key)["Item"] == remote.get_item(Key=key)["Item"]
    out = capsys.readouterr().out
    assert out.index("Local roster verified") < out.index("Writing the same roster") < out.index("Remote roster verified")
    assert "PRIVATE" not in out and "Nobody" not in out
    before = [{"plate": f"TST{n}"} for n in range(3)]
    remote.put_item(Item={**key, "plates": before})
    for candidate, override in (([{"plate": "???"}], True), ([{"plate": "ONE"}], False)):
        with pytest.raises(brivo_refresh.RosterError):
            brivo_refresh.publish(candidate, desktop_table, remote, export, accept_smaller=override)
        assert desktop_table.get_item(Key=key)["Item"]["plates"] == json.loads(export.read_text()) == rows
        assert remote.get_item(Key=key)["Item"]["plates"] == before
    brivo_refresh.publish(rows, desktop_table, remote, export, accept_smaller=True)
    assert remote.get_item(Key=key)["Item"]["plates"] == rows
