# Validate the crop experiment without sending any photos to Google.
# Exercise upright input sizing, inverse letterboxing and safe fallback.
# Capture SDK requests on loopback to verify the thinking levels.
# Build a small paired report with shared fallback observations.
# Check both time accounting and exact plate plus jurisdiction scoring.
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

from google import genai
from google.oauth2.credentials import Credentials
from PIL import Image

from tools import crop_experiment as crop


def test_experiment_frame(tmp_path):
    source = tmp_path / "original.jpg"
    target = tmp_path / "full.jpg"
    photo = Image.new("RGB", (1600, 1200), "white")
    photo.paste("red", (0, 0, 200, 1200))
    photo.paste("blue", (1400, 0, 1600, 1200))
    exif = Image.Exif()
    exif[274] = 6  # Rotate clockwise to portrait.
    photo.save(source, exif=exif)
    raw = source.read_bytes()
    crop.save_frame(raw, target)
    assert source.read_bytes() == raw
    with Image.open(target) as frame:
        assert frame.size == (640, 480) and not frame.getexif()
        assert frame.getpixel((320, 10))[0] > 240 and frame.getpixel((320, 10))[2] < 15
        assert frame.getpixel((320, 470))[2] > 240 and frame.getpixel((320, 470))[0] < 15
        assert frame.getpixel((120, 240)) == frame.getpixel((520, 240)) == crop.PAD
        assert frame.getpixel((150, 240)) == (255, 255, 255)


def test_select_box():
    hit = [0, 220, 200, 420, 280, 0, .9]
    assert crop.select_box([hit], 1280, 640) == ("crop", (340, 40, 940, 280))
    assert crop.select_box([hit], 640, 1280) == ("crop", (20, 360, 620, 600))
    assert crop.select_box([[0, 0, 0, 120, 60, 0, .9]], 640, 640)[1] == (0, 0, 150, 75)
    assert crop.select_box([hit, hit], 640, 640) == ("multiple", None)
    assert crop.select_box([hit[:-1]+[.55]], 640, 640) == ("uncertain", None)
    assert crop.select_box([], 640, 640) == ("uncertain", None)
    assert crop.select_box([hit], 80, 80) == ("tiny", None)


def test_levels_and_report(tmp_path, capsys):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body["generationConfig"]["thinkingConfig"]["thinking_level"])
            reading = {"plate": "001ABC", "readable": True, "state": "MA"}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"candidates": [{"finishReason": "STOP",
                "content": {"role": "model", "parts": [{"text": json.dumps(reading)}]}}]}).encode())

    photo = crop.Photo(ident="a", source="test.jpg", route="multiple", detect_ms=50, confidence=.9)
    folder = tmp_path / photo.ident
    folder.mkdir()
    path = folder / "full.jpg"
    Image.new("RGB", (200, 100)).save(path)
    (tmp_path / "labels.json").write_text('{"a":{"plate":"001ABC","state":"NH"}}')
    trials = []
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with genai.Client(vertexai=True, project="offline", location="global", credentials=Credentials("offline"),
                              http_options=genai.types.HttpOptions(api_version="v1",
                                  base_url=f"http://127.0.0.1:{server.server_port}")) as client:
                for level in crop.LEVELS:
                    call = crop.Call(rates=crop.Rates())
                    read = crop.recognize(client, path.read_bytes(), "read", call, thinking=level)
                    call.elapsed_ms = 1000
                    trials.append(crop.Trial(ident="a", variant="full", level=level, size=path.stat().st_size,
                                             call=call, reading=read))
        finally:
            server.shutdown()
            thread.join()
    assert seen == ["LOW", "HIGH"]
    crop.report(tmp_path, [photo], trials)
    output = capsys.readouterr().out
    assert "full HIGH 1 1.00s" in output and "crop LOW 1 1.05s" in output
    assert output.count("1/1 0/1") == 4
