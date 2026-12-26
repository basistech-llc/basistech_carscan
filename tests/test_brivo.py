# Exercise the same HTTP authentication path used by Lambda and the CLI.
# A loopback server captures real request headers and URL-encoded bodies.
# Synthetic credentials distinguish the administrator and password fields.
# The server can reject a grant or require a replacement access token.
# Never load the workstation's credentials or contact a live Brivo endpoint.
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from app import brivo


@pytest.fixture
def local_brivo(tmp_path, monkeypatch):
    calls = []
    credentials = tmp_path / "credentials.json"
    credentials.write_text(json.dumps({
        "API_KEY": "saved-key", "ADMIN_ID": "admin+one", "USER_USERNAME": "different",
        "USER_PASSWORD": "p & = +", "ADMIN_PASSWORD": "other-password",
        "CLIENT_PASSWORD_ID": "client", "CLIENT_PASSWORD_SECRET": "secret",
    }))
    monkeypatch.setattr(brivo, "SECRET_PATH", credentials)
    brivo.get_secrets.cache_clear()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, payload):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_POST(self):
            form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            calls.append((self.path, self.headers, form))
            if form["username"] == ["rejected"]:
                self.reply(401, {"error": "invalid_grant", "error_description": "private"})
            else:
                self.reply(200, {"access_token": f"token-{len(calls)}"})

        def do_GET(self):
            calls.append((self.path, self.headers, None))
            if self.path == "/v1/api/users/1?expand=customFields":
                fields = [{"fieldName": brivo.PLATE_FIELD, "value": "PRIVATE"},
                          {"fieldName": "Auto 2 Registration-Plate Number", "value": "001ABC"},
                          {"fieldName": "Auto 2 Color", "value": "Blue"}]
                self.reply(200, {"id": 1, "customFields": fields})
            elif "expand=" in self.path:
                self.reply(400, {"error": "invalid expansion"})
            elif "pageSize=3" in self.path:
                self.reply(503 if len(calls) == 2 else 200, {"data": []})
            elif "pageSize=2" in self.path:
                self.reply(200, {"count": 3, "data": [{"id": 1}, {"id": 2}] if "offset=0" in self.path else []})
            elif "pageSize=100" in self.path:
                rows = [{"id": 1, "firstName": "A", "lastName": "B"}]
                self.reply(200, {"data": rows if "offset=0" in self.path else []})
            elif calls[-2][2]["username"] == ["denied"]:
                self.reply(403, {"error": "forbidden"})
            elif self.headers["Authorization"] == "bearer token-1":
                self.reply(401, {"error": "invalid_token"})
            else:
                self.reply(200, {"data": []})

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(brivo, "TOKEN_URL", base + "/oauth/token")
        monkeypatch.setattr(brivo, "BASE_API", base + "/v1/api")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield calls
        finally:
            server.shutdown()
            thread.join()
            brivo.get_secrets.cache_clear()


@pytest.mark.parametrize("prompt", [False, True])
def test_lambda_headers_and_key_override(local_brivo, monkeypatch, capsys, prompt):
    argv = ["brivo", "--check", "--api-key"]
    if prompt:
        monkeypatch.setattr(brivo, "getpass", lambda _: "temporary$&key")
    else:
        argv.append("temporary$&key")
    monkeypatch.setattr("sys.argv", argv)
    assert brivo.main() == 0
    assert brivo.secret("API_KEY") == "saved-key"
    assert len(local_brivo) == 4
    for index, (path, headers, form) in enumerate(local_brivo):
        assert headers["api-key"] == "temporary$&key"
        if index % 2:
            assert path == "/v1/api/users?offset=0&pageSize=1"
            assert headers["Authorization"] == f"bearer token-{index}"
        else:
            assert path == "/oauth/token"
            assert headers["Authorization"] == "Basic " + base64.b64encode(b"client:secret").decode()
            assert headers["Content-Type"] == "application/x-www-form-urlencoded"
            assert form == {"grant_type": ["password"], "username": ["admin+one"],
                            "password": ["p & = +"]}
    assert capsys.readouterr().out == "OAuth accepted\nUsers API accepted\n"


