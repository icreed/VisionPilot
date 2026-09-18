"""S3-compatible object storage (MinIO locally, Cloudflare R2 in production)."""

from __future__ import annotations

import asyncio
import logging
from functools import partial

import boto3
from botocore.config import Config

log = logging.getLogger(__name__)


class Storage:
    """Async-friendly wrapper around boto3.

    boto3 is synchronous, so every call is pushed to the default thread pool. Uploads
    are the one blocking operation in an otherwise fully async worker, and running them
    inline would stall frame decoding for every camera the process owns.
    """

    def __init__(
        self,
        endpoint: str,
        region: str,
        bucket: str,
        access_key: str,
        secret_key: str,
    ) -> None:
        self.bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name=region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=Config(
                signature_version="s3v4",
                # MinIO needs path-style addressing; R2 and S3 accept it.
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=30,
            ),
        )

    async def put_bytes(self, key: str, body: bytes, content_type: str) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            partial(
                self._client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
            ),
        )

    async def put_file(self, key: str, path: str, content_type: str) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            partial(
                self._client.upload_file,
                path,
                self.bucket,
                key,
                ExtraArgs={"ContentType": content_type},
            ),
        )
