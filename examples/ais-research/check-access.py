"""Run from /workspace via the worker's Python, using the ais_data helper."""

from uuid import uuid4

from botocore.exceptions import ClientError

from ais_data import connect, s3


def expect_denied(method, **arguments):
    try:
        method(**arguments)
    except ClientError as error:
        if error.response["Error"]["Code"] != "AccessDenied":
            raise
        print(f"{method.__name__} denied")
    else:
        raise RuntimeError(f"Unexpected permission for {method.__name__}")


storage = s3()
path = "s3://ais-noaa/index/2019/ais-2019-01-01.parquet"
count, = connect().execute("SELECT count(DISTINCT mmsi) FROM read_parquet(?)", [path]).fetchone()
print(f"{path}: {count:,} distinct MMSIs")
expect_denied(storage.list_objects_v2, Bucket="ais-noaa-v1", MaxKeys=1)
# A fresh key and an If-Match precondition require an object that does not exist.
expect_denied(storage.put_object, Bucket="ais-noaa", Key=f".agentwrap-permission-check/{uuid4().hex}",
              Body=b"", IfMatch='"21a13176a73bdbfea3a615571c17f94c"')
