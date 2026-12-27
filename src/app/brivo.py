import functools
import json
import base64
import urllib
import urllib.parse
from pathlib import Path
import argparse
from contextvars import ContextVar
from getpass import getpass
from typing import Final
import logging
import os
import re
import shlex
import sys
import tomllib
import time
from tempfile import NamedTemporaryFile

import boto3
import requests
from pydantic import BaseModel, ConfigDict, Field

from .plates import clean_text

SECRET_PATH = Path(__file__).parent.parent.parent / "secrets" / "brivo_combined_secrets.json"
DEFAULT_TIMEOUT = 5
MAX_ATTEMPTS = 3
MAX_RETRY_DELAY = 10
LOGIN_DELAYS = (5, 10, 30, 60)  # Seconds before each login retry. Then give up.
TRANSIENT_STATUS = (429, 500, 502, 503, 504)
API_KEY_FIELD = "API_KEY"
API_KEY_HEADER = "api-key"
AUTH_HEADER = "Authorization"
ACCESS_TOKEN = "access_token"
USERS = "/users"
OFFSET = "offset"
PAGE_SIZE = "pageSize"
EXPAND = "expand"
CUSTOM_FIELDS = "customFields"
DATA = "data"
COUNT = "count"
_cli_key: ContextVar[str | None] = ContextVar("brivo_cli_key", default=None)

# basistech configuration

TOKEN_URL = 'https://auth.brivo.com/oauth/token'
BASE_API = 'https://api.brivo.com/v1/api'
PLATE_FIELD = "Auto Registration - Plate Number"
PLATE_FIELDS = (PLATE_FIELD, "Auto 2 Registration-Plate Number")
PLATE_CUSTOM_FIELD_ID = 629120  # from your HAR (Auto Registration - Plate Number)
_CF_ID_CACHE = {}

OPERATOR_EQ="eq"
OPERATOR_CONTAINS="contains"
OPERATOR_STARTS="startswith"

logger: Final = logging.getLogger(__name__)

@functools.lru_cache(maxsize=1)
def get_secrets():
    try:
        with SECRET_PATH.open("r") as f:
            return json.load(f)
    except FileNotFoundError:
        pass
    secret_arn = os.environ.get("BRIVO_SECRET_ARN")
    if not secret_arn:
        raise RuntimeError("BRIVO_SECRET_ARN environment variable is not set")
    client = boto3.client("secretsmanager")
    response = client.get_secret_value(SecretId=secret_arn)
    raw = json.loads(response["SecretString"])
    return raw

def secret(v):
    if v == API_KEY_FIELD and _cli_key.get() is not None:
        return _cli_key.get()
    return get_secrets()[v]

class Credentials(BaseModel):
    """The five password-grant fields shared with the deployed Lambda."""
    model_config = ConfigDict(frozen=True, str_min_length=1, hide_input_in_errors=True)
    CLIENT_PASSWORD_ID: str = Field(repr=False)
    CLIENT_PASSWORD_SECRET: str = Field(repr=False)
    API_KEY: str = Field(repr=False)
    ADMIN_ID: str = Field(repr=False)
    USER_PASSWORD: str = Field(repr=False)

    @classmethod
    def configured(cls, username=None, password=None):
        return cls(CLIENT_PASSWORD_ID=secret("CLIENT_PASSWORD_ID"),
                   CLIENT_PASSWORD_SECRET=secret("CLIENT_PASSWORD_SECRET"),
                   API_KEY=secret(API_KEY_FIELD),
                   ADMIN_ID=username if username is not None else secret("ADMIN_ID"),
                   USER_PASSWORD=password if password is not None else secret("USER_PASSWORD"))

    def formatted(self):
        return self.model_dump_json(indent=2) + "\n"


def get_token(credentials: Credentials | None = None):
    creds = credentials or Credentials.configured()
    basic = base64.b64encode(f"{creds.CLIENT_PASSWORD_ID}:{creds.CLIENT_PASSWORD_SECRET}".encode()).decode()
    headers = {
        AUTH_HEADER: f'Basic {basic}',
        API_KEY_HEADER: creds.API_KEY,
        'Content-type': 'application/x-www-form-urlencoded'
    }
    params = {'grant_type': 'password', 'username': creds.ADMIN_ID, 'password': creds.USER_PASSWORD}

    resp = requests.post(TOKEN_URL, headers=headers, data=urllib.parse.urlencode(params),
                         timeout=DEFAULT_TIMEOUT, allow_redirects=False)
    resp.raise_for_status()
    return resp.json()


