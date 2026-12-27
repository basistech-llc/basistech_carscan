import io
import urllib.parse
from http.cookies import SimpleCookie
from datetime import datetime, timezone
import requests

from conftest import http_event
from app import audit, carscan, oidc
from app.main import workspace_email, lambda_handler
from tools import audit_log


def test_token_outage_is_distinct_from_rejected_grant(fake_idp_server, monkeypatch):
    cfg = oidc.load_openid_config(fake_idp_server["discovery"], client_id="test", redirect_uri="https://example.org/")
    cfg.update(hmac_secret="super-secret-hmac", secret_key="test")
    monkeypatch.setattr(oidc, "get_oidc_config", lambda: cfg)
    for code, status in (("unavailable", 503), ("rejected", 400)):
        url, _ = oidc.build_oidc_authorization_url_stateless(openid_config=cfg)
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        event = http_event("GET", "/auth/callback")
        event["queryStringParameters"] = {"code": code, "state": state}
        response = lambda_handler(event, {})
        assert response["statusCode"] == status and not response.get("cookies")
        if status == 503:
            assert "Google is not available" in response["body"] and response["headers"]["Cache-Control"] == "no-store"


def test_callback_log_names_the_cause_without_provider_text(fake_idp_server, monkeypatch, caplog):
    cfg = oidc.load_openid_config(fake_idp_server["discovery"], client_id="test", redirect_uri="https://example.org/")
    cfg.update(hmac_secret="super-secret-hmac", secret_key="test")
    monkeypatch.setattr(oidc, "get_oidc_config", lambda: cfg)
    for error, logged in (("access_denied", "Google returned access_denied"),
                          ("forged\nline", "Google returned unrecognized error")):
        event = http_event("GET", "/auth/callback")
        event["queryStringParameters"] = {"error": error, "error_description": "PRIVATE"}
        assert lambda_handler(event, {})["statusCode"] == 400
        assert logged in caplog.text and "PRIVATE" not in caplog.text and "forged" not in caplog.text


def test_token_errors_name_only_standard_codes():
    unknown = "unrecognized error"
    for body, code in ((b'{"error":"invalid_client","error_description":"PRIVATE"}', "invalid_client"),
                       (b"<html>", unknown), (b"[]", unknown), (b'{"error":["PRIVATE"]}', unknown),
                       (b'{"error":"PRIVATE"}', unknown)):
        reply = requests.Response()
        reply.status_code = 401
        reply.raw = io.BytesIO(body)
        assert oidc.token_error(reply) == f"Token endpoint error 401: {code}"


def test_end_to_end_oidc_stateless(fake_idp_server, monkeypatch):
    """End-to-end OIDC flow: build auth URL, simulate IdP redirect, exchange code and verify claims."""
    cfg = oidc.load_openid_config(
        fake_idp_server["discovery"],
        client_id="client-123",
        redirect_uri="https://app.example.org/auth/callback",
    )
    # include HMAC + client secret the way your code expects
    cfg["hmac_secret"] = "super-secret-hmac"
    cfg["secret_key"] = "client-secret-xyz"

    # Step 1: build authorization URL
    auth_url, _issued = oidc.build_oidc_authorization_url_stateless(openid_config=cfg)

    # Step 2: simulate user hitting IdP and getting redirected back with code/state
    r = requests.get(auth_url, allow_redirects=False, timeout=10)
    assert r.status_code in (301, 302)
    loc = r.headers["Location"]
    parsed = urllib.parse.urlparse(loc)
    qs = dict(urllib.parse.parse_qsl(parsed.query))
    assert "code" in qs and "state" in qs

    # Step 3: exchange code and verify id_token
    result = oidc.handle_oidc_redirect_stateless(
        openid_config=cfg,
        callback_params={"code": qs["code"], "state": qs["state"]},
    )
    claims = result["claims"]
    assert workspace_email(claims) == "alice@basistech.com"
    assert claims["name"] == "Alice Example"

    # Exercise the callback using a fresh grant from the same local IdP.
    monkeypatch.setattr(oidc, "get_oidc_config", lambda: cfg)
    url, _ = oidc.build_oidc_authorization_url_stateless(openid_config=cfg)
    redirect = requests.get(url, allow_redirects=False, timeout=10).headers["Location"]
    event = http_event("GET", "/auth/callback")
    event["queryStringParameters"] = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(redirect).query))
    start = datetime.now(timezone.utc)
    callback = lambda_handler(event, {})
    assert callback["statusCode"] == 302
    cookie = SimpleCookie(callback["cookies"][0])["user_session"]
    assert cookie["max-age"] == "604800"
    assert cookie["secure"] and cookie["httponly"] and cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"
    request = http_event("GET", "/api/history")
    request["cookies"] = [f"user_session={cookie.value}"]
    assert lambda_handler(request, {})["statusCode"] == 200
    logout = lambda_handler(http_event("GET", "/auth/logout"), {})
    cleared = SimpleCookie(logout["cookies"][0])["user_session"]
    assert not cleared.value and cleared["path"] == "/" and "1970" in cleared["expires"]
    rows = audit_log.events(carscan.dynamodb.Table(audit.TABLE), start, datetime.now(timezone.utc))
    row, = rows
    assert row["action"] == "login" and row["actor"] == "alice@basistech.com" and row["outcome"] == "success"
