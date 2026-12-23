"""Scaleway's object storage, where a Nextcloud keeps the files people put in it.

Each Nextcloud has a bucket of its own. Nextcloud names every file in its bucket after the number that file has in
its own database (urn:oid:1234), so two Nextclouds sharing a bucket would write over each other's files: a new
Nextcloud gets an empty bucket, and one that already holds files is refused.

Each Nextcloud has a key of its own too, which may only use the project its bucket is in: scaleway.py makes both.
The key is in the Nextcloud's own settings, since that is where Nextcloud reads it from.

boto3 does the talking: Ubuntu's python3-boto3, which the playbook installs on a server with web_nextcloud. It is
imported when it is needed, so the rest of domainctl runs without it.
"""

import math
import re
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from serverctl.errors import CtlError

from ..config import Config

# Scaleway takes at most 1000 parts for one upload, and at least 5 MB per part but the last; boto3 cuts files in
# parts of 8 MB unless told otherwise, which would stop at 8 GB. So a big file gets parts big enough to fit.
MAX_PARTS = 1000
LEAST_PART = 64 * 1024 * 1024
MULTIPART_FROM = 64 * 1024 * 1024
# What a bucket may be called: Scaleway's rules, which are Amazon's.
_BUCKET = re.compile(r"(?=.{3,63}$)[a-z0-9][a-z0-9.-]*[a-z0-9]")
_ACCESS_KEY = re.compile(r"SCW[A-Z0-9]{17}")
# A key that was just made, and its rights, take a moment to reach object storage: until then it is refused.
KEY_WAIT = 180  # seconds
KEY_POLL = 5
_KEY_REFUSED = ("InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied")


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    region: str


class Bucket(Enum):
    MISSING = "missing"  # nobody has a bucket of that name in this region
    EMPTY = "empty"  # ours, and nothing in it
    USED = "used"  # ours, with files in it
    NOT_OURS = "not ours"  # it exists, but this key may not use it: somebody else's


def access_key(value: str) -> str:
    key = value.strip()
    if not _ACCESS_KEY.fullmatch(key):
        raise CtlError(f"'{key}' isn't a Scaleway access key.",
                       hint="It starts with SCW and has 20 letters and digits, like SCWABCDEFGHIJ1234567.")
    return key


def bucket_name(value: str) -> str:
    name = value.strip().lower()
    if not _BUCKET.fullmatch(name) or ".." in name:
        raise CtlError(f"'{value.strip()}' isn't a valid bucket name.",
                       hint="Use 3 to 63 lower-case letters, digits, hyphens and dots, like nextcloud-example-nl.")
    return name


def default_bucket(domain: str) -> str:
    """The bucket a Nextcloud gets unless another is given: named after its domain, since a bucket's name has to
    be one nobody else at Scaleway has taken."""
    return bucket_name(f"nextcloud-{domain.replace('.', '-')}"[:63].rstrip("-."))


def objectstore(config: Config, credentials: Credentials, bucket: str) -> dict:
    """What Nextcloud's settings say about its bucket, as its own settings file holds it.

    Path-style addresses (s3.nl-ams.scw.cloud/BUCKET) work for every bucket name, dots and all. The bucket is
    made here before Nextcloud is set up, so Nextcloud doesn't ask whether it exists before every request it
    makes. The checksums the newest AWS library sends with every upload are only sent where S3 requires them,
    which is what Scaleway understands.
    """
    return {
        "class": "\\OC\\Files\\ObjectStore\\S3",
        "arguments": {
            "bucket": bucket,
            "region": credentials.region,
            "hostname": config.s3_host(credentials.region),
            "port": 443,
            "use_ssl": True,
            "use_path_style": True,
            "autocreate": False,
            "verify_bucket_exists": False,
            "storageClass": config.s3_storage_class,
            "key": credentials.access_key,
            "secret": credentials.secret_key,
            "request_checksum_calculation": "when_required",
            "response_checksum_validation": "when_required",
        },
    }


def from_objectstore(store: dict) -> tuple[Credentials, str, str] | None:
    """The key, the bucket and the address in a Nextcloud's own settings, or None when it doesn't keep its files
    in an S3 bucket."""
    if not isinstance(store, dict) or "S3" not in str(store.get("class", "")):
        return None
    arguments = store.get("arguments") or {}
    if not isinstance(arguments, dict):
        return None
    region = str(arguments.get("region") or "")
    host = str(arguments.get("hostname") or f"s3.{region}.amazonaws.com")
    credentials = Credentials(str(arguments.get("key") or ""), str(arguments.get("secret") or ""), region)
    return credentials, str(arguments.get("bucket") or ""), host


# --- Talking to it --------------------------------------------------------------------------------------------

