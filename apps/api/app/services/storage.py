"""Media storage.

S3-compatible so local development uses MinIO and production uses Cloudflare R2 unchanged —
R2 specifically because video egress on S3 would dominate the hosting bill.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import IO

import boto3
from botocore.config import Config
from visionpilot_core.constants import SIGNED_URL_TTL_SECONDS

log = logging.getLogger(__name__)


class Storage:
    """boto3 behind a thread pool, since boto3 is synchronous.

    Every call is pushed to the default executor; running an upload inline would block the
    event loop and stall every other request the process is serving.
    """

    def __init__(
        self,
        *,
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
                # MinIO requires path-style addressing; R2 and S3 both accept it.
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=30,
                max_pool_connections=50,
            ),
        )

    async def signed_get_url(self, key: str, ttl_seconds: int = SIGNED_URL_TTL_SECONDS) -> str:
        """Time-limited read URL.

        Clips show the inside of someone's premises, so nothing is served from a public
        bucket — every read is a fresh signature with a short life. The cost is that URLs
        cannot be cached or permanently linked, which is why notifications link to the app and
        the app re-signs on demand.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            partial(
                self._client.generate_presigned_url,
                "get_object",
                Params={"Bucket": self.bucket, "Key": key},
                ExpiresIn=ttl_seconds,
            ),
        )

    async def signed_put_url(
        self, key: str, content_type: str, ttl_seconds: int = SIGNED_URL_TTL_SECONDS
    ) -> str:
        """Presigned PUT, so connectors and workers upload directly without proxying."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            partial(
                self._client.generate_presigned_url,
                "put_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": key,
                    "ContentType": content_type,
                },
                ExpiresIn=ttl_seconds,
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

    async def put_file(self, key: str, fileobj: IO[bytes], content_type: str) -> None:
        """Upload from a file object in chunks (multipart for large bodies).

        Memory stays bounded by the transfer chunk size, unlike ``put_bytes``.
        """
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            partial(
                self._client.upload_fileobj,
                fileobj,
                self.bucket,
                key,
                ExtraArgs={"ContentType": content_type},
            ),
        )

    async def get_bytes(self, key: str) -> bytes:
        """Read one object. Used by the tenant export job."""
        loop = asyncio.get_running_loop()

        def _read() -> bytes:
            body = self._client.get_object(Bucket=self.bucket, Key=key)["Body"]
            try:
                return bytes(body.read())
            finally:
                body.close()

        return await loop.run_in_executor(None, _read)

    async def delete_objects(self, keys: list[str]) -> int:
        """Batch delete for the retention reaper. S3 caps each call at 1000 keys."""
        if not keys:
            return 0

        loop = asyncio.get_running_loop()
        deleted = 0

        for start in range(0, len(keys), 1000):
            batch = keys[start : start + 1000]
            try:
                result = await loop.run_in_executor(
                    None,
                    partial(
                        self._client.delete_objects,
                        Bucket=self.bucket,
                        Delete={
                            "Objects": [{"Key": k} for k in batch],
                            "Quiet": True,
                        },
                    ),
                )
                errors = result.get("Errors") or []
                deleted += len(batch) - len(errors)
                if errors:
                    log.warning("%d object(s) failed to delete; the reaper will retry", len(errors))
            except Exception as exc:  # noqa: BLE001 - reaper must survive a bad batch
                log.error("batch delete failed: %s", exc)

        return deleted
