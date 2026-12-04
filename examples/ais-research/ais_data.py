"""Access this worker's MinIO endpoint with its assigned S3 identity."""
import os

import boto3
from botocore.config import Config
import duckdb


def s3():
    return boto3.client(
        "s3", endpoint_url="http://127.0.0.1:9000", region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )


def connect():
    db = duckdb.connect()
    db.execute("LOAD httpfs")
    for setting, value in {
        "s3_access_key_id": os.environ["AWS_ACCESS_KEY_ID"],
        "s3_secret_access_key": os.environ["AWS_SECRET_ACCESS_KEY"],
        "s3_region": "us-east-1",
        "s3_endpoint": "127.0.0.1:9000",
        "s3_url_style": "path",
        "s3_use_ssl": False,
        "http_proxy": "",
    }.items():
        db.execute(f"SET {setting} = ?", [value])
    return db
