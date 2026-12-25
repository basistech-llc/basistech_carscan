# Share the desktop DynamoDB Local server between CarScan tools.
# Bind the client to loopback and use dummy credentials even in AWS shells.
# Create the scans table from the repository schema on first use.
# Reuse an existing server or start the bundled JAR on the dedicated port.
# Stop only the process this context started, retaining its data on disk.
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import subprocess
import time

import boto3
from botocore.config import Config


def local_table(port: int):
    # Never inherit credentials, endpoint overrides, or proxies from an AWS shell.
    db = boto3.resource("dynamodb", region_name="local", endpoint_url=f"http://127.0.0.1:{port}",
                        aws_access_key_id="local", aws_secret_access_key="local",
                        config=Config(proxies={}, connect_timeout=2, retries={"max_attempts": 2}))
    table = db.Table("cala-garage-scans")
    try:
        table.load()
    except db.meta.client.exceptions.ResourceNotFoundException:
        schema = Path("etc/dynamodb_cala_garage_scans.json")
        db.create_table(**json.loads(schema.read_text()))
        table.wait_until_exists()
    return table


@contextmanager
def local_db(port: int = 18430):
    """Reuse a running CarScan DB or own a temporary process with persistent storage."""
    proc = None
    try:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
        except OSError:
            directory = Path("var/gemini-db")
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / "server.log").open("a") as log:
                proc = subprocess.Popen(["java", "-Djava.library.path=bin/DynamoDBLocal_lib",
                    "-jar", "bin/DynamoDBLocal.jar", "-sharedDb", "-dbPath", str(directory),
                    "-port", str(port)], stdout=log, stderr=log)
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("DynamoDB Local failed. See var/gemini-db/server.log")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("DynamoDB Local startup timed out")
        table = local_table(port)
        yield table
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=10)