class BrivoClient:
    """Share the Lambda password grant and authenticated GET across Brivo callers."""

    def __init__(self, credentials: Credentials | None = None):
        self.credentials = credentials or Credentials.configured()
        self.token = self._login()
        self.session = requests.Session()

    def _login(self):
        """Back off through an outage. Rejected credentials fail at once to avoid a lockout."""
        for delay in (*LOGIN_DELAYS, None):
            try:
                token = get_token(self.credentials)[ACCESS_TOKEN]
                if not token:
                    raise ValueError("Empty access token")
                return token
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
                rejected = exc.response is not None and exc.response.status_code not in TRANSIENT_STATUS
                if delay is None or rejected:
                    raise
                logger.warning("Brivo login failed (%s). Retrying in %s seconds", type(exc).__name__, delay)
                time.sleep(delay)
        raise RuntimeError("Brivo login failed")

    def get(self, endpoint, params):
        """Renew a rejected token and ride out brief failures, so one bad reply cannot end a refresh."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            headers = {AUTH_HEADER: f"bearer {self.token}", API_KEY_HEADER: self.credentials.API_KEY}
            try:
                response = self.session.get(f"{BASE_API}{endpoint}", headers=headers, params=params,
                                        timeout=DEFAULT_TIMEOUT, allow_redirects=False)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == MAX_ATTEMPTS:
                    raise
                time.sleep(attempt)
                continue
            if attempt < MAX_ATTEMPTS and response.status_code == 401:
                self.token = self._login()
                continue
            if attempt < MAX_ATTEMPTS and response.status_code in TRANSIENT_STATUS:
                wait = response.headers.get("Retry-After", "")
                time.sleep(min(int(wait), MAX_RETRY_DELAY) if wait.isdecimal() else attempt)
                continue
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Unexpected Brivo response")
            return response
        raise RuntimeError("Brivo request failed")

    def users(self, offset, size):
        params = {OFFSET: offset, PAGE_SIZE: size}
        page = self.get(USERS, params).json()
        users = page[DATA]
        if not isinstance(users, list):
            raise ValueError("Unexpected users response")
        return users, page.get(COUNT)

    def load_registrations(self, user):
        """Read both vehicle slots for one roster user. Return False for an unusable record."""
        try:
            detail = self.get(f"{USERS}/{user['id']}", {EXPAND: CUSTOM_FIELDS}).json()
        except requests.HTTPError as exc:
            if exc.response.status_code == 404:
                return False  # Deleted since the page was read.
            raise
        if not isinstance(detail, dict) or clean_text(detail.get("id")) != clean_text(user["id"]):
            return False
        fields = detail.get(CUSTOM_FIELDS) or []
        if not isinstance(fields, list):
            return False
        for field in fields:
            if isinstance(field, dict) and field.get("fieldName") in PLATE_FIELDS:
                user[field["fieldName"]] = field.get("value")
        return True


def authenticated_request(method, endpoint, params=None):
    if method.lower() != "get":
        raise ValueError(method)
    return BrivoClient().get(endpoint, params)


def get_user_detail(user_id):
    """Get all of the data and turn the custom fields into top-level fields"""
    if isinstance(user_id,dict):
        user_id = user_id['id']

    r = authenticated_request('GET',f'/users/{user_id}',
                              params = {EXPAND: "customFields,emails,phoneNumbers,credentials"})
    val = r.json()
    for fields in val.get(CUSTOM_FIELDS) or []:
        val[fields['fieldName']] = fields.get('value')
    return val

def get_all_users(pageSize=100, expand=False, *, credentials=None, progress=None):
    """Brivo accepts custom-field expansion on individual users only."""
    offset = 0
    total = None
    client = BrivoClient(credentials)
    if progress:
        progress("Brivo OAuth accepted")
    with client.session:
        while True:
            if progress:
                progress(f"Requesting Brivo users at offset {offset} (up to {pageSize})")
            users, count = client.users(offset, pageSize)
            if total is None:
                total = count
            if total is not None and (total != count or offset + len(users) > total or (not users and offset < total)):
                if progress:
                    progress(f"Inconsistent Brivo page at offset {offset}, expected {total} users overall")
                raise ValueError("Incomplete or changing Brivo roster")
            if not users:
                return
            end = offset + len(users)
            for index, user in enumerate(users, offset + 1):
                if expand:
                    if progress and (index == offset + 1 or index % 10 == 0 or index == end):
                        target = total if total is not None else f"{end} downloaded"
                        progress(f"Fetching custom fields for user {index} of {target}")
                    # Avoid bursts of individual requests to the Brivo gateway.
                    time.sleep(0.25)
                    if (not isinstance(user, dict) or not re.fullmatch(r"[A-Za-z0-9_-]+", clean_text(user.get("id")))
                            or not client.load_registrations(user)):
                        logger.warning("Ignoring unusable Brivo record %s of the directory", index)
                        continue
                yield user
            offset = end
            if offset == total:
                return


def resolve_custom_field_id_by_name_via_public_api(field_name):
    """
    Resolve custom-field ID by hitting /custom-fields on api.brivo.com.
    This runs once and caches the result.
    """
    key = field_name.strip().lower()
    if key in _CF_ID_CACHE:
        return _CF_ID_CACHE[key]

    # IMPORTANT: this endpoint name is hyphenated, and it returns fieldName (not name)
    r = authenticated_request("GET", "/custom-fields", params={OFFSET: 0, PAGE_SIZE: 1000})

    payload = r.json()
    items = payload.get(DATA, [])
    for item in items:
        fn = (item.get("fieldName") or "").strip().lower()
        if fn == key:
            cfid = item.get("id")
            if cfid is None:
                break
            _CF_ID_CACHE[key] = int(cfid)
            return int(cfid)

    raise ValueError(f"Could not find custom field id for {field_name!r} via /custom-fields")


# pylint: disable=too-many-arguments
def search_users_by_plate_api( plate, *,
                               plate_field_name=PLATE_FIELD,
                               custom_field_id=PLATE_CUSTOM_FIELD_ID,
                               page_size=100,
                               expand="customFields,emails,phoneNumbers,credentials",
                               operator="eq" ):
    """
    Server-side search: /users?filter=cf_<id>__eq:<plate>
    Brivo documents this cf_<id>__eq syntax. :contentReference[oaicite:2]{index=2}
    """
    logger.info("search_users_by_plate_api(plate=%s",plate)
    plate = (plate or "").strip()
    if not plate:
        return []

    # If you hardcode PLATE_CUSTOM_FIELD_ID, no lookup needed.
    # If you want it to self-heal when IDs change, set custom_field_id=None.
    if custom_field_id is None:
        custom_field_id = resolve_custom_field_id_by_name_via_public_api(plate_field_name)

    filter_expr = f"cf_{int(custom_field_id)}__{operator}:{plate}"

    params = {OFFSET: 0, PAGE_SIZE: page_size, EXPAND: expand, "filter": filter_expr}
    return authenticated_request("GET", USERS, params=params).json().get(DATA, [])


def brivo_lookup(plate: str) -> str:
    """
    Looks up the user by plate. Returns the first match or None
    """
    for u in search_users_by_plate_api(plate):
        return get_user_detail(u['id'])
    return None

def plate_entries(user):
    """Parse the two Brivo registration slots independently downstream."""
    for field in PLATE_FIELDS:
        plate = clean_text(user.get(field))
        if plate:
            yield {"id": user.get("id"), "firstName": clean_text(user.get("firstName")),
                   "lastName": clean_text(user.get("lastName")), "plate": plate}


def dump_all_plates(verbose=False, *, credentials=None, progress=None):
    """
    Returns an array of JSON objects with .id, .firstName, .lastName, .plate
    """
    ret = []
    for u in get_all_users(expand=True, credentials=credentials, progress=progress):
        for rec in plate_entries(u):
            ret.append(rec)
            if verbose:
                print(rec)
    return ret


def save_local(credentials: Credentials):
    """Atomically replace the ignored local file with an owner-only JSON file."""
    SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=SECRET_PATH.parent,
                            delete_on_close=False) as stream:
        stream.write(credentials.formatted())
        stream.close()
        Path(stream.name).replace(SECRET_PATH)
    get_secrets.cache_clear()


def deployment_secret():
    """Resolve the same secret ARN used by the default SAM deployment."""
    config = tomllib.loads((Path(__file__).resolve().parents[2] / "samconfig.toml").read_text())
    params = config["default"]["deploy"]["parameters"]["parameter_overrides"]
    arn = next(arg.split("=", 1)[1] for arg in shlex.split(params) if arg.startswith("BrivoApiKeyArn="))
    if not arn.startswith("arn:aws:secretsmanager:us-east-2:101576635312:secret:brivo-"):
        raise ValueError("Unexpected Brivo destination")
    return arn


def save_aws(credentials: Credentials, arn: str):
    session = boto3.Session(profile_name="basistech", region_name="us-east-2")
    manager = session.client("secretsmanager")
    payload = credentials.formatted()
    current = manager.get_secret_value(SecretId=arn)["SecretString"]
    if current.strip() == payload.strip():
        return
    version = manager.put_secret_value(SecretId=arn, SecretString=payload)["VersionId"]
    saved = manager.get_secret_value(SecretId=arn, VersionId=version, VersionStage="AWSCURRENT")
    if saved["SecretString"] != payload:
        raise RuntimeError("AWS verification failed")
    get_secrets.cache_clear()


def confirm(question):
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def offer_save(credentials: Credentials):
    """Offer independent saves only after both checks have succeeded."""
    failed = False
    if confirm(f"Save the five validated fields to {SECRET_PATH}?"):
        try:
            save_local(credentials)
            print("Local credentials saved.")
        except OSError as exc:
            print(f"Local save failed ({type(exc).__name__}).")
            failed = True
    try:
        arn = deployment_secret()
        if confirm(f"Update AWS Secrets Manager {arn} with the same five fields?"):
            save_aws(credentials, arn)
            print("AWS credentials verified.")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"AWS update unavailable or unverified ({type(exc).__name__}).")
        failed = True
    return int(failed)


def check_access(*, username=None, password=None, interactive=False):
    """Check the configured OAuth grant and a single read without printing secrets."""
    stage = "OAuth"
    try:
        client = BrivoClient(Credentials.configured(username, password))
        print("OAuth accepted")
        stage = "Users API"
        client.users(0, 1)
        print("Users API accepted")
    except requests.HTTPError as exc:
        response = exc.response
        if response.url == TOKEN_URL:
            stage = "OAuth"
        reason = ""
        try:
            code = response.json()["error"]
            if code in ("invalid_grant", "invalid_client", "unauthorized", "invalid_token"):
                reason = f" ({code})"
        except (KeyError, TypeError, ValueError):
            if "Developer Inactive" in response.text:
                reason = " (Developer Inactive)"
        print(f"{stage} failed: HTTP {response.status_code}{reason}")
        if stage == "OAuth" and reason == " (invalid_grant)":
            print("Brivo rejected the administrator login. Check the administrator username, "
                  "password and account status. The API key alone cannot authenticate.")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"{stage} failed: {type(exc).__name__}")
    else:
        return offer_save(client.credentials) if interactive else 0
    return 1


def main():
    parser = argparse.ArgumentParser(description='Brivo CLI tester',
                                     formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--api-key", nargs="?", const=True, metavar="KEY",
                        help="override the saved Brivo API key for this run; omit KEY to prompt")
    parser.add_argument("--check", action="store_true", help="check OAuth and read access")
    parser.add_argument("--prompt-login", action="store_true",
                        help="check access with a temporary administrator username and password")
    parser.add_argument("--dump",  help='dump all license plates and names', action='store_true')
    parser.add_argument('--plate', help='search for a plate')
    parser.add_argument('--name',  help='search for a name')
    parser.add_argument('--op', help='operator', default='eq')
    args = parser.parse_args()
    if args.prompt_login and (args.dump or args.plate or args.name):
        parser.error("--prompt-login is for the access check only")
    if not (args.check or args.prompt_login or args.dump or args.plate or args.name or args.api_key is not None):
        parser.print_help()
        return 0
    key = getpass("Brivo API key: ") if args.api_key is True else args.api_key
    if key is not None and (not key.strip() or key != key.strip() or not key.isprintable()):
        parser.error("Invalid API key format")
    override = _cli_key.set(key)
    try:
        if args.prompt_login:
            username = input("Brivo administrator username: ").strip()
            password = getpass("Brivo administrator password: ")
            if not username or not password:
                parser.error("Both administrator credentials are required")
            return check_access(username=username, password=password, interactive=sys.stdin.isatty())
        if args.check or not (args.dump or args.plate or args.name):
            return check_access(interactive=sys.stdin.isatty())
        return run_query(args)
    finally:
        _cli_key.reset(override)


def run_query(args):
    if args.dump:
        for u in get_all_users(expand=True):
            for entry in plate_entries(u):
                print(entry['id'], entry['firstName'], entry['lastName'], entry['plate'])
    elif args.plate:
        print(json.dumps(brivo_lookup(args.plate),indent=4,default=str))
    elif args.name:
        hits = search_users_by_plate_api(args.name,operator=OPERATOR_CONTAINS)   # server-side
        for u in hits:
            print(u["id"], u.get("firstName"), u.get("lastName"), u.get(PLATE_FIELD))


if __name__=="__main__":
    raise SystemExit(main())
