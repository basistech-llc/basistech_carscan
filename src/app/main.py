"""Lambda entrypoint and global routing setup for CarScan."""

import os
import platform
from zoneinfo import ZoneInfo
import logging
import time
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict
import mimetypes

from aws_lambda_powertools import Logger
from aws_lambda_powertools.event_handler import APIGatewayHttpResolver, Response, content_types
from aws_lambda_powertools.shared.cookies import Cookie, SameSite
import jwt
from pydantic import BaseModel
import requests
from jinja2 import Environment, FileSystemLoader, TemplateNotFound
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from .carscan import router as carscan_router, handle_s3_event
from . import oidc as oidc_module
from .carscan import refresh_carscan, roster_warning, dynamodb
from .audit import Event
from .constants import ALLOWED_DOMAINS

__version__ = '0.9.1'

logger = Logger(service="APP")
# Respect LOG_LEVEL from env (e.g. DEBUG); do not override
_log_level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
logger.setLevel(getattr(logging, _log_level_name, logging.INFO))
app = APIGatewayHttpResolver(enable_validation=False)
template_dir = os.path.join(os.path.dirname(__file__), 'templates')
jinja_env = Environment(loader=FileSystemLoader(template_dir))

# Session cookie signer uses OIDC config hash (from Secrets Manager) so we don't need a separate secret.
# Changing COOKIE_SALT invalidates all existing session cookies (one-time logout everyone).
COOKIE_SALT = "user_session_workspace_v1"
COOKIE_MAX_AGE = 7 * 24 * 3600  # 7 days


def load_cookie_signer():
    """Return None while Google's sign-in configuration cannot be reached."""
    try:
        return URLSafeTimedSerializer(secret_key=oidc_module.get_oidc_config_hash(), salt=COOKIE_SALT)
    except (requests.RequestException, oidc_module.ProviderUnavailable) as exc:
        logger.error("Google sign-in configuration unavailable (%s)", type(exc).__name__)
        return None


_cookie_signer = None  # Uploads and refreshes never need OIDC discovery.


def cookie_signer_ready() -> bool:
    """Load the signer once per instance. Try again later if Google could not be reached."""
    global _cookie_signer  # pylint: disable=global-statement
    if _cookie_signer is None:
        _cookie_signer = load_cookie_signer()
    return _cookie_signer is not None


GOOGLE_UNAVAILABLE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>CarScan</title></head>
<body><h1>Google is not available</h1><p>CarScan needs Google to sign in and read plates.
<a href="/">Try again</a> in a few minutes.</p></body></html>"""


def _parse_user_session_cookie_value(app_instance: APIGatewayHttpResolver) -> str | None:
    """Extract raw user_session cookie value from event (cookies array or Cookie header)."""
    event = app_instance.current_event
    cookies = getattr(event, "cookies", None)
    if isinstance(cookies, list):
        for item in cookies:
            if not isinstance(item, str):
                continue
            if item.strip().startswith("user_session="):
                try:
                    raw = item.split("user_session=", 1)[1].split(";")[0].strip()
                    return raw if raw else None
                except Exception:  # pylint: disable=broad-except
                    pass
    headers = getattr(event, "headers", None) or {}
    cookie = (headers.get("Cookie") or headers.get("cookie") or "").strip()
    if "user_session=" not in cookie:
        return None
    try:
        raw = cookie.split("user_session=")[1].split(";")[0].strip()
        return raw if raw else None
    except Exception:  # pylint: disable=broad-except
        return None


def allowed_email(email):
    if not isinstance(email, str) or email.count("@") != 1:
        return False
    name, domain = email.split("@")
    return bool(name) and domain.lower() in ALLOWED_DOMAINS


def workspace_email(claims):
    """Require Google's signed Workspace claim as well as the verified address."""
    email = claims.get("email")
    if claims.get("email_verified") is not True or not allowed_email(email):
        return None
    if claims.get("hd") != email.split("@")[1].lower():
        return None
    return email


