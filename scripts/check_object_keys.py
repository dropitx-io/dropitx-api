"""Read-only key check: counts the objects the app can never clean up.

Lists, page by page, the objects under ``shares/`` and ``requests/`` in the
app's bucket and counts, per prefix: every object; keys holding a code point
the app's own delete cannot carry; keys with more path segments than the
app writes. Prints counts only — never a key, a key can hold characters
that change what a terminal shows. Exit status 0 when every count is 0,
1 when a count is above 0, 2 when the listing itself failed. This script
writes nothing anywhere.
"""

from __future__ import annotations

import argparse
import sys

from core.config import settings
from core.object_keys import key_has_unsafe_char, key_is_deeper_than_app_shapes

DEFAULT_PREFIXES = ("shares/", "requests/")


def count_prefix(client, bucket: str, prefix: str, page_size: int) -> dict:
    """Page through list_objects_v2 under `prefix` and count the three totals."""
    paginator = client.get_paginator("list_objects_v2")
    totals = {"objects": 0, "unsafe": 0, "deeper": 0}
    for page in paginator.paginate(
        Bucket=bucket, Prefix=prefix, PaginationConfig={"PageSize": page_size}
    ):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            totals["objects"] += 1
            if key_has_unsafe_char(key):
                totals["unsafe"] += 1
            if key_is_deeper_than_app_shapes(key, prefix):
                totals["deeper"] += 1
    return totals


def build_client():
    """The same connection StorageBucket._client builds (core/db.py)."""
    import boto3
    from botocore.client import Config as BotoConfig

    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        config=BotoConfig(signature_version="s3v4"),
        region_name="us-east-1",
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Count, per prefix, the objects and the keys the app cannot clean up."
    )
    parser.add_argument("--bucket", default="html-files")
    parser.add_argument(
        "--prefix",
        action="append",
        default=None,
        help="prefix to count (repeatable; default: shares/ and requests/)",
    )
    parser.add_argument("--page-size", type=int, default=1000)
    args = parser.parse_args(argv)

    client = build_client()
    prefixes = tuple(args.prefix) if args.prefix else DEFAULT_PREFIXES
    try:
        results = {p: count_prefix(client, args.bucket, p, args.page_size) for p in prefixes}
    except Exception as exc:  # noqa: BLE001 — the script reports, never raises
        print(f"listing failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    for prefix, totals in results.items():
        print(
            f"{prefix}: objects={totals['objects']}"
            f" unsafe={totals['unsafe']} deeper={totals['deeper']}"
        )
    if any(t["unsafe"] or t["deeper"] for t in results.values()):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
