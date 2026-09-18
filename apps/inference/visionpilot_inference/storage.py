"""Frame fetching from S3-compatible storage."""

from __future__ import annotations

import asyncio
import logging
from functools import partial

import boto3
from botocore.config import Config

log = logging.getLogger(__name__)


class Storage:
    """boto3 behind a thread pool, since boto3 is synchronous.

    Frames are fetched concurrently for a whole batch — the network round trip dominates,
    so fetching serially would leave the GPU idle waiting on S3.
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
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=20,
                # Frames arrive in bursts; the default pool of 10 would serialise a batch.
                max_pool_connections=50,
            ),
        )

    async def get_bytes(self, key: str) -> bytes:
        loop = asyncio.get_running_loop()
        response = await loop.run_in_executor(
            None, partial(self._client.get_object, Bucket=self.bucket, Key=key)
        )
        return bytes(response["Body"].read())