def _get_email_from_cookie(app_instance: APIGatewayHttpResolver) -> str | None:
    """Verify and deserialize user_session cookie; return email only if valid and non-empty.
    Cookie value must be signed with itsdangerous. Empty or invalid cookie => not signed in.
    """
    raw = _parse_user_session_cookie_value(app_instance)
    if not raw:
        return None
    try:
        email = _cookie_signer.loads(raw, max_age=COOKIE_MAX_AGE)
    except (BadSignature, SignatureExpired, Exception):  # pylint: disable=broad-except
        logger.debug("user_session cookie invalid or expired")
        return None
    if not allowed_email(email):
        return None
    return email.strip()


def check_auth(app_instance: APIGatewayHttpResolver, next_middleware: Callable) -> Response:
    """Verify user_session cookie (set after OIDC login) and inject email into context."""
    email = _get_email_from_cookie(app_instance)
    if not email:
        logger.debug("check_auth: no user_session cookie, returning 401")
        return Response(
            status_code=401,
            content_type=content_types.APPLICATION_JSON,
            body=json.dumps({"error": "Unauthorized", "t": time.time()}),
        )
    app_instance.append_context(user_email=email)
    if hasattr(app_instance, "context") and isinstance(app_instance.context, dict):
        app_instance.context["user_email"] = email
    return next_middleware(app_instance)


def conditional_api_auth(app_instance: APIGatewayHttpResolver, next_middleware: Callable) -> Response:
    """Run check_auth only for /api/* so that include_router does not apply auth globally."""
    path = getattr(app_instance.current_event, "path", None) or getattr(
        app_instance.current_event, "raw_path", ""
    ) or "/"
    if path.startswith("/api"):
        return check_auth(app_instance, next_middleware)
    return next_middleware(app_instance)


# Apply auth only for /api/* (include_router merges router middlewares into app globally)
app.use(middlewares=[conditional_api_auth])
app.include_router(carscan_router, prefix="/api")


@app.get("/auth/login")
def auth_login() -> Response:
    """Redirect to Google OIDC authorization URL."""
    try:
        config = oidc_module.get_oidc_config()
        auth_url, _ = oidc_module.build_oidc_authorization_url_stateless(openid_config=config)
        return Response(
            status_code=302,
            headers={"Location": auth_url},
            body="",
        )
    except Exception:  # pylint: disable=broad-except
        logger.exception("OIDC login failed")
        return Response(
            status_code=503,
            content_type=content_types.APPLICATION_JSON,
            body='{"error":"Login temporarily unavailable (OIDC login failed)"}',
        )

@app.get("/auth/callback")
def auth_callback() -> Response:
    """Handle OIDC redirect: exchange code for tokens, set session cookie, redirect to /."""
    params = app.current_event.query_string_parameters or {}
    # API Gateway may send multi-value params as lists; use first value
    callback_params = {}
    for k, v in params.items():
        callback_params[k] = v[0] if isinstance(v, list) else v
    try:
        config = oidc_module.get_oidc_config()
        result = oidc_module.handle_oidc_redirect_stateless(
            openid_config=config,
            callback_params=callback_params,
        )
        email = workspace_email(result["claims"])
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("OIDC callback failed (%s)", exc if isinstance(exc, oidc_module.LoginError) else type(exc).__name__)
        Event(action="login", actor=None, outcome="failed").write(dynamodb)
        if isinstance(exc, (requests.RequestException, oidc_module.ProviderUnavailable, jwt.PyJWKClientConnectionError)):
            return Response(status_code=503, content_type=content_types.TEXT_HTML, headers=NO_STORE, body=GOOGLE_UNAVAILABLE)
        return Response(
            status_code=400,
            content_type=content_types.APPLICATION_JSON,
            body='{"error":"Login failed"}',
        )
    Event(action="login", actor=email, outcome="success" if email else "denied").write(dynamodb)
    if not email:
        return Response(status_code=403, content_type="text/plain",
                        body="Sign in with an authorized BasisTech Google Workspace account.")
    # Signed cookie so it cannot be tampered with; value must be present for "signed in"
    signed_value = _cookie_signer.dumps(email)
    session_cookie = Cookie(
        name="user_session",
        value=signed_value,
        max_age=COOKIE_MAX_AGE,
        path="/",
        http_only=True,
        same_site=SameSite.LAX_MODE,
        secure=True,
    )
    return Response(
        status_code=302,
        headers={"Location": "/"},
        cookies=[session_cookie],
        body="",
    )