def client(config: Config, credentials: Credentials, host: str | None = None):
    """A boto3 client for the region's endpoint."""
    boto3, botocore_config = _boto3()
    # Room for every upload an import runs at once, each in parts of its own, without connections thrown away.
    options = {"s3": {"addressing_style": "path"}, "signature_version": "s3v4",
               "retries": {"max_attempts": 5, "mode": "standard"}, "max_pool_connections": 40}
    try:
        settings = botocore_config.Config(**options, request_checksum_calculation="when_required",
                                          response_checksum_validation="when_required")
    except TypeError:  # a botocore older than the checksums these switch off, which never sends them
        settings = botocore_config.Config(**options)
    return boto3.client("s3", endpoint_url=f"https://{host or config.s3_host(credentials.region)}",
                        region_name=credentials.region, aws_access_key_id=credentials.access_key,
                        aws_secret_access_key=credentials.secret_key, config=settings)


def check(connection) -> None:
    """Asks for the list of buckets, which any key may: the cheapest question that proves the key works."""
    _call(connection.list_buckets)


def wait_until_accepted(connection, wait: int = KEY_WAIT, poll: int = KEY_POLL) -> None:
    """Asks until object storage accepts a key that was just made, or the wait runs out."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return check(connection)
        except _Refused as refused:
            if refused.code not in _KEY_REFUSED or time.monotonic() >= deadline:
                raise refused.problem from None
        time.sleep(poll)


def state(connection, bucket: str) -> Bucket:
    try:
        _call(connection.head_bucket, Bucket=bucket)
    except _Refused as refused:
        if refused.status == 404 or refused.code in ("NoSuchBucket", "NotFound"):
            return Bucket.MISSING
        if refused.status == 403:
            return Bucket.NOT_OURS
        raise refused.problem from None
    found = _call(connection.list_objects_v2, Bucket=bucket, MaxKeys=1)
    return Bucket.USED if found.get("KeyCount", len(found.get("Contents", []))) else Bucket.EMPTY


def create(connection, bucket: str, region: str) -> None:
    try:
        _call(connection.create_bucket, Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": region})
    except _Refused as refused:
        if refused.code == "BucketAlreadyOwnedByYou":
            return
        if refused.code == "BucketAlreadyExists":
            raise CtlError(f"Somebody else at Scaleway already has a bucket called {bucket}.",
                           hint="Choose another name with --bucket.") from None
        raise refused.problem from None


def objects(connection, bucket: str, prefix: str = "") -> dict[str, int]:
    """Every object in the bucket whose name starts with the prefix, with its size."""
    found: dict[str, int] = {}
    token = None
    while True:
        arguments = {"Bucket": bucket, "Prefix": prefix, **({"ContinuationToken": token} if token else {})}
        page = _call(connection.list_objects_v2, **arguments)
        for item in page.get("Contents", []):
            found[item["Key"]] = int(item.get("Size", 0))
        if not page.get("IsTruncated"):
            return found
        token = page.get("NextContinuationToken")


def upload(connection, bucket: str, key: str, path: Path, size: int) -> None:
    """Puts one file in the bucket under that name, in parts when it is big."""
    _boto3()  # says what to install, rather than failing on the import below
    from boto3.s3.transfer import TransferConfig

    part = max(LEAST_PART, math.ceil(size / MAX_PARTS))
    settings = TransferConfig(multipart_threshold=MULTIPART_FROM, multipart_chunksize=part, max_concurrency=4)
    _call(connection.upload_file, str(path), bucket, key, Config=settings)


# --- What goes wrong ------------------------------------------------------------------------------------------

class _Refused(CtlError):
    """S3 answered, with an error. It carries S3's own code, so a missing bucket can be told from a broken key."""

    def __init__(self, code: str, status: int, problem: CtlError) -> None:
        super().__init__(problem.message, problem.hint)
        self.code, self.status, self.problem = code, status, problem


def _call(method, *args, **kwargs):
    from botocore import exceptions

    try:
        return method(*args, **kwargs)
    except exceptions.ClientError as error:
        detail = error.response.get("Error", {})
        code = str(detail.get("Code", ""))
        status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        if code in _KEY_REFUSED and status != 404:
            problem = CtlError(f"Scaleway refused the access key: {detail.get('Message') or code}.",
                               hint="Look the key up in Scaleway's console, under IAM, API keys: whether it is "
                                    "still there, and whether its application has a policy for the project its "
                                    "bucket is in.")
        else:
            problem = CtlError(f"Scaleway's object storage answered: {detail.get('Message') or code or status}.")
        raise _Refused(code, status, problem) from None
    except exceptions.BotoCoreError as error:
        raise CtlError(f"Can't reach Scaleway's object storage: {error}.") from None


def _boto3():
    try:
        import boto3
        from botocore import config
    except ImportError:
        raise CtlError("python3-boto3 isn't installed, so domainctl can't reach Scaleway's object storage.",
                       hint="Set web_nextcloud: true in this server's playbook and run it.") from None
    return boto3, config
