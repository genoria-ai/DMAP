"""Shared S3-compatible object-storage client for R2 and MinIO.

This module unifies API and worker storage access using one bucket with prefix
isolation.
"""

from pathlib import Path
from typing import Optional

import boto3
from botocore.config import Config
from loguru import logger

from infra.config import settings


def get_r2_client():
    """Create a configured R2-compatible boto3 S3 client."""
    return boto3.client(
        "s3",
        endpoint_url=settings.R2_ENDPOINT_URL,
        aws_access_key_id=settings.R2_ACCESS_KEY_ID,
        aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
        config=Config(signature_version="s3v4"),
    )


def compute_storage_prefix(user_id: str, session_id: str) -> str:
    """Compute the object-storage prefix for a user and session.

    The `{user_id}/{session_id}` form is used both as the object-key prefix and
    the mounted subpath.
    """
    return f"{user_id}/{session_id}"


async def check_r2_health() -> bool:
    """Check object-storage availability with head_bucket.

    boto3 is synchronous, so run it in a thread pool to avoid blocking the event loop.
    """
    import asyncio

    bucket_name = settings.R2_GLOBAL_BUCKET

    def _probe() -> bool:
        try:
            s3 = get_r2_client()
            s3.head_bucket(Bucket=bucket_name)
            return True
        except Exception as exc:
            logger.warning(
                f"[health] R2/MinIO check failed: {type(exc).__name__}: {exc}"
            )
            return False

    return await asyncio.to_thread(_probe)


def ensure_global_bucket() -> None:
    """Ensure the global bucket exists and apply required CORS configuration.

    Intended to run once during startup or deployment.
    """
    bucket_name = settings.R2_GLOBAL_BUCKET
    s3 = get_r2_client()

    try:
        s3.head_bucket(Bucket=bucket_name)
        logger.info(f"Global bucket '{bucket_name}' exists.")
        _configure_cors(s3, bucket_name)  # CORS failure is non-blocking.
    except Exception as e:
        error_code = (
            e.response.get("Error", {}).get("Code") if hasattr(e, "response") else None
        )
        if error_code == "404":
            logger.info(f"Global bucket '{bucket_name}' not found, creating...")
            try:
                s3.create_bucket(Bucket=bucket_name)
                logger.info(f"Created global bucket: {bucket_name}")
            except Exception as create_err:
                logger.error(f"Failed to create bucket '{bucket_name}': {create_err}")
                raise
            _configure_cors(s3, bucket_name)  # CORS failure is non-blocking.
        else:
            logger.error(f"Error checking bucket '{bucket_name}': {e}")
            raise


def _configure_cors(s3, bucket_name: str) -> None:
    """Configure bucket CORS for direct browser uploads."""
    cors_config = {
        "CORSRules": [
            {
                "AllowedHeaders": ["*"],
                "AllowedMethods": ["GET", "HEAD", "PUT", "POST"],
                "AllowedOrigins": ["*"],
                "ExposeHeaders": ["ETag"],
                "MaxAgeSeconds": 3000,
            }
        ]
    }
    try:
        s3.put_bucket_cors(Bucket=bucket_name, CORSConfiguration=cors_config)
    except Exception as e:
        # MinIO support for PutBucketCors is inconsistent; safely skip on failure.
        logger.warning(f"CORS configuration skipped for '{bucket_name}': {e}")


def upload_file_to_r2(
    local_path: str | Path,
    r2_key: str,
    bucket: Optional[str] = None,
) -> bool:
    """Upload one local file to object storage."""
    bucket_name = bucket or settings.R2_GLOBAL_BUCKET
    try:
        client = get_r2_client()
        with open(local_path, "rb") as f:
            client.put_object(Bucket=bucket_name, Key=r2_key, Body=f.read())
        logger.info(f"Uploaded {local_path} -> r2://{bucket_name}/{r2_key}")
        return True
    except Exception as e:
        logger.error(f"Failed to upload {local_path} to R2: {e}")
        return False


def upload_directory_to_r2(
    local_dir: str | Path,
    r2_prefix: str,
    bucket: Optional[str] = None,
    file_extensions: list[str] | None = None,
) -> int:
    """Upload all eligible directory files under the specified object prefix."""
    local_path = Path(local_dir)
    if not local_path.exists() or not local_path.is_dir():
        logger.warning(f"Directory does not exist: {local_dir}")
        return 0

    count = 0
    for file_path in local_path.rglob("*"):
        if not file_path.is_file():
            continue
        if file_extensions and file_path.suffix not in file_extensions:
            continue

        relative = file_path.relative_to(local_path)
        r2_key = f"{r2_prefix}/{relative}"
        if upload_file_to_r2(file_path, r2_key, bucket):
            count += 1

    return count