@app.get("/hello")
def hello() -> dict:
    return {"message": "Hello world!"}

@app.get("/hello/<name>")
def hello_name(name):
    logger.info(f"Request from {name} received")
    return {"message": f"hello {name}!"}

@app.get("/")
def serve_index() -> Response:
    """Serve landing page if unauthenticated, otherwise the camera app."""
    email = _get_email_from_cookie(app)
    has_cookie = email is not None
    template_name = "camera.html" if has_cookie else "landing.html"
    logger.info("serve_index has_cookie=%s template=%s", has_cookie, template_name)
    try:
        if has_cookie:
            template = jinja_env.get_template(template_name)
            html = template.render(user_email=email, roster_warning=roster_warning())
        else:
            template_path = Path(__file__).parent / "templates" / template_name
            with template_path.open("r", encoding="utf-8") as f:
                html = f.read()
        return Response(
            status_code=200,
            content_type=content_types.TEXT_HTML,
            headers=NO_STORE,
            body=html,
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("Failed to load template %s: %s", template_name, exc)
        return Response(status_code=404, body="Not Found")


RELEASE_FILE = Path(__file__).with_name("release.json")
NO_STORE = {"Cache-Control": "no-store"}


class Release(BaseModel):
    """Public build metadata, absent when running directly from source."""
    commit: str = "n/a"
    committed_at: datetime | None = None
    deployed_at: datetime | None = None


def release_info() -> Release:
    if RELEASE_FILE.is_file():
        return Release.model_validate_json(RELEASE_FILE.read_bytes())
    return Release()


def eastern_stamp(stamp: datetime | None) -> str:
    if stamp is None:
        return "n/a"
    return stamp.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S %Z")


@app.get("/ver")
def version_report() -> Response:
    """Show the running Python version and the revision packaged by SAM."""
    release = release_info()
    return Response(status_code=200, content_type="text/plain; charset=utf-8", headers=NO_STORE,
                    body=(f"CarScan {__version__}\n"
                          f"Python {platform.python_version()}\n"
                          f"Git commit {release.commit}\n"
                          f"Committed {eastern_stamp(release.committed_at)}\n"
                          f"Deployed {eastern_stamp(release.deployed_at)}\n"))


@app.get("/version")
def get_version():
    deployed = release_info().deployed_at
    return Response(status_code=200, headers=NO_STORE,
                    content_type=content_types.APPLICATION_JSON,
                    body={'version': __version__,
                          'DEPLOYMENT_TIMESTAMP': deployed.isoformat() if deployed else 'n/a'})


@app.get("/auth/logout")
def auth_logout() -> Response:
    """Delete session cookie (Max-Age=0, Expires past) and redirect to landing page."""
    # Same name/path as set cookie; value empty + max_age=0 + expires past so browser removes it
    delete_cookie = Cookie(
        name="user_session",
        value="",
        path="/",
        max_age=0,
        expires=datetime(1970, 1, 1, tzinfo=timezone.utc),
    )
    return Response(
        status_code=302,
        headers={"Location": "/"},
        cookies=[delete_cookie],
        body="",
    )

def render_dynamic_template(template_name: str) -> Response:
    """Helper to find a template, inject query params, and return a Response."""
    # Extract query parameters to pass to the template automatically
    # Example: ?name=Bob becomes {{ name }} in the template
    query_params = app.current_event.query_string_parameters or {}

    try:
        template = jinja_env.get_template(template_name)
        html = template.render(**query_params, path_name=template_name)
        return Response(
            status_code=200,
            content_type=content_types.TEXT_HTML,
            body=html
        )
    except TemplateNotFound:
        logger.warning(f"Template not found: {template_name}")
        return Response(
            status_code=404,
            body="404 - Page Not Found",
            content_type=content_types.TEXT_PLAIN
        )

def get_dir_content(which, proxy: str):
    """Safely finds and reads static files from the /static folder."""
    base_dir = os.path.dirname(__file__)

    # Securely join and resolve the path to prevent directory traversal
    path = os.path.abspath(os.path.join(base_dir, which, proxy))
    static_root = os.path.abspath(os.path.join(base_dir, which))

    if not path.startswith(static_root):
        return None, 403 # Forbidden (Traversal attempt)

    if not os.path.exists(path) or not os.path.isfile(path):
        return None, 404 # Not Found

    mtype, _ = mimetypes.guess_type(path)
    # Ensure common web types are correct
    if path.endswith('.js'):
        mtype = 'application/javascript'
    elif path.endswith('.css'):
        mtype = 'text/css'

    # Read as binary to let Powertools handle auto-Base64 encoding if needed
    with open(path, "rb") as f:
        return f.read(), mtype

@app.get("/static/.+")
def serve_static():
    """Serves CSS, JS, and Images from the static/ directory."""
    file_path = app.current_event.path.replace("/static/", "")

    content, status_or_type = get_dir_content("static",file_path)

    if status_or_type == 403:
        return Response(status_code=403, body="Forbidden", content_type="text/plain")
    if status_or_type == 404:
        return Response(status_code=404, body="File Not Found", content_type="text/plain")

    return Response(
        status_code=200,
        content_type=status_or_type,
        body=content # Powertools auto-encodes binary 'bytes' to Base64
    )

@app.get("/<proxy+>")
def catch_all_templates(proxy):
    """
    Greedy route that catches any other path and tries to find
    a matching .html file in the templates folder.
    """
    logger.info("catch_all_templates(%s)", proxy)
    if not _get_email_from_cookie(app):
        return Response(status_code=401, body="Sign in required")
    return render_dynamic_template(proxy)

def lambda_handler(event: Dict[str, Any], context: Any) -> Any:
    """
    Main Lambda handler.

    Routes:
    - S3 EventBridge notifications for async LPR.
    - EventBridge heartbeats for keep-warm.
    - HTTP API calls via Powertools resolver.
    """
    _method = event.get("requestContext", {}).get("http", {}).get("method") or event.get("httpMethod")
    _path = event.get("requestContext", {}).get("http", {}).get("path") or event.get("rawPath") or event.get("path", "")
    if not _path.startswith("/static/"):
        logger.info("Request: source=%s method=%s path=%s", event.get("source"), _method, _path)

    if event.get("source") == "aws.s3":
        detail = event.get("detail")
        if detail is None or not isinstance(detail, dict):
            logger.error("S3 event missing or invalid detail")
            return {"statusCode": 400, "body": "Missing detail"}
        logger.info("Processing S3 EventBridge trigger")
        return handle_s3_event(detail)

    if event.get("source") == "aws.events":
        if event.get("task") == "refresh-carscan":
            return refresh_carscan()
        cookie_signer_ready()  # A warm instance keeps serving signed-in users if Google then fails.
        return {"warmed": True}

    if not cookie_signer_ready():
        return {"statusCode": 503, "body": GOOGLE_UNAVAILABLE,
                "headers": {"Content-Type": content_types.TEXT_HTML, "Cache-Control": "no-store"}}
    return app.resolve(event, context)
