"""Object-storage helpers shared by file and artifact routes."""

from urllib.parse import urlparse, urlunparse

import boto3
from botocore.config import Config
from loguru import logger

from infra.config import settings

R2_ACCESS_KEY_ID = settings.R2_ACCESS_KEY_ID
R2_SECRET_ACCESS_KEY = settings.R2_SECRET_ACCESS_KEY


def _s3_config() -> Config:
    return Config(signature_version="s3v4", s3={"addressing_style": "path"})


def get_s3_client():
    """Return the configured S3-compatible object-storage client."""
    return boto3.client(
        "s3",
        endpoint_url=settings.R2_ENDPOINT_URL,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        config=_s3_config(),
    )


def _default_public_endpoint(endpoint_url: str) -> str:
    parsed = urlparse(endpoint_url)
    if settings.APP_ENV == "development" and parsed.hostname == "minio":
        port = parsed.port or 9000
        return urlunparse(parsed._replace(netloc=f"localhost:{port}"))
    return endpoint_url


def get_s3_presign_client():
    """Return the S3 client used to create browser-accessible presigned URLs.

    Generating a presigned URL does not access the network, but the endpoint is
    included in the SigV4 Host signature. A Docker-internal address therefore
    cannot be signed first and replaced with a browser address afterward.
    """
    endpoint_url = settings.S3_PUBLIC_ENDPOINT_URL or _default_public_endpoint(
        settings.R2_ENDPOINT_URL
    )
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        config=_s3_config(),
    )


def configure_cors(bucket_name: str):
    """Configure the bucket CORS policy required for browser uploads."""
    s3 = get_s3_client()

    cors_configuration = {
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
        s3.put_bucket_cors(Bucket=bucket_name, CORSConfiguration=cors_configuration)
        logger.info(f"Successfully configured CORS for bucket: {bucket_name}")
    except Exception as e:
        logger.error(f"Failed to configure CORS for bucket {bucket_name}: {e}")
        raise


def ensure_session_bucket(bucket_name: str):
    """Ensure the bucket exists before reading or writing objects."""
    s3 = get_s3_client()
    try:
        s3.head_bucket(Bucket=bucket_name)
        try:
            configure_cors(bucket_name)
        except Exception as cors_error:
            logger.warning(
                f"CORS configuration skipped for {bucket_name}: {cors_error}"
            )
    except Exception as e:
        error_code = (
            e.response.get("Error", {}).get("Code") if hasattr(e, "response") else None
        )
        if error_code == "404":
            logger.info(f"Bucket {bucket_name} not found. Creating...")
            try:
                s3.create_bucket(Bucket=bucket_name)
                logger.info(f"Successfully created bucket: {bucket_name}")
                configure_cors(bucket_name)
            except Exception as create_error:
                logger.error(f"Failed to create bucket {bucket_name}: {create_error}")
                raise
        else:
            logger.error(f"Error checking bucket {bucket_name}: {e}")
            raise
