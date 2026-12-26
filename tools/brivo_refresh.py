# Refresh CarScan's saved roster from the deployed Brivo credentials.
# Validate the Basis identity before reading the current Secrets Manager version.
# Download once, then verify DynamoDB Local and replace the private JSON export.
# Only after local success publish that same snapshot to the Basis table.
# Print stages and counts without exposing credentials or employee records.
import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
import requests

from src.app import brivo
from src.app.plates import RosterError, car_count, require_similar_size
from tools.local_db import local_db

TABLE = "cala-garage-scans"
KEY = {"user_email": "plates", "sk": "plates"}


def store(table, item):
    table.put_item(Item=item)
    if table.get_item(Key=KEY, ConsistentRead=True).get("Item") != item:
        raise RuntimeError("Read-back verification failed")


def publish(plates, local, remote, export, accept_smaller=False):
    if not any(str(row.get("plate") or "").strip() for row in plates):
        raise ValueError("No usable plates")
    previous = car_count(remote.get_item(Key=KEY, ConsistentRead=True).get("Item", {}).get("plates", []))
    print(f"Cars: {previous} in the live roster, {car_count(plates)} from Brivo")
    if not accept_smaller:
        try:
            require_similar_size(previous, car_count(plates))
        except RosterError:
            print("Over half the cars are missing. Check Brivo. If this is correct, "
                  "run make brivo-refresh ARGS=--accept-smaller")
            raise
    item = {**KEY, "plates": plates, "timestamp": int(time.time())}
    print(f"Writing {len(plates)} roster entries to DynamoDB Local on port 18430")
    store(local, item)
    with NamedTemporaryFile("w", encoding="utf-8", dir=export.parent, delete_on_close=False) as stream:
        json.dump(plates, stream, indent=2)
        stream.write("\n")
        stream.close()
        Path(stream.name).replace(export)
    print(f"Local roster verified and {export} updated")
    print(f"Writing the same roster to Basis DynamoDB in us-east-2 ({TABLE})")
    store(remote, item)
    print(f"Remote roster verified. Done: {len(plates)} entries.")


def main():
    parser = argparse.ArgumentParser(description="Refresh the local and live rosters from Brivo.")
    parser.add_argument("--accept-smaller", action="store_true",
                        help="publish even if the number of cars fell by more than half")
    args = parser.parse_args()
    try:
        print("Checking Basis AWS identity in us-east-2")
        session = boto3.Session(profile_name="basistech", region_name="us-east-2")
        config = Config(ignore_configured_endpoint_urls=True)
        account = session.client("sts", config=config).get_caller_identity()["Account"]
        if account != "101576635312":
            raise ValueError("Unexpected AWS account")
        print(f"Reading current Brivo credentials from Secrets Manager in account {account}")
        secret = session.client("secretsmanager", config=config).get_secret_value(
            SecretId=brivo.deployment_secret(), VersionStage="AWSCURRENT")
        credentials = brivo.Credentials.model_validate_json(secret["SecretString"])
        print("Authenticating with Brivo and downloading users with custom fields")
        plates = brivo.dump_all_plates(credentials=credentials, progress=print)
        print(f"Found {len(plates)} registration entries")
        if not plates:
            print("No plates returned. Both databases unchanged.")
            return 1
        print("Opening DynamoDB Local")
        with local_db() as local:
            remote = session.resource("dynamodb", config=config).Table(TABLE)
            publish(plates, local, remote, Path("all_plates.json"), args.accept_smaller)
    except Exception as exc:  # Never echo raw API errors or secret values.
        reason = type(exc).__name__
        if isinstance(exc, ClientError):
            reason = exc.response["Error"]["Code"]
        elif isinstance(exc, requests.HTTPError):
            path = exc.response.request.path_url
            endpoint = "/users/{id}?expand=customFields" if "/users/" in path else path.split("?")[0]
            print("Response type:", exc.response.headers.get("Content-Type", "unknown"),
                  "Retry-After:", exc.response.headers.get("Retry-After", "unspecified"))
            reason = f"Brivo {exc.response.request.method} {endpoint} returned HTTP {exc.response.status_code}"
        if reason in ("UnauthorizedSSOTokenError", "SSOTokenLoadError", "TokenRetrievalError"):
            print("Run make login to renew the Basis AWS session.")
        print(f"Refresh stopped ({reason}). Check the last step above.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