def test_rejected_grant_stops_before_users(local_brivo, capsys):
    assert brivo.check_access(username="rejected", password="temporary") == 1
    assert len(local_brivo) == 1
    assert local_brivo[0][1]["api-key"] == "saved-key"
    output = capsys.readouterr().out
    assert "OAuth failed: HTTP 401 (invalid_grant)" in output
    assert "private" not in output and "temporary" not in output


def test_save_verified_credentials(local_brivo, monkeypatch, capsys):
    """Exercise both confirmations and the AWS read-back with a stubbed AWS transport."""
    import boto3  # pylint: disable=import-outside-toplevel
    from botocore.stub import Stubber  # pylint: disable=import-outside-toplevel

    answers = iter(["new-admin", "y", "yes"])
    hidden = iter(["temporary-key", "temporary-password"])
    monkeypatch.setattr("sys.argv", ["brivo", "--check", "--api-key", "--prompt-login"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(brivo, "getpass", lambda _: next(hidden))
    expected = {"CLIENT_PASSWORD_ID": "client", "CLIENT_PASSWORD_SECRET": "secret",
                "API_KEY": "temporary-key", "ADMIN_ID": "new-admin", "USER_PASSWORD": "temporary-password"}
    payload = json.dumps(expected, indent=2) + "\n"
    arn = brivo.deployment_secret()
    version = "v" * 32
    manager = boto3.client("secretsmanager", region_name="us-east-2", aws_access_key_id="dummy",
                           aws_secret_access_key="dummy", endpoint_url="http://127.0.0.1:1")
    with Stubber(manager) as stub:
        stub.add_response("get_secret_value", {"SecretString": "{}"}, {"SecretId": arn})
        stub.add_response("put_secret_value", {"VersionId": version}, {"SecretId": arn, "SecretString": payload})
        stub.add_response("get_secret_value", {"SecretString": payload},
                          {"SecretId": arn, "VersionId": version, "VersionStage": "AWSCURRENT"})
        monkeypatch.setattr(boto3, "Session", lambda **kwargs: SimpleNamespace(client=lambda service: manager))
        assert brivo.main() == 0
        stub.assert_no_pending_responses()
    assert local_brivo[0][2]["username"] == [expected["ADMIN_ID"]]
    assert local_brivo[0][2]["password"] == [expected["USER_PASSWORD"]]
    assert brivo.SECRET_PATH.read_text() == payload
    assert brivo.SECRET_PATH.stat().st_mode & 0o777 == 0o600
    assert brivo.get_secrets() == expected
    output = capsys.readouterr().out
    assert "temporary-password" not in output and "temporary-key" not in output


def test_default_no_and_failed_check_never_write(local_brivo, monkeypatch):
    original = brivo.SECRET_PATH.read_bytes()
    prompts = []
    monkeypatch.setattr("builtins.input", lambda question: prompts.append(question) or "")
    assert brivo.check_access(username="rejected", password="wrong", interactive=True) == 1
    assert brivo.check_access(username="denied", password="test", interactive=True) == 1
    assert not prompts
    assert brivo.check_access(interactive=True) == 0
    assert len(prompts) == 2
    assert local_brivo[-1][0].startswith("/v1/api/users")
    assert brivo.SECRET_PATH.read_bytes() == original

def test_refresh_progress(local_brivo):
    messages = []
    rows = brivo.dump_all_plates(progress=messages.append)
    assert [(r["id"], r["plate"]) for r in rows] == [(1, "PRIVATE"), (1, "001ABC")]
    assert [call[0] for call in local_brivo] == [
        "/oauth/token", "/v1/api/users?offset=0&pageSize=100",
        "/v1/api/users/1?expand=customFields", "/v1/api/users?offset=1&pageSize=100"]
    assert all(headers["Authorization"] == "bearer token-1" for _, headers, _ in local_brivo[1:])
    assert "OAuth accepted" in messages[0] and "offset 1" in messages[-1]
    assert "PRIVATE" not in str(messages)

def test_temporary_failure_is_retried(local_brivo):
    assert brivo.BrivoClient().users(0, 3) == ([], None)
    assert [path for path, _, _ in local_brivo] == ["/oauth/token"] + ["/v1/api/users?offset=0&pageSize=3"] * 2


def test_incomplete_page_stops_refresh(local_brivo):
    with pytest.raises(ValueError, match="Incomplete"):
        list(brivo.get_all_users(pageSize=2))
    assert local_brivo[-1][0].endswith("offset=2&pageSize=2")
